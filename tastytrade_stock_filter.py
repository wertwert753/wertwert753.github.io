"""Read-only tastytrade watchlist screening with OAuth refresh authentication.

Install: pip install requests python-dotenv yfinance
Create a .env file beside this script with:
    TASTYTRADE_CLIENT_SECRET=your_client_secret
    TASTYTRADE_REFRESH_TOKEN=your_refresh_token
    TASTYTRADE_BASE_URL=https://api.tastyworks.com
    TASTYTRADE_ACCOUNT_NUMBER=your_account_number
Optional: TASTYTRADE_CLIENT_ID=your_client_id
Sandbox: https://api.cert.tastyworks.com (sandbox credentials required).

Run: python tastytrade_stock_filter.py
Or:  python tastytrade_stock_filter.py SIDU CIFR ABEV
Checks instrument flags, latest unadjusted 1-minute close, and a broker
OTO dry-run with a whole-share market entry and GTC stop-market exit.
Dry-run approval is not proof of a working stop. No live orders are submitted.
"""
import argparse
import json
import re
import os
import sys
import time
from pathlib import Path
from decimal import Decimal, ROUND_DOWN, InvalidOperation
from urllib.parse import quote

import requests
from dotenv import load_dotenv

APP_DIR = Path(__file__).resolve().parent
load_dotenv(APP_DIR / "tastytrade.env")

WATCHLIST = [
    "BTQ",
    "GEMI",
    "TDIC",
    "CAPR",
    "RAYA",
    "AREC",
    "PMVP",
    "ALGS",
    "RXT",
    "ENVX",
    "SPRY",
    "DPRO",
    "RCAT",
    "POET",
    "ASPI",
    "CCCC",
    "DDD",
    "LCID",
    "BTDR",
    "IBRX",
    "SOUN",
    "COTY",
    "QS",
    "UWMC",
    "WOOF",
    "NXDR",
    "SABR",
    "GT",
    "UAA",
    "MBLY",
    "FLO",
    "BBAI",
    "ACHR",
    "JOBY",
    "LIDR",
    "STLA",
    "LAES",
    "ANNX",
    "AMC",
    "HCAI",
    "NXL",
    "CANG",
    "AUUD",
    "ATER",
    "FAMI", "NIVF", "SRFM", "RUBI", "NWGL", "SXTC", "CANG", "HAIN",
    "OMSW", "CSTE", "BTTC", "FOFO", "AUUD", "CCOI", "FGL", "AZI",
    "ATER", "ZNB", "YSXT", "DWTX",
    "MB", "ESYN", "TMCR", "TGEN", "KOS", "JAGU", "GNSS", "NUAI", "LUMN", "HIT",
    "USAR", "AUR", "ACHR", "JOBY", "UAA", "IBRX", "GANX", "CLSK", "MARA", "GRAB"
]




BASE_URL = os.getenv('TASTYTRADE_BASE_URL', 'https://api.tastyworks.com').rstrip('/')
ALLOWED_URLS = {'https://api.tastyworks.com', 'https://api.cert.tastyworks.com'}
TIMEOUT = 30
_access_token = None
_token_expiration = 0.0


def get_access_token(force_refresh=False):
    """Return a cached access token, refreshing before it expires."""
    global _access_token, _token_expiration
    if not force_refresh and _access_token and time.monotonic() < _token_expiration:
        return _access_token

    if BASE_URL not in ALLOWED_URLS:
        raise ValueError('Invalid tastytrade API base URL; refusing to send credentials.')

    client_secret = os.getenv('TASTYTRADE_CLIENT_SECRET')
    refresh_token = os.getenv('TASTYTRADE_REFRESH_TOKEN')
    if not client_secret or not refresh_token:
        raise ValueError('Set TASTYTRADE_CLIENT_SECRET and TASTYTRADE_REFRESH_TOKEN in .env.')

    payload = {
        'grant_type': 'refresh_token',
        'client_secret': client_secret,
        'refresh_token': refresh_token,
    }
    client_id = os.getenv('TASTYTRADE_CLIENT_ID')
    if client_id:
        payload['client_id'] = client_id

    started = time.monotonic()
    response = requests.post(
        f'{BASE_URL}/oauth/token',
        json=payload,
        headers={
            'Accept': 'application/json',
            'User-Agent': 'StockTrader/1.0',
        },
        timeout=TIMEOUT,
        allow_redirects=False,
    )
    if response.status_code != 200:
        # Do not print authentication response bodies or secrets.
        raise RuntimeError(f'OAuth token refresh failed (HTTP {response.status_code}).')

    data = response.json()
    token = data.get('access_token')
    if not isinstance(token, str) or not token:
        raise RuntimeError('OAuth response did not contain an access token.')
    expires_in = int(data.get('expires_in', 900))
    if expires_in <= 0:
        raise RuntimeError('OAuth response contained an invalid expiration.')
    _access_token = token
    _token_expiration = started + max(0, expires_in - 60)
    return _access_token


def get_headers():
    return {
        'Authorization': f'Bearer {get_access_token()}',
        'Accept': 'application/json',
        'User-Agent': 'StockTrader/1.0',
    }


def api_get(path, params=None):
    """Read data, retry authentication once, and back off on transient errors."""
    if BASE_URL not in ALLOWED_URLS or not path.startswith('/'):
        raise ValueError('Invalid API destination.')
    refreshed = False
    retries = 0
    while True:
        response = requests.get(
            BASE_URL + path,
            params=params,
            headers=get_headers(),
            timeout=TIMEOUT,
            allow_redirects=False,
        )
        if response.status_code == 401 and not refreshed:
            get_access_token(force_refresh=True)
            refreshed = True
            continue
        if response.status_code in (429, 500, 502, 503, 504) and retries < 3:
            delay = 2 ** retries
            retry_after = response.headers.get('Retry-After', '')
            if retry_after.isdigit():
                delay = max(delay, int(retry_after))
            if delay > 60:
                raise RuntimeError('Broker requests a longer retry delay; run again later.')
            time.sleep(delay)
            retries += 1
            continue
        if response.status_code != 200:
            raise RuntimeError(f'API GET {path} failed (HTTP {response.status_code}).')
        return response.json()


def normalize_symbols(symbols):
    return list(dict.fromkeys(s.strip().upper() for s in symbols if s.strip()))


def get_equities(symbols):
    """Fetch equity definitions in small batches, following pagination."""
    symbols = normalize_symbols(symbols)
    equities = {}
    for start in range(0, len(symbols), 50):
        batch = symbols[start:start + 50]
        page = 0
        while True:
            params = [('symbol[]', symbol) for symbol in batch]
            params += [('per-page', len(batch)), ('page-offset', page)]
            result = api_get('/instruments/equities', params)
            items = result['data']['items']
            if not isinstance(items, list):
                raise RuntimeError('Unexpected equity response format.')
            for equity in items:
                symbol = equity.get('symbol')
                if symbol in batch:
                    equities[symbol] = equity
            total_pages = int((result.get('pagination') or {}).get('total-pages', 1))
            page += 1
            if page >= total_pages or not items:
                break
    return equities


def exclusion_reasons(equity):
    """Fail closed when important instrument eligibility flags are missing."""
    if equity is None:
        return ['symbol not returned by tastytrade']
    reasons = []
    if equity.get('active') is not True:
        reasons.append('inactive or active status unknown')
    for field, label in (
        ('is-closing-only', 'closing-only'),
        ('is-illiquid', 'illiquid'),
        ('is-etf', 'ETF'),
        ('is-index', 'index'),
    ):
        value = equity.get(field)
        if value is True:
            reasons.append(label)
        elif value is not False:
            reasons.append(f'{field} status unknown')
    if equity.get('halted-at'):
        reasons.append('halt timestamp reported')
    return reasons


def screen_stocks(symbols):
    """Return (eligible_candidates, exclusions_with_reasons)."""
    symbols = normalize_symbols(symbols)
    equities = get_equities(symbols)
    eligible, excluded = [], {}
    for symbol in symbols:
        reasons = exclusion_reasons(equities.get(symbol))
        if reasons:
            excluded[symbol] = reasons
        else:
            eligible.append(symbol)
    return eligible, excluded


def filter_tradeable_stocks(symbols):
    """Compatibility helper: return only candidates passing instrument checks."""
    return screen_stocks(symbols)[0]


def account_number():
    account = os.getenv('TASTYTRADE_ACCOUNT_NUMBER', '').strip()
    if not re.fullmatch(r'[A-Za-z0-9]+', account):
        raise ValueError('Set TASTYTRADE_ACCOUNT_NUMBER in .env.')
    return account


def calculate_stop(price, stop_loss_pct=0.10, equity=None):
    """Round down to the broker's applicable tick (default one cent)."""
    price = Decimal(str(price))
    pct = Decimal(str(stop_loss_pct))
    if not price.is_finite() or not pct.is_finite() or price <= 0 or not 0 < pct < 1:
        raise ValueError('Invalid price or stop-loss fraction.')
    raw = price - Decimal(str(".01"))
    tick = Decimal('0.01')
    ticks = (equity or {}).get('tick-sizes') or []
    if ticks:
        for item in ticks:
            threshold = item.get('threshold')
            if threshold is None or raw < Decimal(str(threshold)):
                tick = Decimal(str(item['value']))
                break
    if not tick.is_finite() or tick <= 0:
        raise ValueError('Invalid broker tick size.')
    stop = (raw / tick).to_integral_value(rounding=ROUND_DOWN) * tick
    if not 0 < stop < price:
        raise ValueError('Invalid rounded stop price.')
    return stop


def build_stop_oto(symbol, current_price, quantity=1, stop_loss_pct=0.10, equity=None):
    if isinstance(quantity, bool) or not isinstance(quantity, int) or quantity < 1:
        raise ValueError('Quantity must be a positive whole number of shares.')
    stop = calculate_stop(current_price, stop_loss_pct, equity)
    def leg(action):
        return {'instrument-type': 'Equity', 'symbol': symbol,
                'quantity': str(quantity), 'action': action}
    return {
        'type': 'OTO',
        'trigger-order': {'order-type': 'Market', 'time-in-force': 'Day',
                          'legs': [leg('Buy to Open')]},
        'orders': [{'order-type': 'Stop', 'time-in-force': 'GTC',
                    'stop-trigger': format(stop, 'f'),
                    'legs': [leg('Sell to Close')]}],
    }


def dry_run_stop_oto(payload):
    """Only call the dry-run endpoint; never route orders to a market."""
    if BASE_URL not in ALLOWED_URLS:
        raise ValueError('Invalid API destination.')
    path = f'/accounts/{quote(account_number(), safe="")}/complex-orders/dry-run'
    refreshed = False
    retries = 0
    while True:
        response = requests.post(BASE_URL + path, headers=get_headers(),
                                 json=payload, timeout=TIMEOUT,
                                 allow_redirects=False)
        if response.status_code == 401 and not refreshed:
            get_access_token(force_refresh=True)
            refreshed = True
            continue
        if response.status_code in (429, 500, 502, 503, 504) and retries < 3:
            delay = 2 ** retries
            retry_after = response.headers.get('Retry-After', '')
            if retry_after.isdigit():
                delay = max(delay, int(retry_after))
            if delay > 60:
                raise RuntimeError('Broker requests a longer retry delay.')
            time.sleep(delay)
            retries += 1
            continue
        return response


def describe_issues(issues):
    if isinstance(issues, list):
        return '; '.join(describe_issues(item) for item in issues)
    if isinstance(issues, dict):
        text = ': '.join(str(issues[k]) for k in ('code', 'message') if issues.get(k))
        nested = issues.get('errors')
        return '; '.join(x for x in (text, describe_issues(nested) if nested else '') if x) or 'Unspecified broker issue'
    return str(issues)


def evaluate_dry_run(response):
    """Fail closed on warnings, rejections and unexpected responses."""
    try:
        body = response.json()
    except ValueError:
        return False, f'HTTP {response.status_code}: non-JSON response'
    if not isinstance(body, dict):
        return False, 'Unexpected broker response'
    if response.status_code not in (200, 201):
        error = body.get('error') or body.get('errors')
        return False, f'HTTP {response.status_code}: {describe_issues(error) if error else "dry-run failed"}'
    if body.get('error') or body.get('errors') or body.get('warnings'):
        return False, describe_issues(body.get('error') or body.get('errors') or body.get('warnings'))
    data = body.get('data')
    if not isinstance(data, dict):
        return False, 'Missing dry-run data'
    for key in ('error', 'errors', 'warnings'):
        if data.get(key):
            return False, f'{key}: {describe_issues(data[key])}'
    complex_order = data.get('complex-order')
    if not isinstance(complex_order, dict) or not complex_order:
        return False, 'No complex-order confirmation in dry-run response'
    # If the broker echoes component orders, detect explicit rejections.
    for order in (complex_order.get('orders') or []) + [complex_order.get('trigger-order') or {}]:
        if isinstance(order, dict) and (order.get('reject-reason') or str(order.get('status', '')).lower() == 'rejected'):
            return False, str(order.get('reject-reason') or 'Component order rejected')
    return True, 'Market entry + GTC stop-market OTO dry-run passed'


def supports_stop_market(symbol, current_price, quantity=1, stop_loss_pct=0.10, equity=None):
    """Return (passed, reason) for this proposed entry and protective exit."""
    try:
        payload = build_stop_oto(symbol, current_price, quantity, stop_loss_pct, equity)
        return evaluate_dry_run(dry_run_stop_oto(payload))
    except (requests.RequestException, ValueError, RuntimeError, InvalidOperation, KeyError, TypeError) as exc:
        return False, f'Verification failed: {exc}'


def latest_close(symbol):
    import yfinance as yf
    history = yf.Ticker(symbol).history(period='5d', interval='1m',
                                       auto_adjust=False, prepost=False)
    if history.empty:
        raise ValueError('No price data from yfinance')
    closes = history['Close'].dropna()
    if closes.empty:
        raise ValueError('No valid close from yfinance')
    price = Decimal(str(closes.iloc[-1]))
    if not price.is_finite() or price <= 0:
        raise ValueError('Invalid close from yfinance')
    return price, str(closes.index[-1])


def screen_stop_market_stocks(symbols, quantity=1, stop_loss_pct=0.10,
                              min_price=1, max_price=5, delay=0.5, verbose=True):
    """Return passed symbols and exclusion reasons, with no live submissions.

    Price interval is [min_price, max_price). Use min_price=0 for all
    positive prices under the upper bound. The last close can be stale.
    """
    account_number()
    import yfinance  # Fail early if the dependency is missing.
    low, high = Decimal(str(min_price)), Decimal(str(max_price))
    if not low.is_finite() or not high.is_finite() or not 0 <= low < high:
        raise ValueError('Invalid price range.')
    if isinstance(quantity, bool) or not isinstance(quantity, int) or quantity < 1:
        raise ValueError('Quantity must be a positive whole number.')
    calculate_stop(Decimal('10'), stop_loss_pct)
    symbols = normalize_symbols(symbols)
    equities = get_equities(symbols)
    approved, excluded = [], {}
    for symbol in symbols:
        equity = equities.get(symbol)
        reasons = exclusion_reasons(equity)
        if reasons:
            excluded[symbol] = reasons
        else:
            try:
                price, as_of = latest_close(symbol)
                if not low <= price < high:
                    excluded[symbol] = [f'Last close ${price} outside [{low}, {high})']
                else:
                    stop = calculate_stop(price, stop_loss_pct, equity)
                    passed, reason = supports_stop_market(symbol, price, quantity, stop_loss_pct, equity)
                    if passed:
                        approved.append(symbol)
                        if verbose:
                            print(f'{symbol}: PASSED | close ${price} | stop ${stop} | {as_of}', flush=True)
                    else:
                        excluded[symbol] = [reason]
            except Exception as exc:
                excluded[symbol] = [f'Could not verify: {exc}']
        if symbol in excluded and verbose:
            print(f'{symbol}: EXCLUDED | {"; ".join(excluded[symbol])}', flush=True)
        if delay > 0:
            time.sleep(delay)
    return approved, excluded


def filter_stop_market_stocks(symbols, **kwargs):
    """Return only symbols passing price, instrument and OTO checks."""
    return screen_stop_market_stocks(symbols, **kwargs)[0]


def check_watchlist(symbols=None, *, instrument_only=False, quantity=1, stop_loss_pct=0.10,
                    min_price=1, max_price=5, delay=0.5, verbose=False):
    """Return (approved symbols, exclusions by symbol). stop_loss_pct is a fraction."""
    symbols = WATCHLIST if symbols is None else symbols
    if instrument_only:
        return screen_stocks(symbols)
    return screen_stop_market_stocks(symbols, quantity=quantity, stop_loss_pct=stop_loss_pct,
                                     min_price=min_price, max_price=max_price, delay=delay, verbose=verbose)


def main(default_symbols=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('symbols', nargs='*', help='Default: the configured watchlist')
    parser.add_argument('--quantity', type=int, default=1)
    parser.add_argument('--stop-loss-pct', type=float, default=10.0, help='Percentage, e.g. 10')
    parser.add_argument('--min-price', type=float, default=0.0)
    parser.add_argument('--max-price', type=float, default=5.0, help='Exclusive upper bound')
    parser.add_argument('--instrument-only', action='store_true', help='Skip price and OTO checks')
    args = parser.parse_args()
    symbols = normalize_symbols(args.symbols or (WATCHLIST if default_symbols is None else default_symbols))
    print(f'Checking {len(symbols)} symbols on {BASE_URL}')
    try:
        approved, excluded = check_watchlist(
            symbols, instrument_only=args.instrument_only, quantity=args.quantity,
            stop_loss_pct=args.stop_loss_pct / 100, min_price=args.min_price,
            max_price=args.max_price, verbose=True)
    except (requests.RequestException, ValueError, RuntimeError, KeyError, TypeError, ImportError, InvalidOperation) as exc:
        print(f'Screening failed: {exc}', file=sys.stderr)
        return 1
    label = 'Instrument candidates' if args.instrument_only else 'Passed OTO stop-market dry-run'
    print(f'\n{label} ({len(approved)}):')
    print(json.dumps(approved, indent=4))
    print(f'\nExcluded ({len(excluded)}):')
    for symbol, reasons in excluded.items():
        print(f'{symbol}: {", ".join(reasons)}')
    print('\nNo live orders submitted.')
    if not args.instrument_only:
        print('A pass is not a live stop or a guarantee of later acceptance/fill.')
        print('Exclusions may reflect account, price, timing or order restrictions.')
    return 0


if __name__ == '__main__':
    sys.exit(main())
