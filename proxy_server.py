"""
fare_optimizer.html 전용 로컬 프록시 서버 — CORS 우회용.

사용법:
    # 기존 `python -m http.server 3000` 대신 이걸 실행
    python proxy_server.py

구조:
    /                        → fare_optimizer.html 기본 페이지
    /<file>                  → 정적 파일 그대로 (SimpleHTTPRequestHandler 상속)
    /serpapi?...             → https://serpapi.com/search.json 으로 투명 프록시
    /camellia?...            → koreaferry.co.kr 세션 호출 대행 (단건, HTML 반환)
    /camellia/batch?dir=out|ret&dates=YYYY-MM-DD,... (CSV)
    /camellia/batch?dir=out|ret&from=YYYY-MM-DD&to=YYYY-MM-DD (range)
                             → 1 POST 세션 + N GET → JSON 배열 (파싱 서버사이드)

의존성: Python 표준 라이브러리만 — pip install 없음.
포트: 3000 (환경변수 PORT 로 변경 가능)
"""

import json
import os
import re
import sys
import http.cookiejar
from datetime import datetime, timedelta
from http.server import HTTPServer, SimpleHTTPRequestHandler
from urllib.parse import urlparse, parse_qs, urlencode
from urllib.request import Request, urlopen, build_opener, HTTPCookieProcessor
from urllib.error import HTTPError, URLError


def _expand_range(from_s, to_s, max_days=120):
    """from~to 양끝 포함 날짜 CSV 확장. 유효성 검증."""
    try:
        d1 = datetime.strptime(from_s, '%Y-%m-%d').date()
        d2 = datetime.strptime(to_s,   '%Y-%m-%d').date()
    except Exception:
        return []
    if d2 < d1:
        return []
    span = min(max_days, (d2 - d1).days + 1)
    return [(d1 + timedelta(days=i)).strftime('%Y-%m-%d') for i in range(span)]


SERPAPI_BASE = 'https://serpapi.com/search.json'
CAMELLIA_BASE = 'https://www.koreaferry.co.kr'
CAMELLIA_POST = CAMELLIA_BASE + '/rs/idv/reservation/index_post'
CAMELLIA_PLAN_FMT = CAMELLIA_BASE + '/rs/idv/reservation/plan/{process}/{harbor}/{date}'
PORT = int(os.environ.get('PORT', 3000))


def fetch_camellia(params):
    """2-step 세션 : POST 로 세션 쿠키 수립 후 GET 으로 실제 가격 HTML 수신.

    params 는 쿼리에서 받아온 dict (모두 문자열).
    필수 : oufuku(1편도/2왕복), ow, ow_date, rt, rt_date, number, process, harbor, date
    """
    jar = http.cookiejar.CookieJar()
    opener = build_opener(HTTPCookieProcessor(jar))
    opener.addheaders = [
        ('User-Agent', 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) fare_optimizer_proxy'),
        ('Accept-Language', 'ko-KR,ko;q=0.9'),
        ('Accept', 'text/html,application/xhtml+xml'),
        ('Referer', CAMELLIA_BASE + '/'),
    ]
    # Step 1 : POST 세션 수립
    post_fields = {
        'oufuku': params.get('oufuku', '1'),
        'ow':     params.get('ow', '2'),
        'ow_date': params.get('ow_date', ''),
        'rt':     params.get('rt', '1'),
        'rt_date': params.get('rt_date', ''),
        'number': params.get('number', '1'),
    }
    post_body = urlencode(post_fields).encode('utf-8')
    post_req = Request(CAMELLIA_POST, data=post_body, method='POST')
    post_req.add_header('Content-Type', 'application/x-www-form-urlencoded')
    opener.open(post_req, timeout=20).read()
    # Step 2 : GET plan HTML
    plan_url = CAMELLIA_PLAN_FMT.format(
        process=params.get('process', '1'),
        harbor=params.get('harbor', '2'),
        date=params.get('date', params.get('ow_date', '')),
    )
    with opener.open(plan_url, timeout=20) as r:
        return r.read().decode('utf-8', errors='replace')


# ── batch : 1 POST + N GET → 파싱된 JSON 배열 ──────────────────────────────
_TR_RE    = re.compile(r'<tr\s+class="plan[^"]*"([^>]*)>([\s\S]*?)</tr>', re.I)
_ID_RE    = re.compile(r'data-trplan=["\']?(\d+)')
_NAME_RE  = re.compile(r'class="plan-name"[^>]*>([^<]+)')
_PRICE_RE = re.compile(r'<b\s+class="lead"[^>]*>([\d,]+)</b>')
_NA_RE    = re.compile(r'<td[^>]*colspan=["\']?4["\']?[^>]*>([\s\S]*?)</td>')
_TAG_RE   = re.compile(r'<[^>]+>')


_SOLD_OUT_RE = re.compile(r'매진|예약\s*하실\s*수\s*없')
_QTY_RE      = re.compile(r'(\d+)\s*실\s*(\d+)\s*실')
_INPUT_RE    = re.compile(r'<input[^>]+class="[^"]*spinner-ow[^"]*"[^>]*>', re.I)
_KBN_RE      = re.compile(r'''data-kbn=["']?(\d+)''')
_KBNNAME_RE  = re.compile(r'''data-kbnname=["']([^"']+)''')
_DFARE_RE    = re.compile(r'''data-fare=["']?(\d+)''')
_MFARE_RE    = re.compile(r'''data-member_fare=["']?(\d+)''')


def _classify_note(note):
    """note 로 가용성 + 잔여실 수량 판정 — worker 와 동일.
    반환 : (available: bool, rooms: dict|None)
      rooms = {'remaining': N, 'total': M} 또는 매진이면 {'remaining':0,'total':None}, 미지원 등급이면 None
    """
    if not note:
        return False, None
    if _SOLD_OUT_RE.search(note):
        return False, {'remaining': 0, 'total': None}
    qm = _QTY_RE.search(note)
    if qm:
        return True, {'remaining': int(qm.group(1)), 'total': int(qm.group(2))}
    return False, None


def _parse_fares(tr_body):
    """<input class='spinner-ow'> 태그 data-* 로 연령별 요금 추출."""
    fares = []
    seen = set()
    for m in _INPUT_RE.finditer(tr_body):
        tag = m.group(0)
        kbn_m = _KBN_RE.search(tag)
        if not kbn_m:
            continue
        kbn = kbn_m.group(1)
        if kbn in seen:
            continue
        seen.add(kbn)
        nm_m    = _KBNNAME_RE.search(tag)
        fare_m  = _DFARE_RE.search(tag)
        mfare_m = _MFARE_RE.search(tag)
        fares.append({
            'kbn':          kbn,
            'name':         nm_m.group(1).strip() if nm_m else '',
            'price':        int(fare_m.group(1))  if fare_m  else None,
            'member_price': int(mfare_m.group(1)) if mfare_m else None,
        })
    return fares


def parse_plans(html):
    plans = []
    for m in _TR_RE.finditer(html):
        attrs, body = m.group(1), m.group(2)
        id_m    = _ID_RE.search(attrs)
        name_m  = _NAME_RE.search(body)
        price_m = _PRICE_RE.search(body)
        na_m    = _NA_RE.search(body)
        price = int(price_m.group(1).replace(',', '')) if price_m else None
        note = ''
        if na_m:
            note = _TAG_RE.sub(' ', na_m.group(1))
            note = ' '.join(note.split())
        # colspan=4 cell 없으면 표준 '예약 가능' / 있으면 note 로 판정
        if na_m:
            av, rooms = _classify_note(note)
            available = av and bool(price)
        else:
            available = bool(price)
            rooms = None
        plans.append({
            'plan_id':   id_m.group(1) if id_m else '',
            'name':      name_m.group(1).strip() if name_m else '',
            'price':     price,
            'available': available,
            'note':      note,
            'rooms':     rooms,   # {remaining, total} — 방 단위 등급(1등 이상)만. 2등은 None
            'fares':     _parse_fares(body),
        })
    bookable = [p['price'] for p in plans if p['available'] and p['price']]
    listed   = [p['price'] for p in plans if p['price']]
    return {
        'krw_min':  min(bookable) if bookable else (min(listed) if listed else None),
        'sold_out': (not bookable) and bool(listed),
        'plans':    plans,
    }


def fetch_camellia_batch(dir_key, dates, number=5):
    """1 POST + N GET. 세션 쿠키 재사용. JSON 직렬화 가능 dict 리스트 반환.
    number 기본 5 — 1등 2/4/5인실 및 특등실까지 매진/가용 상태가 정확히 반환됨.
    """
    for_return = (dir_key == 'ret')
    jar = http.cookiejar.CookieJar()
    opener = build_opener(HTTPCookieProcessor(jar))
    opener.addheaders = [
        ('User-Agent', 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) fare_optimizer_proxy'),
        ('Accept-Language', 'ko-KR,ko;q=0.9'),
        ('Accept', 'text/html,application/xhtml+xml'),
        ('Referer', CAMELLIA_BASE + '/'),
    ]
    # Step 1 : 첫 날짜로 POST 세션 수립
    seed = dates[0] if dates else ''
    post_fields = {
        'oufuku':  '1',
        'ow':      '1' if for_return else '2',
        'ow_date': seed,
        'rt':      '2' if for_return else '1',
        'rt_date': '',
        'number':  str(number),
    }
    post_body = urlencode(post_fields).encode('utf-8')
    post_req = Request(CAMELLIA_POST, data=post_body, method='POST')
    post_req.add_header('Content-Type', 'application/x-www-form-urlencoded')
    opener.open(post_req, timeout=20).read()

    # live 부대비용 (cost) 추출 — /rs/idv/reservation 페이지의 cost = {ow, rt} JS 객체
    fees = None
    try:
        with opener.open(CAMELLIA_BASE + '/rs/idv/reservation', timeout=15) as fr:
            fees_html = fr.read().decode('utf-8', errors='replace')
        fees_m = re.search(r'cost\s*=\s*\{([\s\S]+?)\};', fees_html)
        if fees_m:
            def _parse_block(s):
                out = {}
                for km in re.finditer(r"['\"](\w+)['\"]\s*:\s*(\d+)", s):
                    out[km.group(1)] = int(km.group(2))
                return out
            ow_m = re.search(r"['\"]ow['\"]\s*:\s*\{([^}]+)\}", fees_m.group(1))
            rt_m = re.search(r"['\"]rt['\"]\s*:\s*\{([^}]+)\}", fees_m.group(1))
            if ow_m and rt_m:
                fees = {'ow': _parse_block(ow_m.group(1)), 'rt': _parse_block(rt_m.group(1))}
    except Exception:
        pass

    process = '2' if for_return else '1'
    harbor  = '1' if for_return else '2'
    results = []
    for date in dates:
        plan_url = CAMELLIA_PLAN_FMT.format(process=process, harbor=harbor, date=date)
        try:
            with opener.open(plan_url, timeout=20) as r:
                html = r.read().decode('utf-8', errors='replace')
            parsed = parse_plans(html)
            results.append({'date': date, 'ok': True, **parsed})
        except Exception as e:
            results.append({'date': date, 'ok': False, 'error': str(e)})
    # 응답 : {items, fees} — 하위 호환 위해 items 는 array
    return {'items': results, 'fees': fees}


class ProxyHandler(SimpleHTTPRequestHandler):
    def _send_cors_headers(self):
        self.send_header('Access-Control-Allow-Origin', '*')
        self.send_header('Access-Control-Allow-Methods', 'GET, OPTIONS')
        self.send_header('Access-Control-Allow-Headers', '*')

    def do_OPTIONS(self):
        self.send_response(204)
        self._send_cors_headers()
        self.end_headers()

    def do_GET(self):
        parsed = urlparse(self.path)
        if parsed.path == '/serpapi':
            # 전달받은 쿼리를 그대로 SerpApi 에 통과
            target = f'{SERPAPI_BASE}?{parsed.query}'
            try:
                req = Request(target, headers={'User-Agent': 'Mozilla/5.0 fare_optimizer_proxy'})
                with urlopen(req, timeout=30) as r:
                    status = r.status
                    data = r.read()
                    content_type = r.getheader('Content-Type', 'application/json')
                self.send_response(status)
                self.send_header('Content-Type', content_type)
                self._send_cors_headers()
                self.end_headers()
                self.wfile.write(data)
            except HTTPError as e:
                # SerpApi 가 보낸 에러(401/429 등)를 그대로 전달
                body = e.read() if hasattr(e, 'read') else str(e).encode()
                self.send_response(e.code)
                self.send_header('Content-Type', 'application/json')
                self._send_cors_headers()
                self.end_headers()
                self.wfile.write(body)
            except URLError as e:
                self.send_response(502)
                self.send_header('Content-Type', 'application/json')
                self._send_cors_headers()
                self.end_headers()
                self.wfile.write(f'{{"error":"Upstream failed: {e.reason}"}}'.encode())
            except Exception as e:
                self.send_response(500)
                self.send_header('Content-Type', 'application/json')
                self._send_cors_headers()
                self.end_headers()
                self.wfile.write(f'{{"error":"Proxy error: {e}"}}'.encode())
        elif parsed.path == '/camellia/batch':
            qs = parse_qs(parsed.query)
            dir_key = (qs.get('dir', [''])[0]) == 'ret' and 'ret' or 'out'
            dates = [d.strip() for d in (qs.get('dates', [''])[0]).split(',') if d.strip()]
            # dates CSV 없으면 from/to range 로 확장
            if not dates and qs.get('from') and qs.get('to'):
                dates = _expand_range(qs.get('from', [''])[0], qs.get('to', [''])[0])
            try:
                number = int(qs.get('number', ['5'])[0]) or 5
            except Exception:
                number = 5
            if not dates:
                self.send_response(400)
                self.send_header('Content-Type', 'application/json')
                self._send_cors_headers()
                self.end_headers()
                self.wfile.write(b'{"error":"dates query required (CSV)"}')
                return
            try:
                results = fetch_camellia_batch(dir_key, dates, number)
                body = json.dumps(results, ensure_ascii=False).encode('utf-8')
                self.send_response(200)
                self.send_header('Content-Type', 'application/json; charset=utf-8')
                self._send_cors_headers()
                self.end_headers()
                self.wfile.write(body)
            except HTTPError as e:
                body_raw = e.read() if hasattr(e, 'read') else str(e).encode()
                self.send_response(e.code)
                self.send_header('Content-Type', 'application/json')
                self._send_cors_headers()
                self.end_headers()
                self.wfile.write(body_raw)
            except URLError as e:
                self.send_response(502)
                self.send_header('Content-Type', 'application/json')
                self._send_cors_headers()
                self.end_headers()
                self.wfile.write(f'{{"error":"Camellia batch upstream failed: {e.reason}"}}'.encode())
            except Exception as e:
                self.send_response(500)
                self.send_header('Content-Type', 'application/json')
                self._send_cors_headers()
                self.end_headers()
                self.wfile.write(f'{{"error":"Camellia batch error: {e}"}}'.encode())
        elif parsed.path == '/camellia':
            qs = parse_qs(parsed.query)
            params = {k: v[0] for k, v in qs.items() if v}
            try:
                html = fetch_camellia(params)
                self.send_response(200)
                self.send_header('Content-Type', 'text/html; charset=utf-8')
                self._send_cors_headers()
                self.end_headers()
                self.wfile.write(html.encode('utf-8'))
            except HTTPError as e:
                body = e.read() if hasattr(e, 'read') else str(e).encode()
                self.send_response(e.code)
                self.send_header('Content-Type', 'text/plain; charset=utf-8')
                self._send_cors_headers()
                self.end_headers()
                self.wfile.write(body)
            except URLError as e:
                self.send_response(502)
                self.send_header('Content-Type', 'application/json')
                self._send_cors_headers()
                self.end_headers()
                self.wfile.write(f'{{"error":"Camellia upstream failed: {e.reason}"}}'.encode())
            except Exception as e:
                self.send_response(500)
                self.send_header('Content-Type', 'application/json')
                self._send_cors_headers()
                self.end_headers()
                self.wfile.write(f'{{"error":"Camellia proxy error: {e}"}}'.encode())
        else:
            # 그 외는 정적 파일 서빙
            return super().do_GET()


def main():
    print(f'proxy_server.py : http://localhost:{PORT}')
    print(f'  /serpapi?...    → {SERPAPI_BASE}?...')
    print(f'  /camellia?...   → {CAMELLIA_BASE}/rs/idv/reservation/* (2-step)')
    print(f'  정적 파일        → ./ (현재 디렉토리)')
    print(f'  Ctrl+C 로 종료')
    try:
        HTTPServer(('', PORT), ProxyHandler).serve_forever()
    except KeyboardInterrupt:
        print('\n종료')
        sys.exit(0)


if __name__ == '__main__':
    main()
