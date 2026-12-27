import os
import time
from datetime import datetime
from flask import Flask, request, jsonify
from flask_cors import CORS
from kiteconnect import KiteConnect

app = Flask(__name__)
CORS(app)

KITE_API_KEY = os.environ.get("KITE_API_KEY", "").strip()
KITE_API_SECRET = os.environ.get("KITE_API_SECRET", "").strip()

# In-memory caches
INSTRUMENT_CACHE = {
    "date": None,          # YYYY-MM-DD of last fetch
    "token_map": {},       # tradingsymbol -> instrument_token
    "tick_map": {},        # tradingsymbol -> tick_size
    "eq_symbols": [],      # list of "NSE:SYMBOL" for EQ stocks
}

TOP_VOLUME_CACHE = {
    "timestamp": 0,        # epoch seconds
    "data": [],            # top 50 list
}

TOP_VOLUME_TTL_SECONDS = 60  # cache scroller results for 60s


def get_kite_client(api_key=None, access_token=None):
    key = (api_key or KITE_API_KEY).strip()
    kite = KiteConnect(api_key=key)
    if access_token:
        kite.set_access_token(access_token.strip())
    return kite


def ensure_instruments_loaded(kite):
    """Loads NSE instruments once per day into memory (like kit_kat_model.py)."""
    today = datetime.now().strftime("%Y-%m-%d")
    if INSTRUMENT_CACHE["date"] == today and INSTRUMENT_CACHE["token_map"]:
        return

    instruments = kite.instruments("NSE")
    token_map = {}
    tick_map = {}
    eq_symbols = []

    for inst in instruments:
        sym = inst.get("tradingsymbol", "")
        token = inst.get("instrument_token")
        if not sym or token is None:
            continue

        token_map[sym.upper()] = int(token)
        tick_map[sym.upper()] = inst.get("tick_size", 0.05)

        # Keep standard equity stocks for the top-volume scroller
        if inst.get("instrument_type") == "EQ" and inst.get("segment") == "NSE":
            eq_symbols.append(f"NSE:{sym}")

    INSTRUMENT_CACHE["date"] = today
    INSTRUMENT_CACHE["token_map"] = token_map
    INSTRUMENT_CACHE["tick_map"] = tick_map
    INSTRUMENT_CACHE["eq_symbols"] = eq_symbols


@app.route("/", methods=["GET"])
def health():
    return jsonify({
        "status": "ok",
        "service": "Algo Research Kite Proxy",
        "instruments_cached": len(INSTRUMENT_CACHE["token_map"]),
        "cache_date": INSTRUMENT_CACHE["date"],
    })


@app.route("/auth", methods=["POST"])
def auth():
    """Exchanges a one-time request_token for a daily access_token."""
    data = request.get_json(silent=True) or {}
    api_key = (data.get("api_key") or KITE_API_KEY).strip()
    api_secret = (data.get("api_secret") or KITE_API_SECRET).strip()
    request_token = (data.get("request_token") or "").strip()

    if not api_key or not api_secret or not request_token:
        return jsonify({"error": "Missing api_key, api_secret, or request_token"}), 400

    try:
        kite = get_kite_client(api_key)
        session = kite.generate_session(request_token, api_secret=api_secret)
        return jsonify({
            "access_token": session["access_token"],
            "user_id": session.get("user_id"),
            "user_name": session.get("user_name"),
        })
    except Exception as e:
        return jsonify({"error": str(e)}), 401


@app.route("/callback", methods=["GET"])
def callback():
    req_token = request.args.get("request_token", "").strip()
    if not req_token:
        return "Missing request_token in callback URL.", 400

    try:
        kite = get_kite_client(KITE_API_KEY)
        session = kite.generate_session(req_token, api_secret=KITE_API_SECRET)
        access_token = session["access_token"]
        return (
            f"<h3>Login Successful</h3>"
            f"<p><b>Access Token:</b> <b style='font-size:16px'>{access_token}</b></p>"
            f"<p>Copy this into your portal's Access Token box (valid until 6:00 AM IST).</p>"
        )
    except Exception as e:
        return (
            f"<h3>Token Exchange Failed</h3>"
            f"<p><b>Error:</b> {str(e)}</p>"
            f"<p><b>Key used (first 4 chars):</b> {KITE_API_KEY[:4]}... (length {len(KITE_API_KEY)})</p>"
        ), 400


@app.route("/instruments", methods=["POST"])
def instruments():
    """Returns the cached NSE tradingsymbol -> instrument_token list (optional search)."""
    data = request.get_json(silent=True) or {}
    api_key = data.get("api_key") or KITE_API_KEY
    access_token = data.get("access_token")
    query = (data.get("query") or "").strip().upper()

    if not api_key or not access_token:
        return jsonify({"error": "Missing api_key or access_token"}), 400

    try:
        kite = get_kite_client(api_key, access_token)
        ensure_instruments_loaded(kite)
        token_map = INSTRUMENT_CACHE["token_map"]

        if query:
            filtered = {k: v for k, v in token_map.items() if query in k}
            return jsonify({"count": len(filtered), "instruments": filtered})

        return jsonify({
            "count": len(token_map),
            "cache_date": INSTRUMENT_CACHE["date"],
            "instruments": token_map,
        })
    except Exception as e:
        return jsonify({"error": str(e)}), 500


@app.route("/top-volume", methods=["POST"])
def top_volume():
    """Fetches NSE market quotes in batches and returns the top 50 stocks by volume."""
    data = request.get_json(silent=True) or {}
    api_key = data.get("api_key") or KITE_API_KEY
    access_token = data.get("access_token")
    limit = int(data.get("limit", 50))
    force_refresh = bool(data.get("force_refresh", False))

    if not api_key or not access_token:
        return jsonify({"error": "Missing api_key or access_token"}), 400

    now = time.time()
    if (
        not force_refresh
        and TOP_VOLUME_CACHE["data"]
        and (now - TOP_VOLUME_CACHE["timestamp"] < TOP_VOLUME_TTL_SECONDS)
    ):
        return jsonify({
            "cached": True,
            "count": min(limit, len(TOP_VOLUME_CACHE["data"])),
            "tickers": TOP_VOLUME_CACHE["data"][:limit],
        })

    try:
        kite = get_kite_client(api_key, access_token)
        ensure_instruments_loaded(kite)

        eq_symbols = INSTRUMENT_CACHE["eq_symbols"]
        quotes_collected = []

        # Kite quote() supports up to 500 instruments per call
        batch_size = 500
        for i in range(0, len(eq_symbols), batch_size):
            batch = eq_symbols[i : i + batch_size]
            try:
                batch_quotes = kite.quote(batch)
                for key, q in batch_quotes.items():
                    sym = key.replace("NSE:", "")
                    ohlc = q.get("ohlc") or {}
                    last_price = q.get("last_price", 0)
                    prev_close = ohlc.get("close", 0) or last_price
                    pct_change = (
                        ((last_price - prev_close) / prev_close) * 100
                        if prev_close
                        else 0.0
                    )
                    quotes_collected.append({
                        "symbol": sym,
                        "instrument_token": q.get("instrument_token"),
                        "last_price": last_price,
                        "volume": q.get("volume", 0) or 0,
                        "change_pct": round(pct_change, 2),
                        "high": ohlc.get("high"),
                        "low": ohlc.get("low"),
                    })
            except Exception:
                # Skip a failing batch rather than aborting the whole scroller
                continue

            # Gentle pacing for Kite's quote rate limit
            if i + batch_size < len(eq_symbols):
                time.sleep(0.35)

        # Sort descending by volume
        quotes_collected.sort(key=lambda x: x["volume"], reverse=True)
        top_list = quotes_collected[:100]  # store top 100 so limit<=100 is instant

        TOP_VOLUME_CACHE["timestamp"] = now
        TOP_VOLUME_CACHE["data"] = top_list

        return jsonify({
            "cached": False,
            "count": min(limit, len(top_list)),
            "tickers": top_list[:limit],
        })
    except Exception as e:
        return jsonify({"error": str(e)}), 500


@app.route("/historical", methods=["GET", "POST", "OPTIONS"])
@app.route("/api/historical", methods=["GET", "POST", "OPTIONS"])
def historical():
    """Fetches real OHLC (+ optional OI) candles via GET query params or POST JSON."""
    if request.method == "OPTIONS":
        return ("", 204)

    data = request.get_json(silent=True) or {}

    api_key = (
        data.get("api_key")
        or request.args.get("api_key")
        or request.headers.get("X-Kite-Api-Key")
        or KITE_API_KEY
    ).strip()

    access_token = (
        data.get("access_token")
        or request.args.get("access_token")
        or request.headers.get("X-Kite-Access-Token")
        or ""
    ).strip()

    symbol = (data.get("symbol") or request.args.get("symbol") or "").strip().upper()
    interval = (data.get("interval") or request.args.get("interval") or "day").strip()
    from_date = data.get("from_date") or request.args.get("from_date") or request.args.get("from")
    to_date = data.get("to_date") or request.args.get("to_date") or request.args.get("to")
    oi_flag = data.get("oi") if "oi" in data else request.args.get("oi", "false")
    oi = str(oi_flag).lower() in ("true", "1", "yes")

    if not api_key or not access_token:
        return jsonify({"error": "Missing api_key or access_token"}), 400
    if not from_date or not to_date:
        return jsonify({"error": "Missing from/from_date or to/to_date (YYYY-MM-DD)"}), 400

    try:
        kite = get_kite_client(api_key, access_token)
        ensure_instruments_loaded(kite)

        token = (
            INSTRUMENT_CACHE["token_map"].get(symbol)
            or data.get("instrument_token")
            or request.args.get("instrument_token")
        )
        if not token:
            return jsonify({"error": f"Instrument token not found for '{symbol}'."}), 404

        candles = kite.historical_data(
            instrument_token=int(token),
            from_date=from_date,
            to_date=to_date,
            interval=interval,
            oi=oi,
        )
        formatted = []
        for c in candles:
            dt = c["date"].isoformat() if isinstance(c["date"], datetime) else str(c["date"])
            formatted.append({
                "date": dt,
                "open": c["open"],
                "high": c["high"],
                "low": c["low"],
                "close": c["close"],
                "volume": c["volume"],
                "oi": c.get("oi"),
            })
        return jsonify({
            "symbol": symbol,
            "instrument_token": int(token),
            "tick_size": INSTRUMENT_CACHE["tick_map"].get(symbol, 0.05),
            "interval": interval,
            "candles": formatted,
        })
    except Exception as e:
        return jsonify({"error": str(e)}), 500

# Independent options OI / PCR route and cache
from zoneinfo import ZoneInfo

OPTIONS_OI_CACHE = {"date": None, "rows": []}


@app.route("/api/options-oi", methods=["POST"])
def options_oi_snapshot():
    data = request.get_json(silent=True) or {}
    symbol = str(data.get("symbol") or "").strip().upper()
    api_key = (data.get("api_key") or KITE_API_KEY).strip()
    access_token = str(data.get("access_token") or "").strip()
    if not symbol or not api_key or not access_token:
        return jsonify(error="Symbol, API key and access token are required."), 400

    underlying = {"NIFTY 50": "NIFTY", "BANK NIFTY": "BANKNIFTY"}.get(symbol, symbol)
    now = datetime.now(ZoneInfo("Asia/Kolkata"))
    try:
        kite = get_kite_client(api_key, access_token)
        if OPTIONS_OI_CACHE["date"] != now.date():
            rows = kite.instruments("NFO")
            OPTIONS_OI_CACHE.update(date=now.date(), rows=rows)

        contracts = [
            r for r in OPTIONS_OI_CACHE["rows"]
            if (r.get("name") or "").upper() == underlying
            and r.get("instrument_type") in ("CE", "PE")
            and r.get("expiry") and r["expiry"] >= now.date()
        ]
        if not contracts:
            return jsonify(error="No current NSE options for this symbol."), 404
        expiry = min(r["expiry"] for r in contracts)
        contracts = [r for r in contracts if r["expiry"] == expiry]
        quotes = {}
        for i in range(0, len(contracts), 500):
            if i:
                time.sleep(1)
            keys = ["NFO:" + r["tradingsymbol"] for r in contracts[i:i+500]]
            quotes.update(kite.quote(keys))

        calls, puts, chain = [], [], []
        for contract in contracts:
            quote = quotes.get("NFO:" + contract["tradingsymbol"], {})
            if quote.get("oi") is None:
                return jsonify(error="Incomplete options quotes; PCR unavailable."), 502
            item = {"strike": float(contract["strike"]), "oi": float(quote["oi"])}
            (calls if contract["instrument_type"] == "CE" else puts).append(item)
            previous = (quote.get("ohlc") or {}).get("close")
            last = quote.get("last_price")
            change_pct = ((last - previous) / previous * 100
                          if last is not None and previous else None)
            chain.append({
                "symbol": contract["tradingsymbol"],
                "strike": item["strike"], "type": contract["instrument_type"],
                "oi": item["oi"], "last_price": last, "previous_close": previous,
                "change_pct": round(change_pct, 2) if change_pct is not None else None,
                "volume": quote.get("volume"),
            })
        call_oi = sum(r["oi"] for r in calls)
        put_oi = sum(r["oi"] for r in puts)
        if not calls or not puts or call_oi <= 0:
            return jsonify(error="Insufficient OI to calculate PCR."), 502
        return jsonify(
            symbol=symbol, expiry=expiry.isoformat(),
            as_of=datetime.now(ZoneInfo("Asia/Kolkata")).isoformat(),
            call_oi=call_oi, put_oi=put_oi, pcr=round(put_oi/call_oi, 3),
            max_call_strike=max(calls, key=lambda r: r["oi"])["strike"],
            max_put_strike=max(puts, key=lambda r: r["oi"])["strike"],
            quoted_contracts=len(calls)+len(puts), total_contracts=len(contracts),
            chain=chain,
        )
    except Exception:
        return jsonify(error="Kite options request failed. Check the session and retry."), 502


# Trade journal persistence. Existing Kite routes are independent of this section.
# PostgreSQL-backed trade journal.
from datetime import timezone
from math import isfinite
from uuid import uuid4


def journal_db():
    import psycopg
    return psycopg.connect(os.environ['DATABASE_URL'])


def journal_schema(db):
    db.execute('''CREATE TABLE IF NOT EXISTS journal_trades (
        id TEXT PRIMARY KEY,
        created_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,
        payload JSONB NOT NULL
    )''')


def journal_price(value, label):
    try:
        number = float(value)
    except (TypeError, ValueError):
        raise ValueError(f'{label} must be a positive number.') from None
    if not isfinite(number) or number <= 0:
        raise ValueError(f'{label} must be a positive number.')
    return number


def journal_save_trade(data):
    from psycopg.types.json import Jsonb
    symbol = str(data.get('symbol') or '').strip().upper()
    side = str(data.get('side') or '').strip().lower()
    if not symbol or side not in ('buy', 'sell'):
        raise ValueError('A symbol and buy/sell side are required.')
    entry = journal_price(data.get('entry'), 'Entry')
    stop = journal_price(data.get('stop'), 'Stop')
    targets = [journal_price(v, 'Target') for v in data.get('targets', [])]
    if not targets:
        raise ValueError('At least one target is required.')
    if side == 'buy' and (stop >= entry or any(t <= entry for t in targets)):
        raise ValueError('Buy targets must be above entry and stop below entry.')
    if side == 'sell' and (stop <= entry or any(t >= entry for t in targets)):
        raise ValueError('Sell targets must be below entry and stop above entry.')
    now = datetime.now(timezone.utc).isoformat()
    trade = dict(symbol=symbol, side=side, entry=entry, stop=stop, targets=targets,
                 horizon=str(data.get('horizon') or 'Swing'), interval=str(data.get('interval') or ''),
                 status='open', created_at=now, updated_at=now,
                 commentary=str(data.get('commentary') or ''), exits=[],
                 marks=[dict(price=entry, at=now)])
    trade_id = str(uuid4())
    with journal_db() as db:
        journal_schema(db)
        db.execute('INSERT INTO journal_trades (id, payload) VALUES (%s, %s)', (trade_id, Jsonb(trade)))
    return trade_id


def journal_get_trade(trade_id):
    with journal_db() as db:
        journal_schema(db)
        row = db.execute('SELECT payload FROM journal_trades WHERE id = %s', (trade_id,)).fetchone()
    return {**row[0], 'id': trade_id} if row else None


def journal_list_trades(limit=50, offset=0):
    limit = max(1, min(int(limit), 500))
    offset = max(0, int(offset))
    with journal_db() as db:
        journal_schema(db)
        rows = db.execute("""SELECT id, payload FROM journal_trades
            WHERE payload->>'deleted_at' IS NULL
            ORDER BY created_at DESC, id DESC LIMIT %s OFFSET %s""", (limit, offset)).fetchall()
    return [{**payload, 'id': trade_id} for trade_id, payload in rows]


def journal_pnl(trade, price):
    price = journal_price(price, 'Price')
    entry = journal_price(trade.get('entry'), 'Entry')
    return round((1 if trade.get('side') == 'buy' else -1) * (price - entry) / entry * 100, 2)


def journal_close_trade(trade_id, exit_price, reason='Full exit'):
    from psycopg.types.json import Jsonb
    price = journal_price(exit_price, 'Exit price')
    with journal_db() as db:
        journal_schema(db)
        row = db.execute('SELECT payload FROM journal_trades WHERE id = %s FOR UPDATE', (trade_id,)).fetchone()
        if not row or row[0].get('status') != 'open':
            raise ValueError('Trade not found or already closed.')
        trade = row[0]
        if trade.get('deleted_at'):
            raise ValueError('Trade was removed.')
        now = datetime.now(timezone.utc).isoformat()
        trade.setdefault('marks', [dict(price=trade['entry'], at=trade.get('created_at') or now)]).append(dict(price=price, at=now))
        trade.update(status='closed', exit_price=price, exit_reason=str(reason),
                     realized_pnl_pct=journal_pnl(trade, price), updated_at=now)
        db.execute('UPDATE journal_trades SET payload = %s WHERE id = %s', (Jsonb(trade), trade_id))


from flask import Blueprint

journal_api = Blueprint('journal_api', __name__, url_prefix='/api/journal')


@journal_api.route('/refresh-prices', methods=['POST'])
def journal_refresh_prices_api():
    from psycopg.types.json import Jsonb
    data = request.get_json(silent=True) or {}
    access_token = str(data.get('access_token') or '').strip()
    if not access_token:
        return jsonify(error='A current Kite session is required to refresh prices.'), 400
    try:
        with journal_db() as db:
            journal_schema(db)
            rows = db.execute("""SELECT id, payload FROM journal_trades
                WHERE payload->>'status' = 'open' AND payload->>'deleted_at' IS NULL""").fetchall()
        symbols = sorted({str(payload.get('symbol') or '').strip().upper()
                          for _, payload in rows if str(payload.get('symbol') or '').strip()})
        if not symbols:
            return jsonify(updated=0, skipped=0, prices={})
        kite = get_kite_client(access_token=access_token)
        keys = ['NSE:' + symbol for symbol in symbols]
        quotes = kite.ltp(keys)
        as_of = datetime.now(timezone.utc).isoformat()
        prices = {}
        for symbol in symbols:
            quote = quotes.get('NSE:' + symbol) or {}
            try:
                price = journal_price(quote.get('last_price'), 'Market price')
            except ValueError:
                continue
            prices[symbol] = price
        updated = 0
        with journal_db() as db:
            journal_schema(db)
            for trade_id, payload in rows:
                symbol = str(payload.get('symbol') or '').strip().upper()
                price = prices.get(symbol)
                if price is None:
                    continue
                payload.setdefault('marks', []).append(dict(price=price, at=as_of, source='kite_quote'))
                payload.update(last_price=price, price_as_of=as_of, updated_at=as_of)
                db.execute('UPDATE journal_trades SET payload = %s WHERE id = %s',
                           (Jsonb(payload), trade_id))
                updated += 1
        return jsonify(updated=updated, skipped=len(rows)-updated, prices=prices, as_of=as_of)
    except Exception as exc:
        app.logger.error('Journal quote refresh failed: %s', type(exc).__name__)
        return jsonify(error='Could not refresh open trade prices from Kite.'), 502


def journal_update_record(trade_id, action, price=None):
    from psycopg.types.json import Jsonb
    with journal_db() as db:
        journal_schema(db)
        row = db.execute('SELECT payload FROM journal_trades WHERE id = %s FOR UPDATE', (trade_id,)).fetchone()
        if not row:
            return False
        trade = row[0]
        now = datetime.now(timezone.utc).isoformat()
        if action == 'remove':
            trade['deleted_at'] = now
        elif action == 'restore':
            trade.pop('deleted_at', None)
        elif action == 'mark':
            if trade.get('status') != 'open' or trade.get('deleted_at'):
                raise ValueError('Only open trades can be updated.')
            price = journal_price(price, 'Mark price')
            trade.setdefault('marks', [dict(price=trade['entry'], at=trade.get('created_at') or now)]).append(dict(price=price, at=now))
        trade['updated_at'] = now
        db.execute('UPDATE journal_trades SET payload = %s WHERE id = %s', (Jsonb(trade), trade_id))
    return True


@journal_api.route('/trades/<trade_id>', methods=['DELETE'])
def journal_remove_api(trade_id):
    try:
        if not journal_update_record(trade_id, 'remove'):
            return jsonify(error='Trade not found.'), 404
        return jsonify(status='removed')
    except Exception as exc:
        app.logger.error('Journal removal failed: %s', type(exc).__name__)
        return jsonify(error='Journal storage is unavailable.'), 503


@journal_api.route('/trades/<trade_id>/<action>', methods=['POST'])
def journal_update_api(trade_id, action):
    if action not in ('mark', 'restore'):
        return jsonify(error='Unknown action.'), 404
    data = request.get_json(silent=True) or {}
    if not isinstance(data, dict):
        return jsonify(error='Invalid details.'), 400
    try:
        if not journal_update_record(trade_id, action, data.get('price')):
            return jsonify(error='Trade not found.'), 404
        return jsonify(status='updated')
    except (ValueError, TypeError):
        return jsonify(error='Invalid trade update.'), 400
    except Exception as exc:
        app.logger.error('Journal update failed: %s', type(exc).__name__)
        return jsonify(error='Journal storage is unavailable.'), 503


@journal_api.route('/trades', methods=['GET', 'POST'])
def journal_trades_api():
    try:
        if request.method == 'GET':
            limit = request.args.get('limit', 50, type=int)
            offset = request.args.get('offset', 0, type=int)
            return jsonify(trades=journal_list_trades(limit, offset))
        data = request.get_json(silent=True)
        if not isinstance(data, dict):
            return jsonify(error='A trade object is required.'), 400
        return jsonify(id=journal_save_trade(data)), 201
    except (ValueError, TypeError):
        return jsonify(error='Invalid trade details.'), 400
    except Exception as exc:
        app.logger.error('Journal trades request failed: %s', type(exc).__name__)
        return jsonify(error='Journal storage is unavailable.'), 503


@journal_api.route('/trades/<trade_id>/close', methods=['POST'])
def journal_close_api(trade_id):
    data = request.get_json(silent=True) or {}
    if not isinstance(data, dict):
        return jsonify(error='Invalid exit details.'), 400
    try:
        journal_close_trade(trade_id, data.get('exit_price'), data.get('reason') or 'Full exit')
        return jsonify(status='closed')
    except (ValueError, TypeError):
        return jsonify(error='Invalid exit or trade already closed.'), 400
    except Exception as exc:
        app.logger.error('Journal close request failed: %s', type(exc).__name__)
        return jsonify(error='Journal storage is unavailable.'), 503


app.register_blueprint(journal_api)


# Saved Kite access token (PostgreSQL-backed)
def session_schema(db):
    db.execute('''CREATE TABLE IF NOT EXISTS kite_saved_session (
        id INTEGER PRIMARY KEY CHECK (id = 1),
        access_token TEXT NOT NULL,
        saved_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP
    )''')


@app.route("/api/session", methods=["GET", "POST", "DELETE", "OPTIONS"])
def saved_session_api():
    if request.method == "OPTIONS":
        return ("", 204)
    try:
        with journal_db() as db:
            session_schema(db)
            if request.method == "GET":
                row = db.execute(
                    "SELECT access_token, saved_at FROM kite_saved_session WHERE id = 1"
                ).fetchone()
                if not row:
                    return jsonify(access_token="", saved_at=None)
                return jsonify(
                    access_token=row[0],
                    saved_at=row[1].isoformat() if row[1] else None,
                )
            if request.method == "POST":
                data = request.get_json(silent=True) or {}
                access_token = str(data.get("access_token") or "").strip()
                if not access_token:
                    return jsonify(error="Access token is required."), 400
                now = datetime.now(timezone.utc)
                db.execute(
                    """INSERT INTO kite_saved_session (id, access_token, saved_at)
                       VALUES (1, %s, %s)
                       ON CONFLICT (id) DO UPDATE
                       SET access_token = EXCLUDED.access_token,
                           saved_at = EXCLUDED.saved_at""",
                    (access_token, now),
                )
                return jsonify(status="saved", saved_at=now.isoformat())
            db.execute("DELETE FROM kite_saved_session WHERE id = 1")
            return jsonify(status="cleared")
    except Exception as exc:
        app.logger.error("Session storage failed: %s", type(exc).__name__)
        return jsonify(error="Session storage is unavailable."), 503


if __name__ == "__main__":
    port = int(os.environ.get("PORT", 5000))
    app.run(host="0.0.0.0", port=port)
