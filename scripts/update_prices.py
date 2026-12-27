#!/usr/bin/env python3
"""가족 자산 대시보드용 일별 종가 수집 스크립트 (GitHub Actions에서 실행)."""
import json
import os
import re
import time
import datetime as dt
import urllib.parse
import urllib.request
from zoneinfo import ZoneInfo

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
OUT = os.path.join(ROOT, 'data', 'prices.json')
FIREBASE_URL = os.environ.get('FIREBASE_URL', '').strip().rstrip('/')
HOSTS = ['https://query1.finance.yahoo.com', 'https://query2.finance.yahoo.com']
HEADERS = {'User-Agent': 'Mozilla/5.0 (family-asset-dashboard)'}
EXTRA = ['SPY', 'KRW=X']
OVERLAP_DAYS = 3
FIRST_DEFAULT = '2025-06-01'
SEOUL = ZoneInfo('Asia/Seoul')


def get_json(url, timeout=25):
    req = urllib.request.Request(url, headers=HEADERS)
    with urllib.request.urlopen(req, timeout=timeout) as res:
        return json.loads(res.read().decode('utf-8'))


def candidates(code, prev_sym=None):
    """야후 심볼 후보 목록. 국내 6자리 코드는 .KS(코스피)와 .KQ(코스닥)를 모두 시도한다."""
    if '=' in code or '.' in code or code.startswith('^'):
        return [code]
    if re.fullmatch(r'\d[0-9A-Z]{5}', code):
        base = [code + '.KS', code + '.KQ']
        if prev_sym in base:
            base.remove(prev_sym)
            base.insert(0, prev_sym)
        return base
    return [code]


def load_codes_from_firebase():
    if not FIREBASE_URL:
        return None, None
    data = get_json(FIREBASE_URL + '/family.json')
    tx = (data or {}).get('tx') or []
    if isinstance(tx, dict):
        tx = list(tx.values())
    codes, earliest = set(), None
    for t in tx:
        if not isinstance(t, dict):
            continue
        if str(t.get('type', '')).startswith('현금'):
            continue
        code = str(t.get('code', '')).strip().upper()
        if code:
            codes.add(code)
        d = str(t.get('date', ''))[:10]
        if re.fullmatch(r'\d{4}-\d{2}-\d{2}', d) and (earliest is None or d < earliest):
            earliest = d
    return sorted(codes), earliest


def parse_chart(j):
    result = (j.get('chart') or {}).get('result')
    if not result:
        raise ValueError('결과 없음')
    r = result[0]
    meta = r.get('meta') or {}
    tz = ZoneInfo(meta.get('exchangeTimezoneName') or 'Asia/Seoul')
    quote = ((r.get('indicators') or {}).get('quote') or [{}])[0]
    closes = {}
    for ts, v in zip(r.get('timestamp') or [], quote.get('close') or []):
        if v is None:
            continue
        d = dt.datetime.fromtimestamp(ts, tz).strftime('%Y-%m-%d')
        closes[d] = float(v)
    if not closes:
        raise ValueError('종가 없음')
    last_day = max(closes)
    price = meta.get('regularMarketPrice') or closes[last_day]
    pdate = last_day
    if meta.get('regularMarketTime'):
        pdate = dt.datetime.fromtimestamp(meta['regularMarketTime'], tz).strftime('%Y-%m-%d')
    return {'closes': closes, 'price': float(price), 'date': pdate, 'cur': meta.get('currency', '')}


def fetch_history(sym, start, end):
    p1 = int(dt.datetime.fromisoformat(start).replace(tzinfo=dt.timezone.utc).timestamp())
    p2 = int(dt.datetime.fromisoformat(end).replace(tzinfo=dt.timezone.utc).timestamp())
    last_err = None
    for host in HOSTS:
        url = f'{host}/v8/finance/chart/{urllib.parse.quote(sym)}?period1={p1}&period2={p2}&interval=1d'
        try:
            return parse_chart(get_json(url))
        except Exception as e:
            last_err = e
            time.sleep(1)
    raise last_err


def fetch_any(cands, start, end):
    """후보 심볼을 순서대로 시도해 처음 성공한 (심볼, 결과)를 반환한다."""
    last_err = None
    for sym in cands:
        try:
            return sym, fetch_history(sym, start, end)
        except Exception as e:
            last_err = e
    raise last_err


def main():
    old = {}
    if os.path.exists(OUT):
        with open(OUT, encoding='utf-8') as f:
            old = json.load(f)
    old_symbols = old.get('symbols', {}) or {}

    try:
        codes, earliest = load_codes_from_firebase()
    except Exception as e:
        print('Firebase 읽기 실패:', e)
        codes, earliest = None, None
    if codes is None:
        codes = [c for c in old_symbols if c not in EXTRA]
        print('FIREBASE_URL이 없거나 읽기 실패: 기존 종목 목록을 사용합니다.')

    targets = codes + EXTRA
    end = (dt.datetime.now(SEOUL).date() + dt.timedelta(days=1)).isoformat()
    first = earliest or FIRST_DEFAULT
    first_start = (dt.date.fromisoformat(first) - dt.timedelta(days=10)).isoformat()

    symbols, failed, ok, added = {}, [], 0, 0
    for code in targets:
        prev = old_symbols.get(code, {}) or {}
        prev_closes = prev.get('closes', {}) or {}
        if prev_closes:
            start = (dt.date.fromisoformat(max(prev_closes)) - dt.timedelta(days=OVERLAP_DAYS)).isoformat()
        else:
            start = first_start
        cands = candidates(code, prev.get('sym'))
        try:
            sym, res = fetch_any(cands, start, end)
            merged = dict(prev_closes)
            before = len(merged)
            merged.update(res['closes'])
            new_cnt = len(merged) - before
            added += new_cnt
            symbols[code] = {'sym': sym, 'cur': res['cur'], 'price': res['price'],
                             'date': res['date'], 'closes': merged}
            ok += 1
            print(f'OK   {code} ({sym}) 신규 종가 {new_cnt}개')
        except Exception as e:
            failed.append(code)
            if prev:
                symbols[code] = prev
            print(f'FAIL {code} ({", ".join(cands)}): {e}')
        time.sleep(0.5)

    out = {
        'updated': dt.datetime.now(dt.timezone.utc).isoformat(timespec='seconds'),
        'ok': ok, 'added': added, 'failed': failed, 'symbols': symbols
    }
    os.makedirs(os.path.dirname(OUT), exist_ok=True)
    with open(OUT, 'w', encoding='utf-8') as f:
        json.dump(out, f, ensure_ascii=False, separators=(',', ':'))
    print(f'저장 완료: 성공 {ok}건, 실패 {len(failed)}건, 신규 종가 {added}개')


if __name__ == '__main__':
    main()
