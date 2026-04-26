# 🎾 Tennis Prediction Bot — Auto-Scan Edition

Every time you start this bot it automatically scans all of today's ATP and WTA
singles matches, fetches full player data for each one, runs the prediction
engine, displays results on a dashboard, and sends Telegram notifications.

---

## Quick Start

### 1. Install dependencies
```bash
pip install -r requirements.txt
```

### 2. Get your API keys

**RapidAPI (Tennis data) — required:**
1. Go to: https://rapidapi.com/jjrm365-kIFr3Nx_odV/api/tennis-api-atp-wta-itf
2. Sign up (free tier available) → subscribe → copy your `X-RapidAPI-Key`

**Telegram — optional but recommended:**
1. Open Telegram → search `@BotFather` → send `/newbot` → follow prompts → copy token
2. Send any message to your new bot
3. Visit: `https://api.telegram.org/bot{YOUR_TOKEN}/getUpdates`
4. Find `"chat": {"id": ...}` — that number is your Chat ID

### 3. Configure .env
```bash
cp .env.example .env
# Edit .env and fill in your keys
```

### 4. Run the bot
```bash
python app.py
```

Open http://127.0.0.1:5000 — predictions will appear automatically within 1–3 minutes.

---

## How It Works

```
python app.py
     │
     ├─ Flask starts (port 5000)
     │
     └─ Background thread starts automatically:
          │
          ├─ Fetch today's ATP fixtures  ─┐
          ├─ Fetch today's WTA fixtures   ├── data_fetcher.py → Tennis API (RapidAPI)
          │                               │
          ├─ For each match:             ─┘
          │    ├─ Player 1: profile, surface stats, serve stats, form, rest
          │    ├─ Player 2: same
          │    ├─ H2H record
          │    └─ Run 8-factor prediction engine
          │
          ├─ Dashboard updates live (SSE stream)
          │
          └─ Telegram: header + each prediction + summary footer
```

---

## What Data Is Fetched Per Match

| Data Point | API Endpoint Used | Used For |
|---|---|---|
| Today's fixtures + odds | `/fixtures/{date}` | Match list, odds for value bet check |
| H2H record | embedded in fixture + `/h2h/{p1}/{p2}` | H2H factor |
| Player ranking + points | `/player/profile/{id}` | Ranking factor |
| Player age | `/player/profile/{id}` | Age/fitness factor |
| Surface win % | `/player/surface-summary/{id}` | Surface specialist factor |
| Titles on surface | `/player/profile/{id}` surface tournaments | Surface expert bonus |
| First serve %, aces, BP stats | `/player/match-stats/{id}` | Serve + clutch factors |
| Recent form + days rest | `/player/past-matches/{id}` | Form + fatigue factors |

---

## Prediction Engine Factors (Surface-Weighted)

| Factor | Clay | Grass | Hard | Indoor |
|---|---|---|---|---|
| ATP/WTA Ranking | 22% | 20% | 25% | 23% |
| Recent Form (last 10) | 22% | 18% | 20% | 20% |
| Head-to-Head | 14% | 13% | 14% | 14% |
| Surface win rate + titles | 18% | 15% | 12% | 10% |
| Serve (1st serve %, aces) | 6% | 16% | 12% | 15% |
| Break point stats | 10% | 8% | 9% | 10% |
| Fatigue / rest days | 5% | 6% | 5% | 5% |
| Age + physical fitness | 3% | 4% | 3% | 3% |

---

## .env Options

| Key | Default | Description |
|---|---|---|
| `RAPIDAPI_KEY` | — | **Required.** Your RapidAPI key |
| `TELEGRAM_BOT_TOKEN` | — | Your Telegram bot token |
| `TELEGRAM_CHAT_ID` | — | Your Telegram chat ID |
| `TOURS` | `atp,wta` | Which tours to scan |
| `MIN_CONFIDENCE` | `Medium` | Minimum confidence level to send via Telegram |
| `VALUE_BETS_ONLY` | `false` | Only send value bets to Telegram |

---

## Daily Usage

Just run `python app.py` each morning. The bot:
- Scans that day's matches on startup
- Sends predictions to Telegram automatically
- Dashboard is available all day at http://127.0.0.1:5000
- Click "Scan Today" to re-run at any time (e.g. if late matches were added)

⚠️ Predictions are for analytical use only. Please bet responsibly.
