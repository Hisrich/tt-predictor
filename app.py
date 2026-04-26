"""
app.py — Tennis Prediction Bot (Auto-Scan Edition)
Run: python app.py
Then open: http://127.0.0.1:5000

On startup the bot automatically scans today's matches.
Dashboard refreshes are live via SSE.
"""

import os
import json
import logging
import threading
import time as time_module
from datetime import date
from flask import Flask, render_template, jsonify, Response, stream_with_context

import schedule

from dotenv import load_dotenv
load_dotenv()

from scanner import scan_today
from telegram_service import TelegramNotifier

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s  %(levelname)-8s  %(message)s",
    datefmt="%H:%M:%S",
)
logger = logging.getLogger(__name__)

app = Flask(__name__)

# ── Config from .env ──────────────────────────────────────────────────────────
RAPIDAPI_KEY      = os.getenv("RAPIDAPI_KEY", "")
TG_TOKEN          = os.getenv("TELEGRAM_BOT_TOKEN", "")
TG_CHAT_ID        = os.getenv("TELEGRAM_CHAT_ID", "")
TOURS             = [t.strip() for t in os.getenv("TOURS", "atp,wta").split(",")]
MIN_CONFIDENCE    = os.getenv("MIN_CONFIDENCE", "Medium")
VALUE_BETS_ONLY   = os.getenv("VALUE_BETS_ONLY", "false").lower() == "true"
USE_PRE_FILTER    = os.getenv("USE_PRE_FILTER", "true").lower() == "true"
TOP_N_MATCHES     = int(os.getenv("TOP_N_MATCHES", "4"))

# ── Shared state ──────────────────────────────────────────────────────────────
state = {
    "predictions":     [],
    "filter_scores":   [],       # pre-filter score breakdown for all fixtures
    "scan_date":       None,
    "status":          "idle",   # idle | scanning | done | error
    "progress_log":    [],
    "error":           None,
    "api_calls_saved": 0,
    "total_fixtures":  0,
    "enriched_count":  0,
}
_scan_lock = threading.Lock()

# SSE subscribers
_sse_listeners: list = []


def push_event(data: dict):
    """Push a server-sent event to all connected clients."""
    msg = f"data: {json.dumps(data)}\n\n"
    dead = []
    for q in _sse_listeners:
        try:
            q.put_nowait(msg)
        except Exception:
            dead.append(q)
    for q in dead:
        try:
            _sse_listeners.remove(q)
        except ValueError:
            pass


def run_scan():
    """Background thread: scan, predict, notify Telegram."""
    import queue

    with _scan_lock:
        if state["status"] == "scanning":
            logger.info("Scan already in progress — skipping")
            return

        state["status"] = "scanning"
        state["predictions"] = []
        state["scan_date"] = date.today().isoformat()
        state["progress_log"] = []
        state["error"] = None

    push_event({"type": "status", "status": "scanning", "date": state["scan_date"]})

    try:
        if not RAPIDAPI_KEY or RAPIDAPI_KEY == "your_rapidapi_key_here":
            raise ValueError(
                "RAPIDAPI_KEY not set. Add it to your .env file.\n"
                "Get a free key at: https://rapidapi.com/jjrm365-kIFr3Nx_odV/api/tennis-api-atp-wta-itf"
            )

        # Patch scanner to emit progress events
        import scanner as sc
        original_info = logger.info
        line_buffer = []

        def patched_log(msg, *a, **kw):
            original_info(msg, *a, **kw)
            line_buffer.append(str(msg))
            state["progress_log"].append(str(msg))
            push_event({"type": "log", "line": str(msg)})

        sc.logger.info = patched_log  # monkey-patch for live feed

        result = scan_today(
            RAPIDAPI_KEY, TOURS,
            use_pre_filter=USE_PRE_FILTER,
            top_n=TOP_N_MATCHES,
        )

        sc.logger.info = original_info  # restore

        state["predictions"]     = result["predictions"]
        state["filter_scores"]   = result["filter_scores"]
        state["api_calls_saved"] = result["api_calls_saved"]
        state["total_fixtures"]  = result["total_fixtures"]
        state["enriched_count"]  = result["enriched_count"]
        state["status"]          = "done"
        push_event({"type": "done", "count": len(result["predictions"])})

        # ── Send Telegram notifications ───────────────────────────────────────
        if TG_TOKEN and TG_CHAT_ID and TG_TOKEN != "your_telegram_bot_token_here":
            notifier = TelegramNotifier(TG_TOKEN, TG_CHAT_ID)
            sent = notifier.send_scan_results(
                result["predictions"],
                min_confidence=MIN_CONFIDENCE,
                value_only=VALUE_BETS_ONLY,
            )
            logger.info(f"Telegram: sent {sent} prediction(s)")
        else:
            logger.warning("Telegram not configured — skipping notifications")

    except Exception as e:
        state["status"] = "error"
        state["error"] = str(e)
        logger.exception(f"Scan failed: {e}")
        push_event({"type": "error", "message": str(e)})


# ── Routes ────────────────────────────────────────────────────────────────────

@app.route("/")
def dashboard():
    preds = state["predictions"]
    return render_template(
        "dashboard.html",
        predictions=preds,
        filter_scores=state["filter_scores"],
        status=state["status"],
        scan_date=state["scan_date"] or date.today().isoformat(),
        total=len(preds),
        total_fixtures=state["total_fixtures"],
        high_conf=sum(1 for p in preds if p["confidence_label"] == "High"),
        med_conf=sum(1 for p in preds if p["confidence_label"] == "Medium"),
        value_bets=sum(1 for p in preds if p["is_value_bet"]),
        api_calls_saved=state["api_calls_saved"],
        use_pre_filter=USE_PRE_FILTER,
        top_n=TOP_N_MATCHES,
        tg_configured=bool(TG_TOKEN and TG_CHAT_ID and TG_TOKEN != "your_telegram_bot_token_here"),
        error=state.get("error"),
        tours=TOURS,
    )


@app.route("/api/scan", methods=["POST"])
def trigger_scan():
    if state["status"] == "scanning":
        return jsonify({"ok": False, "message": "Scan already running"}), 409
    t = threading.Thread(target=run_scan, daemon=True)
    t.start()
    return jsonify({"ok": True, "message": "Scan started"})


@app.route("/api/predictions")
def get_predictions():
    return jsonify(state["predictions"])


@app.route("/api/status")
def get_status():
    return jsonify({
        "status": state["status"],
        "count": len(state["predictions"]),
        "scan_date": state["scan_date"],
        "error": state.get("error"),
    })


@app.route("/api/stream")
def sse_stream():
    """Server-Sent Events stream for live progress updates."""
    import queue
    q = queue.Queue(maxsize=50)
    _sse_listeners.append(q)

    def generate():
        try:
            while True:
                try:
                    msg = q.get(timeout=30)
                    yield msg
                except Exception:
                    yield "data: {\"type\":\"ping\"}\n\n"
        finally:
            try:
                _sse_listeners.remove(q)
            except ValueError:
                pass

    return Response(
        stream_with_context(generate()),
        content_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


@app.route("/api/telegram/test", methods=["POST"])
def test_telegram():
    if not TG_TOKEN or not TG_CHAT_ID:
        return jsonify({"ok": False, "message": "Telegram not configured in .env"})
    notifier = TelegramNotifier(TG_TOKEN, TG_CHAT_ID)
    ok, msg = notifier.test()
    return jsonify({"ok": ok, "message": msg})


@app.route("/api/telegram/send", methods=["POST"])
def send_to_telegram():
    if not state["predictions"]:
        return jsonify({"ok": False, "message": "No predictions to send yet"})
    if not TG_TOKEN or not TG_CHAT_ID:
        return jsonify({"ok": False, "message": "Telegram not configured in .env"})
    notifier = TelegramNotifier(TG_TOKEN, TG_CHAT_ID)
    sent = notifier.send_scan_results(
        state["predictions"],
        min_confidence=MIN_CONFIDENCE,
        value_only=VALUE_BETS_ONLY,
    )
    return jsonify({"ok": True, "message": f"Sent {sent} predictions to Telegram"})


# ── Daily scheduler ───────────────────────────────────────────────────────────

SCAN_TIME = os.getenv("DAILY_SCAN_TIME", "07:00")   # 24h format, server local time


def _scheduler_loop():
    """
    Runs forever in a background daemon thread.
    Fires run_scan() every day at SCAN_TIME.
    Also resets the state at midnight so stale predictions
    from the previous day don't linger on the dashboard.
    """
    def midnight_reset():
        logger.info("Midnight reset — clearing previous day's predictions")
        state["predictions"]     = []
        state["filter_scores"]   = []
        state["api_calls_saved"] = 0
        state["total_fixtures"]  = 0
        state["enriched_count"]  = 0
        state["status"]          = "idle"
        state["scan_date"]       = None
        push_event({"type": "reset"})

    schedule.every().day.at("00:01").do(midnight_reset)
    schedule.every().day.at(SCAN_TIME).do(
        lambda: threading.Thread(target=run_scan, daemon=True).start()
    )

    logger.info(f"Scheduler started — daily scan at {SCAN_TIME} server time")

    while True:
        schedule.run_pending()
        time_module.sleep(30)     # check every 30 seconds


# ── Startup ───────────────────────────────────────────────────────────────────

if __name__ == "__main__":
    print("\n" + "═"*55)
    print("  🎾  Tennis Prediction Bot — Auto-Scan Edition")
    print(f"  Tours:       {', '.join(TOURS)}")
    print(f"  Daily scan:  {SCAN_TIME} (server local time)")
    print(f"  Dashboard:   http://127.0.0.1:5000")
    print("═"*55 + "\n")

    # 1. Run today's scan immediately on startup
    t = threading.Thread(target=run_scan, daemon=True)
    t.start()

    # 2. Start the daily scheduler (fires every day at SCAN_TIME)
    s = threading.Thread(target=_scheduler_loop, daemon=True)
    s.start()

    port = int(os.getenv("PORT", 5000))
    app.run(debug=False, host="0.0.0.0", port=port, threaded=True)