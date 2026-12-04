// ═══════════════════════════════════════════════════════════════════════════
//  camellia-fare (Cloudflare Worker)
//  fare_optimizer.html 전용 — 뉴카멜리아호(PUS↔FUK) 운임 조회 대행
//
//  라우트:
//    GET /camellia?...                → 단건 (하위 호환). HTML 반환.
//    GET /camellia/batch?dir=out|ret&dates=YYYY-MM-DD,YYYY-MM-DD,...
//    GET /camellia/batch?dir=out|ret&from=YYYY-MM-DD&to=YYYY-MM-DD
//                                     → 1 POST 세션 + N GET 으로 N개 날짜
//                                       가격 수집, 서버사이드 HTML 파싱,
//                                       JSON 배열 반환.
//                                       dates (CSV) 또는 from+to range 중
//                                       하나 — 둘 다 오면 dates 우선.
//    그 외                             → 404
//
//  환경변수:
//    ALLOWED_ORIGIN  (선택) 허용 Origin. 미설정이면 전체 허용.
//
//  배포:
//    대시보드 → Workers → camellia-fare → Edit code → 전체 대체 → Deploy.
// ═══════════════════════════════════════════════════════════════════════════

const CAMELLIA_BASE = 'https://www.koreaferry.co.kr';
const CAMELLIA_POST = CAMELLIA_BASE + '/rs/idv/reservation/index_post';
const COMMON_HEADERS = {
  'User-Agent':      'Mozilla/5.0 (Windows NT 10.0; Win64; x64) camellia-fare-worker',
  'Accept-Language': 'ko-KR,ko;q=0.9',
  'Accept':          'text/html,application/xhtml+xml',
  'Referer':         CAMELLIA_BASE + '/',
};

function corsHeaders(origin, allowed) {
  const okOrigin = (!allowed || !origin || origin === allowed) ? (origin || '*') : 'null';
  return {
    'Access-Control-Allow-Origin':  okOrigin,
    'Access-Control-Allow-Methods': 'GET, OPTIONS',
    'Access-Control-Allow-Headers': 'Content-Type',
    'Vary':                         'Origin',
  };
}

// ── 세션 수립 : POST /index_post 1회 → ci_session 쿠키 ─────────────────────
// number : 조회 인원수. 1 이면 1등실 이상 전부 "인원 부족" 으로 가려짐.
//          5 면 2등~5인 화실 전체가 정확한 매진/가용 상태를 반환 (선사 모니터링 권장).
async function establishSession(dirKey, seedDate, number) {
  const forReturn = dirKey === 'ret';
  const postFields = new URLSearchParams({
    oufuku:  '1',
    ow:      forReturn ? '1' : '2',
    ow_date: seedDate,
    rt:      forReturn ? '2' : '1',
    rt_date: '',
    number:  String(number || 1),
  });
  const r = await fetch(CAMELLIA_POST, {
    method:   'POST',
    body:     postFields.toString(),
    headers:  { ...COMMON_HEADERS, 'Content-Type': 'application/x-www-form-urlencoded' },
    redirect: 'manual',
  });
  let setCookies = [];
  if (typeof r.headers.getSetCookie === 'function') {
    setCookies = r.headers.getSetCookie();
  } else {
    const raw = r.headers.get('set-cookie') || '';
    setCookies = raw.split(/,(?=\s*[A-Za-z0-9_\-]+=)/);
  }
  const cookieStr = setCookies
    .map(c => c.split(';')[0].trim())
    .filter(Boolean)
    .join('; ');
  try { await r.arrayBuffer(); } catch (_) {}
  return cookieStr;
}

// ── 세션 live 부대비용 추출 : GET /rs/idv/reservation → cost = {ow, rt} 파싱 ────
// 터미널·출국세·유류할증·관광기금 전부 koreaferry 서버에서 live 값.
async function fetchLiveFees(cookieStr) {
  try {
    const r = await fetch(CAMELLIA_BASE + '/rs/idv/reservation', {
      headers: { ...COMMON_HEADERS, 'Cookie': cookieStr },
    });
    if (!r.ok) return null;
    const html = await r.text();
    const m = /cost\s*=\s*\{([\s\S]+?)\};/.exec(html);
    if (!m) return null;
    const parseBlock = (s) => {
      const o = {};
      const re = /['"](\w+)['"]\s*:\s*(\d+)/g;
      let mm;
      while ((mm = re.exec(s)) !== null) o[mm[1]] = parseInt(mm[2], 10);
      return o;
    };
    const owM = /['"]ow['"]\s*:\s*\{([^}]+)\}/.exec(m[1]);
    const rtM = /['"]rt['"]\s*:\s*\{([^}]+)\}/.exec(m[1]);
    if (!owM || !rtM) return null;
    return { ow: parseBlock(owM[1]), rt: parseBlock(rtM[1]) };
  } catch (_) { return null; }
}

// ── 단일 날짜 plan HTML GET ─────────────────────────────────────────────────
async function fetchPlanHtml(dirKey, date, cookieStr) {
  const forReturn = dirKey === 'ret';
  const process = forReturn ? '2' : '1';
  const harbor  = forReturn ? '1' : '2';
  const url = `${CAMELLIA_BASE}/rs/idv/reservation/plan/${process}/${harbor}/${encodeURIComponent(date)}`;
  const r = await fetch(url, { headers: { ...COMMON_HEADERS, 'Cookie': cookieStr } });
  if (!r.ok) throw new Error(`plan ${date} HTTP ${r.status}`);
  return await r.text();
}

// ── HTML → JSON (tr.plan 로우 추출) ─────────────────────────────────────────
// 패턴 : <tr class="plan class-XX" data-trplan="ID">
//          <span class="plan-name">...</span>
//          <b class="lead">숫자,쉼표</b>
//          <td colspan="4">(있으면 예약불가 사유)</td>
// colspan=4 cell 안 텍스트로 가용성 판정 :
//   "매진" / "예약 하실 수 없" → unavailable
//   "실 ... 실" (예: "1 실 1 실" — 남은 실/전체 실 수량 표시) → available
//   그 외 (빈 cell 등) → 기본 unavailable
function _classifyNote(note) {
  if (!note) return { available: false, rooms: null };
  if (/매진|예약\s*하실\s*수\s*없/.test(note)) return { available: false, rooms: { remaining: 0, total: null } };
  const m = /(\d+)\s*실\s*(\d+)\s*실/.exec(note);
  if (m) return { available: true, rooms: { remaining: parseInt(m[1], 10), total: parseInt(m[2], 10) } };
  return { available: false, rooms: null };
}

// <input class="spinner-ow ..."> 태그 내부 data-* 로 연령별 요금 추출.
// kbn : 1=성인, 3=소인, 4=유아, 9=영아 (서버 정의)
function _parseFares(trBody) {
  const fares = [];
  const seen = new Set();
  const inputRe = /<input[^>]+class="[^"]*spinner-ow[^"]*"[^>]*>/gi;
  let im;
  while ((im = inputRe.exec(trBody)) !== null) {
    const tag = im[0];
    const kbnM   = /data-kbn=["']?(\d+)/.exec(tag);
    const kbn    = kbnM ? kbnM[1] : null;
    if (!kbn || seen.has(kbn)) continue;    // 같은 row 안 중복 input 제외
    seen.add(kbn);
    const nmM    = /data-kbnname=["']([^"']+)/.exec(tag);
    const fareM  = /data-fare=["']?(\d+)/.exec(tag);
    const mfareM = /data-member_fare=["']?(\d+)/.exec(tag);
    fares.push({
      kbn,
      name:         nmM ? nmM[1].trim() : '',
      price:        fareM  ? parseInt(fareM[1], 10)  : null,
      member_price: mfareM ? parseInt(mfareM[1], 10) : null,
    });
  }
  return fares;
}

function parsePlans(html) {
  const plans = [];
  const trRe = /<tr\s+class="plan[^"]*"([^>]*)>([\s\S]*?)<\/tr>/gi;
  let m;
  while ((m = trRe.exec(html)) !== null) {
    const attrs = m[1];
    const body  = m[2];
    const idM   = /data-trplan=["']?(\d+)/.exec(attrs);
    const nmM   = /class="plan-name"[^>]*>([^<]+)/.exec(body);
    const prM   = /<b\s+class="lead"[^>]*>([\d,]+)<\/b>/.exec(body);
    const naM   = /<td[^>]*colspan=["']?4["']?[^>]*>([\s\S]*?)<\/td>/.exec(body);
    const price = prM ? parseInt(prM[1].replace(/,/g, ''), 10) : null;
    const note  = naM ? naM[1].replace(/<[^>]+>/g, ' ').replace(/\s+/g, ' ').trim() : '';
    const info  = naM ? _classifyNote(note) : { available: Number.isFinite(price), rooms: null };
    const available = info.available && Number.isFinite(price);
    plans.push({
      plan_id:   idM ? idM[1] : '',
      name:      nmM ? nmM[1].trim() : '',
      price:     Number.isFinite(price) ? price : null,
      available,
      note,
      rooms:     info.rooms,    // { remaining, total } — 방 단위 등급(1등 이상)만 수량 노출. 2등실은 null
      fares:     _parseFares(body),
    });
  }
  const bookable = plans.filter(p => p.available && p.price).map(p => p.price);
  const listed   = plans.map(p => p.price).filter(Boolean);
  return {
    krw_min:   bookable.length ? Math.min(...bookable)
             : listed.length   ? Math.min(...listed)
             : null,
    sold_out:  !bookable.length && listed.length > 0,
    plans,
  };
}

// ── /camellia (단건, 하위 호환) : HTML 그대로 반환 ──────────────────────────
async function handleCamelliaSingle(request, cors) {
  const q = new URL(request.url).searchParams;
  const dirKey = (q.get('process') === '2' && q.get('harbor') === '1') ? 'ret' : 'out';
  const date = q.get('date') || q.get('ow_date') || '';
  const number = parseInt(q.get('number') || '1', 10) || 1;
  const cookieStr = await establishSession(dirKey, date, number);
  const html = await fetchPlanHtml(dirKey, date, cookieStr);
  return new Response(html, {
    status:  200,
    headers: { ...cors, 'Content-Type': 'text/html; charset=utf-8' },
  });
}

// ── /camellia/batch : 1 POST + N GET → JSON 배열 ────────────────────────────
function _expandRange(from, to) {
  // from~to (양끝 포함) 일자 배열 생성. 유효성 검증.
  const parse = s => { const [y, m, d] = s.split('-').map(Number); return new Date(y, m - 1, d); };
  const d1 = parse(from), d2 = parse(to);
  if (isNaN(d1.getTime()) || isNaN(d2.getTime()) || d2 < d1) return [];
  const MAX_DAYS = 120;    // 안전 상한
  const days = Math.min(MAX_DAYS, Math.floor((d2 - d1) / 86400000) + 1);
  const out = [];
  for (let i = 0; i < days; i++) {
    const t = new Date(d1.getTime() + i * 86400000);
    const y = t.getFullYear(), m = String(t.getMonth() + 1).padStart(2, '0'), dd = String(t.getDate()).padStart(2, '0');
    out.push(`${y}-${m}-${dd}`);
  }
  return out;
}

async function handleCamelliaBatch(request, cors) {
  const q = new URL(request.url).searchParams;
  const dirKey = q.get('dir') === 'ret' ? 'ret' : 'out';
  // dates CSV 우선, 없으면 from/to range 로 확장
  let dates = (q.get('dates') || '').split(',').map(s => s.trim()).filter(Boolean);
  if (!dates.length && q.get('from') && q.get('to')) {
    dates = _expandRange(q.get('from'), q.get('to'));
  }
  const number = parseInt(q.get('number') || '5', 10) || 5;
  if (!dates.length) {
    return new Response(JSON.stringify({ error: 'dates=CSV 또는 from=YYYY-MM-DD&to=YYYY-MM-DD 필요' }), {
      status: 400, headers: { ...cors, 'Content-Type': 'application/json' },
    });
  }

  // 세션 1회만 수립 (첫 날짜로) — number 적용
  const cookieStr = await establishSession(dirKey, dates[0], number);

  // live 부대비용 추출 (plan GET 과 병렬) — koreaferry 공식 cost 객체
  const feesPromise = fetchLiveFees(cookieStr);

  // N개 날짜 병렬 GET — 세션 쿠키 공유. 속도 vs koreaferry rate limit 균형.
  // BATCH 15 / SLEEP 50ms → 1 chunk(30일) 당 2 batch × 3s = ~6초 (기존 16초 대비).
  // 한 세션에서 15 동시 GET 까지 koreaferry 가 수용. 30+ 는 503 위험.
  const BATCH = 15;
  const SLEEP = 50;
  const results = new Array(dates.length);

  for (let b = 0; b < dates.length; b += BATCH) {
    const slice = dates.slice(b, b + BATCH);
    const offset = b;
    await Promise.all(slice.map(async (date, i) => {
      try {
        const html = await fetchPlanHtml(dirKey, date, cookieStr);
        const parsed = parsePlans(html);
        results[offset + i] = { date, ok: true, ...parsed };
      } catch (e) {
        results[offset + i] = { date, ok: false, error: String(e && e.message || e) };
      }
    }));
    if (b + BATCH < dates.length) await new Promise(r => setTimeout(r, SLEEP));
  }

  const fees = await feesPromise;
  // 응답 : { items, fees } — 하위 호환 위해 items 가 array. fees 는 null 가능.
  return new Response(JSON.stringify({ items: results, fees }), {
    status: 200,
    headers: { ...cors, 'Content-Type': 'application/json; charset=utf-8' },
  });
}

export default {
  async fetch(request, env, ctx) {
    const origin = request.headers.get('Origin') || '';
    const cors   = corsHeaders(origin, env.ALLOWED_ORIGIN);

    if (request.method === 'OPTIONS') {
      return new Response(null, { status: 204, headers: cors });
    }
    if (request.method !== 'GET') {
      return new Response('Method not allowed', { status: 405, headers: cors });
    }
    if (env.ALLOWED_ORIGIN && origin && origin !== env.ALLOWED_ORIGIN) {
      return new Response('Forbidden', { status: 403, headers: { ...cors, 'Content-Type': 'text/plain' } });
    }

    const url = new URL(request.url);
    try {
      if (url.pathname === '/camellia/batch') {
        return await handleCamelliaBatch(request, cors);
      }
      if (url.pathname.startsWith('/camellia')) {
        return await handleCamelliaSingle(request, cors);
      }
      return new Response('Not found — /camellia or /camellia/batch', {
        status: 404,
        headers: { ...cors, 'Content-Type': 'text/plain' },
      });
    } catch (e) {
      return new Response(JSON.stringify({ error: String(e && e.message || e) }), {
        status:  500,
        headers: { ...cors, 'Content-Type': 'application/json' },
      });
    }
  },
};
