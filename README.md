# XAUUSD Vision Bot

An automated Gold trading system that reads live chart screenshots using a local vision LLM, scores setups against a deterministic rule engine, and executes trades directly on cTrader — with a Flask dashboard and full Telegram control interface.

---

## How It Works

```
Every 2 minutes (NY session only)
         │
         ▼
  Screenshot capture        ← mss (multi-monitor support)
         │
         ▼
  Vision extraction         ← Qwen2.5-VL (local, via Ollama)
  (condition, direction,
   entry quality, AOI,
   shift, cleanliness)
         │
         ▼
  Rule engine scoring       ← scorer.py (deterministic, 0–5)
         │
         ▼
  Score ≥ 4?
  ├── NO  → Telegram: no-trade reason + explanation
  └── YES → Calculate lot size → Execute on cTrader
                │
                ▼
         Price monitor       ← OCR loop every 0.1s
         (trailing stop,
          TP/SL detection)
                │
                ▼
         Telegram alert + Dashboard update
```

- Vision model = **eyes only** — extracts structured fields, makes zero decisions
- Rule engine = **brain** — all trade decisions are deterministic and auditable
- Qwen3 reasoning = **explainer** — generates human-readable trade summaries
- cTrader execution = **pyautogui** UI automation with calibrated screen coordinates

---

## Features

- **Multi-monitor chart capture** — DPI-aware screenshots via `mss`
- **Dual timeframe (HTF/LTF)** — optional 1h bias filter over 1m entries
- **Local vision LLM** — Qwen2.5-VL reads chart structure, no cloud API needed
- **Deterministic scoring** — 5-point rule engine, fully transparent and auditable
- **Live OCR price feed** — Tesseract extracts live price at 10 reads/sec
- **Trailing stop engine** — activates at 70% of TP distance, tracks automatically
- **cTrader UI execution** — calibrated click automation for order placement
- **Flask dashboard** — live trade state, PnL, history, manual close
- **Full Telegram interface** — alerts, commands, LLM chat via `@yourbotname`
- **Risk management** — per-trade % sizing, daily loss halt, max drawdown halt

---

## Tech Stack

| Layer | Tools |
|---|---|
| Language | Python 3.11+ |
| Vision LLM | Ollama — `qwen2.5vl:latest` |
| Reasoning LLM | Ollama — `qwen3` / `qwen2.5:7b` |
| Chart capture | `mss` (multi-monitor, DPI-aware) |
| Price OCR | `pytesseract` + `Pillow` |
| Trade execution | `pyautogui` (cTrader UI automation) |
| Dashboard | Flask + vanilla HTML/JS |
| Alerts | Telegram Bot API |
| Risk engine | Custom — per-trade sizing, daily halt |

---

## Project Structure

```
xauusd-vision-bot/
│
├── xauusd_local/              # Core trading bot
│   ├── main.py                # Entry point — 3 threads (scan, price monitor, telegram)
│   ├── config.py              # All settings — edit this file only
│   ├── vision.py              # Chart → structured fields (Qwen2.5-VL)
│   ├── scorer.py              # Deterministic rule engine (0–5 score)
│   ├── reasoner.py            # LLM explanations + Telegram command parsing
│   ├── price_monitor.py       # OCR price loop + trailing stop
│   ├── chart_capture.py       # mss screenshot
│   ├── chart_switcher.py      # HTF/LTF tab switching
│   ├── ctrader_executor.py    # pyautogui trade execution
│   ├── notifier.py            # Telegram alert formatting
│   ├── state.py               # In-memory trade state
│   ├── trade_logger.py        # JSONL trade log
│   ├── telegram_listener.py   # Telegram command handler
│   └── calibrate_crop.py      # OCR crop calibration tool
│
├── xauusd_dashboard/          # Web dashboard + extended Telegram bot
│   ├── server.py              # Flask API + static dashboard server
│   ├── gold_ny_signal.py      # NY session signal engine
│   ├── gold_ny_bot.py         # Bot orchestrator
│   ├── gold_ny_levels.py      # Key level detection
│   ├── telegram_commander.py  # Extended Telegram command interface
│   ├── qwen_commander.py      # Qwen-powered Telegram chat
│   ├── ctrader_executor.py    # Execution layer (dashboard version)
│   ├── price_monitor.py       # Price feed for dashboard
│   └── risk_manager.py        # Daily loss + drawdown tracking
│
├── .env.example               # Key template
├── .gitignore
└── README.md
```

---

## Setup

### Prerequisites

- Python 3.11+
- [Ollama](https://ollama.com) running locally
- [Tesseract OCR](https://github.com/UB-Mannheim/tesseract/wiki) installed
- cTrader open on a calibrated monitor
- Telegram bot token + chat ID

### Pull models

```bash
ollama pull qwen2.5vl:latest
ollama pull qwen2.5:7b
```

### Install dependencies

```bash
pip install -r requirements.txt
```

### Configure

```bash
cp .env.example .env
```

Edit `.env`:

```env
TELEGRAM_BOT_TOKEN=your_telegram_bot_token
TELEGRAM_CHAT_ID=your_telegram_chat_id
```

Then open `config.py` and adjust:
- `SESSION_START_UTC` / `SESSION_END_UTC` — your trading window
- `CROP_*` values — OCR region for your monitor layout (run `calibrate_crop.py`)
- `CHART_MONITOR_INDEX` — which monitor shows your chart
- `RISK_PCT_PER_TRADE` — default 0.5%

### Calibrate cTrader execution

```bash
python calibrate_crop.py
```

Follow the prompts to set click coordinates for your cTrader layout.

### Run

```bash
# Core bot
cd xauusd_local
python main.py

# Dashboard (separate terminal)
cd xauusd_dashboard
python server.py
# → http://localhost:5000
```

---

## Telegram Commands

| Command | Action |
|---|---|
| `/state` | Bot status, balance, open trade |
| `/pnl` | Live PnL on open position |
| `/close` | Manual trade close |
| `/pause` | Pause auto-trading |
| `/resume` | Resume auto-trading |
| Any message | LLM-powered chat response |

---

## Vision Output Fields

The vision model extracts 6 structured fields per chart scan:

| Field | Values | Meaning |
|---|---|---|
| `CONDITION` | range / trending_range / trend / unclear | Market structure type |
| `DIRECTION` | bullish / bearish / mixed | Trend direction |
| `ENTRY_RELATIVITY` | correct_half / wrong_half / borderline | Entry position quality |
| `AOI` | present / absent | HTF level nearby |
| `SHIFT_QUALITY` | impulsive / weak / none | Momentum of structure break |
| `CLEANLINESS` | clean / choppy | Chart readability |

Score ≥ 4/5 required to enter a trade.

---

## Notes

- Requires cTrader open and visible on the configured monitor
- OCR price extraction is monitor/resolution dependent — recalibrate `CROP_*` values if price reads fail
- HTF bias filter is disabled by default — enable in `config.py` once tab positions are calibrated
- For educational and research purposes only — not financial advice

---

## License

MIT
