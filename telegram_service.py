"""
telegram_service.py — Telegram notification sender
"""

import logging
import requests

logger = logging.getLogger(__name__)

CONF_EMOJI = {"High": "🟢", "Medium": "🟡", "Low": "🔴"}
SURF_EMOJI = {"clay": "🟤", "grass": "🟢", "hard": "🔵", "indoor": "🏟️"}
TIER_LABEL = {
    "grand_slam": "Grand Slam", "atp1000": "Masters 1000",
    "atp500": "ATP/WTA 500", "atp250": "ATP/WTA 250"
}

class TelegramNotifier:
    BASE = "https://api.telegram.org/bot{token}/{method}"

    def __init__(self, token: str, chat_id: str):
        self.token = token
        self.chat_id = chat_id

    def _call(self, method: str, payload: dict) -> dict:
        url = self.BASE.format(token=self.token, method=method)
        try:
            r = requests.post(url, json=payload, timeout=10)
            return r.json()
        except Exception as e:
            return {"ok": False, "description": str(e)}

    def send(self, text: str) -> bool:
        result = self._call("sendMessage", {
            "chat_id": self.chat_id,
            "text": text,
            "parse_mode": "HTML",
            "disable_web_page_preview": True,
        })
        ok = result.get("ok", False)
        if not ok:
            logger.error(f"Telegram send failed: {result.get('description')}")
        return ok

    def test(self) -> tuple[bool, str]:
        r = self._call("getMe", {})
        if not r.get("ok"):
            return False, r.get("description", "getMe failed")
        ok = self.send("🎾 <b>Tennis Bot connected!</b>\nPredictions will appear here when you start the daily scan.")
        return ok, "Connected" if ok else "Send failed"

    # ── Message formatters ────────────────────────────────────────────────────

    def format_match_prediction(self, p: dict) -> str:
        conf = CONF_EMOJI.get(p["confidence_label"], "⚪")
        surf = SURF_EMOJI.get(p["surface"], "🎾")
        tier = TIER_LABEL.get(p["tier"], p["tier"])

        pick_odds = p["player1_odds"] if p["recommended_pick"] == p["player1_name"] else p["player2_odds"]
        odds_line = f"💴 Odds: <b>{pick_odds:.2f}</b>" if pick_odds else ""
        value_line = (
            f"✅ <b>VALUE BET</b> — model edge: <b>+{p['value_edge']:.1f}%</b>\n"
            f"💰 Kelly stake: <b>{p['kelly_stake_pct']:.1f}% of bankroll</b>"
            if p["is_value_bet"]
            else "ℹ️ No value edge vs bookmaker"
        )

        r1 = p.get("player1_ranking", "?")
        r2 = p.get("player2_ranking", "?")

        # Probability bar (20 chars)
        p1_filled = max(1, round(p["player1_probability"] / 5))
        bar = "█" * p1_filled + "░" * (20 - p1_filled)

        factors = "\n".join(f"  • {f}" for f in p["key_factors"][:3])

        return (
            f"🎾 <b>{p['tour']} — {p['tournament']}</b>\n"
            f"{surf} {p['surface'].title()} | {tier} | {p['round']}\n"
            f"{'─'*28}\n"
            f"⚔️  <b>{p['player1_name']}</b> (#{r1}) vs <b>{p['player2_name']}</b> (#{r2})\n\n"
            f"<code>{bar}</code>\n"
            f"<code>{p['player1_probability']:.0f}%{' '*14}{p['player2_probability']:.0f}%</code>\n\n"
            f"🏆 <b>Pick: {p['recommended_pick']}</b>\n"
            f"📊 Win probability: <b>{p['win_probability']:.1f}%</b>\n"
            f"{conf} Confidence: <b>{p['confidence_label']}</b> ({p['confidence_score']:.0f}/100)\n"
            f"📈 Score prediction: <b>{p['recommended_pick'].split()[0]} {p['predicted_sets']}</b>\n"
            f"{odds_line}\n"
            f"{'─'*28}\n"
            f"{value_line}\n"
            f"{'─'*28}\n"
            f"🔑 <b>Key factors:</b>\n{factors}\n\n"
            f"<i>🕐 {p['created_at']}</i>"
        )

    def format_scan_header(self, total: int, high: int, value: int, date_str: str) -> str:
        return (
            f"🎾 <b>TENNIS PREDICTIONS — {date_str}</b>\n"
            f"{'═'*28}\n"
            f"📋 Matches analysed: <b>{total}</b>\n"
            f"🟢 High confidence: <b>{high}</b>\n"
            f"✅ Value bets found: <b>{value}</b>\n"
            f"{'═'*28}\n\n"
            f"<i>Sending each prediction below...</i>"
        )

    def format_scan_footer(self, predictions: list) -> str:
        value_picks = [p for p in predictions if p["is_value_bet"]]
        high_conf = [p for p in predictions if p["confidence_label"] == "High"]

        lines = ["📌 <b>SUMMARY — TOP PICKS</b>", "─"*28]
        shown = sorted(
            [p for p in predictions if p["confidence_label"] in ("High", "Medium")],
            key=lambda x: (-x["confidence_score"], -x["win_probability"])
        )[:8]

        for p in shown:
            conf = CONF_EMOJI.get(p["confidence_label"], "⚪")
            vb = "✅" if p["is_value_bet"] else "  "
            lines.append(
                f"{conf}{vb} <b>{p['recommended_pick']}</b> {p['win_probability']:.0f}% "
                f"| {p['player1_name']} vs {p['player2_name']}"
            )

        lines.append("─"*28)
        lines.append(f"<i>⚠️ For analytical purposes only. Bet responsibly.</i>")
        return "\n".join(lines)

    # ── Public send methods ───────────────────────────────────────────────────

    def send_scan_results(
        self,
        predictions: list,
        min_confidence: str = "Medium",
        value_only: bool = False,
    ) -> int:
        """Send all predictions to Telegram. Returns count sent."""
        conf_order = {"High": 3, "Medium": 2, "Low": 1}
        min_level = conf_order.get(min_confidence, 2)

        filtered = [
            p for p in predictions
            if conf_order.get(p["confidence_label"], 0) >= min_level
            and (not value_only or p["is_value_bet"])
        ]

        total = len(predictions)
        high = sum(1 for p in predictions if p["confidence_label"] == "High")
        value = sum(1 for p in predictions if p["is_value_bet"])
        scan_date = predictions[0]["scan_date"] if predictions else "today"

        # Header
        self.send(self.format_scan_header(total, high, value, scan_date))

        import time
        sent = 0
        for p in sorted(filtered, key=lambda x: -x["confidence_score"]):
            msg = self.format_match_prediction(p)
            if self.send(msg):
                sent += 1
            time.sleep(0.4)  # avoid Telegram flood limits

        # Footer summary
        if predictions:
            self.send(self.format_scan_footer(predictions))

        return sent
