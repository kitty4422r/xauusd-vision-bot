"""
reasoner.py — Qwen3 reasoning layer.

Three jobs:
  1. explain_trade()  — generate a human-readable trade explanation
  2. classify_intent() — detect message intent before any Qwen call
  3. parse_action()   — interpret a Telegram message into a strict structured action
  4. chat_reply()     — fallback conversational response for non-command messages

Qwen3 does NOT decide trades. The scorer.py rule engine does.
"""

import json
import logging
import re
import urllib.request
from typing import Optional
from dataclasses import dataclass

from config import OLLAMA_BASE_URL, REASONING_MODEL, INTENT_MODEL

logger = logging.getLogger("reasoner")


# ── Command schema ─────────────────────────────────────────────────────────────
VALID_ACTIONS = {
    "OPEN_TRADE",
    "CLOSE_TRADE",
    "SHOW_PNL",
    "SHOW_STATE",
    "NONE",
}

# Intent classifications from Qwen
INTENT_PRICE_QUERY       = "PRICE_QUERY"       # user asking current gold price
INTENT_PNL_QUERY         = "PNL_QUERY"         # profit/loss/trade status
INTENT_MARKET_ANALYSIS   = "MARKET_ANALYSIS"   # chart/price action/technical
INTENT_TRADE_COMMAND     = "TRADE_COMMAND"     # open/close/pause/resume trade
INTENT_CHAT              = "CHAT"              # general conversation


@dataclass
class ParsedCommand:
    action:   str
    lots:     Optional[float] = None
    sl_pips:  Optional[int]   = None
    tp_pips:  Optional[int]   = None
    trade_type: Optional[str] = None   # "BUY" or "SELL"
    raw:      str = ""


ACTION_SYSTEM = """You are a trading bot action parser. The user sends a natural language trading or bot-control command.
Output ONLY one line with one of these structured commands, nothing else:

ACTION: OPEN_TRADE
ACTION: CLOSE_TRADE
ACTION: SHOW_PNL
ACTION: SHOW_STATE
ACTION: NONE

Rules:
- Use ACTION: OPEN_TRADE only when the user wants to open a new trade position.
- Use ACTION: CLOSE_TRADE only when the user wants to exit or close the current trade.
- Use ACTION: SHOW_PNL only for direct profit/loss inquiries.
- Use ACTION: SHOW_STATE only for requests about bot status or account state.
- Use ACTION: NONE for any non-actionable or unclear input.

Output EXACTLY one line, no explanations, no markdown, no extra text."""

EXPLAIN_SYSTEM = """You are a trading assistant explaining a XAUUSD trade decision. Be concise.
Maximum 3 sentences. No bullet points. Plain text only."""

CHAT_SYSTEM = """You are an AI assistant embedded in a XAUUSD trading bot. \
You help the trader by answering questions about the market, the bot, trading concepts, \
or general conversation. You have access to the bot's context when provided. \
Be concise, friendly, and helpful. Plain text only, no markdown. Max 4 sentences."""

INTENT_CLASSIFIER_SYSTEM = """You are an intent classifier for a XAUUSD trading bot. \
Classify the user's message into exactly ONE of these intents:

PRICE_QUERY - User asking about the current gold price or price level
PNL_QUERY - User asking about profit/loss, trade status, or trading performance
MARKET_ANALYSIS - User asking about chart analysis, price action, or technical explanation
TRADE_COMMAND - User asking to open/close trade, or control bot (pause/resume)
CHAT - General conversation or anything else

Output ONLY the intent name on one line, nothing else.
Examples:
"what's the current price?" → PRICE_QUERY
"how's my pnl?" → PNL_QUERY
"what's happening on the chart?" → MARKET_ANALYSIS
"close the trade" → TRADE_COMMAND
"how are you?" → CHAT"""


def _call(system: str, user: str, model: Optional[str] = None, timeout: Optional[int] = None) -> str:
    """Call Ollama with the specified model. Uses REASONING_MODEL if no model specified."""
    try:
        model_to_use = model or REASONING_MODEL
        payload = {
            "model": model_to_use,
            "stream": False,
            "messages": [
                {"role": "system",  "content": system},
                {"role": "user",    "content": user},
            ]
        }
        data = json.dumps(payload).encode("utf-8")
        req  = urllib.request.Request(
            f"{OLLAMA_BASE_URL}/api/chat",
            data=data,
            headers={"Content-Type": "application/json"},
            method="POST"
        )
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            result = json.loads(resp.read())
            return result["message"]["content"].strip()
    except Exception as e:
        logger.error(f"Reasoner call failed: {e}")
        return ""


def explain_trade(vision_raw: str, score_result, entry: float, sl: float, tp: float, side: str) -> str:
    """Generate a trade explanation for Telegram."""
    prompt = (
        f"Chart analysis: {vision_raw}\n"
        f"Score: {score_result.score}/5\n"
        f"Breakdown: {score_result.breakdown}\n"
        f"Trade: {side} at {entry}, SL {sl}, TP {tp}\n"
        "Explain why this trade was taken in 2-3 sentences."
    )
    result = _call(EXPLAIN_SYSTEM, prompt)
    return result if result else f"Score {score_result.score}/5 — {score_result.reason}"


def explain_no_trade(vision_raw: str, score_result) -> str:
    """Generate a short no-trade explanation."""
    prompt = (
        f"Chart analysis: {vision_raw}\n"
        f"Score: {score_result.score}/5\n"
        f"Reason skipped: {score_result.reason}\n"
        "In one sentence, explain why no trade was taken."
    )
    result = _call(EXPLAIN_SYSTEM, prompt)
    return result if result else score_result.reason


def chat_reply(text: str, bot_context: str = "") -> str:
    """
    Fallback conversational handler for non-command Telegram messages.
    Optionally inject live bot context (balance, trade state, last score, etc.)
    so Qwen3 can give informed answers without access to state directly.
    """
    user_prompt = text
    if bot_context:
        user_prompt = f"[Bot context]\n{bot_context}\n\n[User message]\n{text}"

    result = _call(CHAT_SYSTEM, user_prompt)
    return result if result else "Sorry, I couldn't process that right now."


def classify_intent(text: str) -> str:
    """
    Classify user message intent using fast intent model.
    
    CRITICAL: Qwen ALWAYS decides intent (except for slash commands which are handled upstream).
    Returns one of: PRICE_QUERY, PNL_QUERY, MARKET_ANALYSIS, TRADE_COMMAND, CHAT
    """
    result = _call(INTENT_CLASSIFIER_SYSTEM, text, model=INTENT_MODEL)
    intent = result.strip().upper()
    
    # Validate against known intents
    valid_intents = {
        INTENT_PRICE_QUERY,
        INTENT_PNL_QUERY,
        INTENT_MARKET_ANALYSIS,
        INTENT_TRADE_COMMAND,
        INTENT_CHAT
    }
    
    if intent in valid_intents:
        return intent
    
    logger.warning(f"Invalid intent from Qwen: '{intent}', defaulting to CHAT")
    return INTENT_CHAT


def parse_action(text: str) -> ParsedCommand:
    """Parse a Telegram message into a strict structured trading action."""
    for attempt in range(2):
        raw_response = _call(ACTION_SYSTEM, text)
        action = "NONE"
        for line in raw_response.splitlines():
            if line.strip().upper().startswith("ACTION:"):
                action = line.split("ACTION:", 1)[1].strip().upper()
                break

        if action in VALID_ACTIONS:
            return ParsedCommand(action=action, raw=raw_response)

        logger.warning("Invalid action parser output, retrying... (%s)", raw_response)

    logger.warning("Action parser invalid twice; defaulting to NONE")
    return ParsedCommand(action="NONE", raw=raw_response)
