"""Sophia Cloud v0.6: private read-only journal; trading fails closed."""
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from decimal import Decimal
from urllib.parse import urlsplit
import hmac
import os
import socket
import ssl

from fastapi import FastAPI, Header, HTTPException

MODE = os.getenv('SOPHIA_ENGINE_MODE', 'MONITOR_ONLY')
if MODE not in ('MONITOR_ONLY', 'PAPER_PILOT'):
    raise RuntimeError('Unsupported SOPHIA_ENGINE_MODE')
if os.getenv('SOPHIA_REAL_ORDERS_ENABLED', 'false').lower() in ('1', 'true', 'yes'):
    raise RuntimeError('Real orders are not supported')
PILOT = None
ACCEPTANCE = None

@asynccontextmanager
async def lifespan(app: FastAPI):
    global PILOT
    if MODE == 'PAPER_PILOT' and os.getenv('SOPHIA_PAPER_ORDERS_ENABLED', 'false').lower() == 'true':
        if not os.getenv('SOPHIA_DATABASE_URL', '').startswith(('postgresql://', 'postgres://')):
            raise RuntimeError('Paper pilot requires persistent Postgres storage')
        import threading
        from .pilot import Pilot
        from .feed import FeedCore
        feed = FeedCore(stale_after=float(os.getenv('SOPHIA_FEED_STALE_SECONDS', '15'))) if os.getenv('SOPHIA_FEED_MODE', 'ws') == 'ws' else None
        PILOT = Pilot(os.getenv('SOPHIA_DATABASE_URL', ''), os.getenv('SOPHIA_PILOT_SCHEMA', 'sophia_pilot'), feed=feed)
        threading.Thread(target=PILOT.run, daemon=True, name='paper-pilot').start()
        from .um_diagnostic import worker
        threading.Thread(target=worker, daemon=True, name='public-data-check').start()
        if os.getenv('SOPHIA_ACCEPTANCE', '') == 'run':
            def _accept():
                global ACCEPTANCE
                import json
                from .acceptance import run_boot_acceptance
                try:
                    ACCEPTANCE = run_boot_acceptance(os.getenv('SOPHIA_DATABASE_URL', ''))
                except Exception as exc:
                    ACCEPTANCE = {'error': type(exc).__name__}
                print(json.dumps({'message': 'ACCEPTANCE_RESULT ' + json.dumps(ACCEPTANCE, default=str), 'event': 'ACCEPTANCE_RESULT'}), flush=True)
            threading.Thread(target=_accept, daemon=True, name='acceptance').start()
    yield
    if PILOT:
        PILOT.stop()

app = FastAPI(title='Sophia Cloud Journal API', version='0.6.0', lifespan=lifespan,
              docs_url=None, redoc_url=None, openapi_url=None)

from .dashboard import dashboard_router
app.include_router(dashboard_router(lambda: PILOT))

def connect():
    import psycopg
    dsn = os.getenv('SOPHIA_DATABASE_URL', '').strip()
    if not dsn:
        raise ValueError('MISSING_DSN')
    p = urlsplit(dsn)
    if p.scheme not in ('postgresql', 'postgres') or not p.hostname:
        raise ValueError('INVALID_DSN_FORMAT')
    return psycopg.connect(dsn, connect_timeout=7,
                           options='-c default_transaction_read_only=on')

def db_check():
    try:
        with connect() as conn, conn.cursor() as cur:
            cur.execute('select count(*) from sophia.orders')
            n = cur.fetchone()[0]
        return {'connected': True, 'state': 'CONNECTED_READ_ONLY', 'historical_orders': n}
    except Exception as exc:
        sqlstate = getattr(exc, 'sqlstate', None)
        if isinstance(exc, ValueError):
            category = str(exc) if str(exc) in ('MISSING_DSN', 'INVALID_DSN_FORMAT') else 'INVALID_DSN_FORMAT'
        elif sqlstate == '28P01':
            category = 'INVALID_PASSWORD'
        elif sqlstate == '42501':
            category = 'PERMISSION_DENIED'
        elif sqlstate == '42P01':
            category = 'TABLE_NOT_FOUND'
        elif isinstance(exc, (TimeoutError, socket.timeout)):
            category = 'TIMEOUT'
        elif isinstance(exc, ssl.SSLError):
            category = 'SSL_ERROR'
        else:
            category = 'DATABASE_ERROR'
        return {'connected': False, 'state': 'CONNECTION_FAILED', 'error_category': category}

def private_access(authorization: str | None):
    token = os.getenv('SOPHIA_JOURNAL_API_TOKEN', '')
    if not token or len(token) < 32:
        raise HTTPException(status_code=503, detail='Private API not configured')
    provided = authorization[7:] if authorization and authorization.startswith('Bearer ') else ''
    if not hmac.compare_digest(provided.encode(), token.encode()):
        raise HTTPException(status_code=401, detail='Unauthorized')

def as_number(x):
    if x is None:
        return None
    try:
        return float(Decimal(str(x)))
    except Exception:
        return None

@app.get('/health')
def health():
    ps = PILOT.state if PILOT else None
    return {'status': 'ok', 'engine_mode': MODE, 'paper_orders_enabled': PILOT is not None,
            'real_orders_enabled': False, 'stop_manager_enabled': PILOT is not None,
            'acceptance': ({k: (v if not isinstance(v, dict) else {a: b for a, b in v.items() if a in ('passed', 'total', 'schema')}) for k, v in ACCEPTANCE.items()} if ACCEPTANCE else None),
            'pilot': ({k: ps.get(k) for k in ('state', 'last_tick_at', 'last_price', 'ticks', 'recovered', 'feed_mode', 'feed')} if ps else None),
            'utc': datetime.now(timezone.utc).isoformat()}

@app.get('/api/diagnostics/usdm')
def um_diagnostic(authorization: str | None = Header(default=None)):
    private_access(authorization)
    if PILOT is None:
        raise HTTPException(404)
    from fastapi.responses import JSONResponse
    from .um_diagnostic import RESULT
    return JSONResponse(RESULT, headers={'Cache-Control':'no-store'})

@app.get('/api/engine/status')
def status():
    return {'name': 'Sophia Trading Engine', 'version': '0.6.0', 'state': MODE,
            'paper_orders_enabled': PILOT is not None, 'real_orders_enabled': False,
            'database': db_check(),
            'journal_api': 'AUTH_REQUIRED',
            'safety_gates': {**{k: 'PAPER_PILOT' if PILOT else 'NOT_ENABLED' for k in
                                 ('four_percent_equity_risk', 'seven_gateways', 'cooldown', 'durable_stops')},
                             'reconciliation': 'NOT_ENABLED'}}

@app.get('/api/journal')
def journal(authorization: str | None = Header(default=None)):
    private_access(authorization)
    with connect() as conn, conn.cursor() as cur:
        cur.execute('SELECT id,payload FROM sophia.orders ORDER BY id DESC LIMIT 500')
        records = cur.fetchall()
        cur.execute('SELECT count(*) FROM sophia.rejected_attempts')
        rejected = cur.fetchone()[0]
    fields = ('id','side','status','created_at','filled_at','closed_at','fill_price',
              'close_price','limit_price','quantity','pnl','exit_reason','research_tag')
    trades = [{k: p.get(k) for k in fields} | {'id': row_id} for row_id,p in records]
    return {'source': 'supabase_live_read_only', 'as_of': datetime.now(timezone.utc).isoformat(),
            'count': len(trades), 'rejected_attempts': rejected, 'trades': trades,
            'audit_note': 'Trade #17 invalid simulated fill remains in original P&L'}

@app.get('/api/account/overview')
def overview(authorization: str | None = Header(default=None)):
    private_access(authorization)
    with connect() as conn, conn.cursor() as cur:
        cur.execute('SELECT payload FROM sophia.orders ORDER BY id')
        orders = [r[0] for r in cur.fetchall()]
    closed = [x for x in orders if x.get('status') == 'CLOSED']
    pnl = [as_number(x.get('pnl')) for x in closed]
    pnl = [x for x in pnl if x is not None]
    return {'source': 'historical_gross_unadjusted', 'orders': len(orders),
            'closed_trades': len(closed), 'wins': sum(x > 0 for x in pnl),
            'gross_pnl_usd': round(sum(pnl), 2),
            'win_rate_pct': round(100 * sum(x > 0 for x in pnl)/len(closed), 2) if closed else None,
            'trade_17_invalid_fill_not_reconciled': True,
            'equity': None, 'net_pnl': None}

@app.get('/api/pilot')
def pilot_status(authorization: str | None = Header(default=None)):
    private_access(authorization)
    if not PILOT:
        raise HTTPException(status_code=404, detail='Pilot not running')
    return PILOT.snapshot()

@app.post('/api/orders')
def orders(authorization: str | None = Header(default=None)):
    private_access(authorization)
    raise HTTPException(status_code=503, detail='Paper orders disabled')

@app.post('/api/positions/{position_id}/stop')
def stops(position_id: str, authorization: str | None = Header(default=None)):
    private_access(authorization)
    raise HTTPException(status_code=503, detail='Stop management disabled')

@app.get('/')
def root():
    if MODE == 'PAPER_PILOT':
        from fastapi.responses import RedirectResponse
        return RedirectResponse('/dashboard')
    return {'service': 'Sophia Trading Engine', 'mode': MODE, 'health': '/health'}
