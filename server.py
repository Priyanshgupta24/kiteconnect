import os
from datetime import datetime
from flask import Flask, request, jsonify, redirect
from flask_cors import CORS
from kiteconnect import KiteConnect

app = Flask(__name__)
# Restrict origins to your private frontend URL later if desired
CORS(app)

KITE_API_KEY = os.environ.get("KITE_API_KEY", "")
KITE_API_SECRET = os.environ.get("KITE_API_SECRET", "")
FRONTEND_URL = os.environ.get("FRONTEND_URL", "")

# Add more NSE instrument tokens as needed from https://api.kite.trade/instruments/NSE
INSTRUMENT_TOKENS = {
    "RELIANCE": 738561,
    "TCS": 2953217,
    "HDFCBANK": 341249,
    "INFY": 408065,
    "ICICIBANK": 1270529,
    "SBIN": 779521,
    "LT": 2939649,
    "INDIGO": 2865921,
    "TATAMOTORS": 884737,
    "ITC": 424961,
    "BHARTIARTL": 2714625,
    "KOTAKBANK": 492033,
    "AXISBANK": 1510401,
    "ASIANPAINT": 60417,
    "NIFTY 50": 256265,
    "NIFTY BANK": 260105,
}


@app.route("/", methods=["GET"])
def health():
    return jsonify({"status": "ok", "service": "Algo Research Kite Proxy"})


@app.route("/auth", methods=["POST"])
def auth():
    """Exchanges a one-time request_token for a daily access_token."""
    data = request.get_json(silent=True) or {}
    api_key = data.get("api_key") or KITE_API_KEY
    api_secret = data.get("api_secret") or KITE_API_SECRET
    request_token = data.get("request_token")

    if not api_key or not api_secret or not request_token:
        return jsonify({"error": "Missing api_key, api_secret, or request_token"}), 400

    try:
        kite = KiteConnect(api_key=api_key)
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
    """Exchanges request_token immediately and prints the daily access_token on screen."""
    req_token = request.args.get("request_token")
    if not req_token:
        return "Missing request_token in callback URL.", 400

    # If FRONTEND_URL is set, keep redirecting to it
    if FRONTEND_URL:
        return redirect(f"{FRONTEND_URL}?request_token={req_token}")

    try:
        kite = KiteConnect(api_key=KITE_API_KEY)
        session = kite.generate_session(req_token, api_secret=KITE_API_SECRET)
        access_token = session["access_token"]
        return (
            f"<h3>Login Successful</h3>"
            f"<p><b>Request Token:</b> {req_token}</p>"
            f"<p><b>Access Token:</b> <b style='font-size:16px'>{access_token}</b></p>"
            f"<p>Copy and paste the Access Token into your portal (valid until 6:00 AM IST).</p>"
        )
    except Exception as e:
        return (
            f"<h3>Token Exchange Failed</h3>"
            f"<p><b>Request Token:</b> {req_token}</p>"
            f"<p><b>Error:</b> {str(e)}</p>"
            f"<p>Check that KITE_API_KEY and KITE_API_SECRET in Render Environment Variables match your active Kite app.</p>"
        ), 400

@app.route("/historical", methods=["POST"])
def historical():
    """Fetches real OHLC (+ optional OI) candles from Zerodha Kite Connect."""
    data = request.get_json(silent=True) or {}
    api_key = data.get("api_key") or KITE_API_KEY
    access_token = data.get("access_token")
    symbol = (data.get("symbol") or "").strip().upper()
    interval = (data.get("interval") or "day").strip()
    from_date = data.get("from_date")  # Format: YYYY-MM-DD
    to_date = data.get("to_date")      # Format: YYYY-MM-DD

    if not api_key or not access_token:
        return jsonify({"error": "Missing api_key or access_token"}), 400

    token = INSTRUMENT_TOKENS.get(symbol) or data.get("instrument_token")
    if not token:
        return jsonify({"error": f"Instrument token not found for '{symbol}'."}), 404

    try:
        kite = KiteConnect(api_key=api_key)
        kite.set_access_token(access_token)
        candles = kite.historical_data(
            instrument_token=int(token),
            from_date=from_date,
            to_date=to_date,
            interval=interval,
            oi=bool(data.get("oi", False)),
        )
        # Convert datetime objects to ISO strings for JSON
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
        return jsonify({"symbol": symbol, "interval": interval, "candles": formatted})
    except Exception as e:
        return jsonify({"error": str(e)}), 500


if __name__ == "__main__":
    port = int(os.environ.get("PORT", 5000))
    app.run(host="0.0.0.0", port=port)
