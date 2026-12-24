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


if __name__ == "__main__":
    port = int(os.environ.get("PORT", 5000))
    app.run(host="0.0.0.0", port=port)
