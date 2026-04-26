"""
ctrader_executor.py — UI automation for cTrader order placement.

Uses pyautogui to locate and fill the cTrader order panel fields:
  Quantity, Stop Loss, Take Profit → Place Order

IMPORTANT: Run cTrader on your primary monitor. Call calibrate() once
to record the field positions, then execute_trade() places orders.

Setup:
  pip install pyautogui pillow
"""

import time
import logging
import pyautogui
import pyperclip
import pygetwindow as gw

logger = logging.getLogger(__name__)

# ── Safety ────────────────────────────────────────────────────────────────────
pyautogui.FAILSAFE  = True    # move mouse to top-left corner to abort
pyautogui.PAUSE     = 0.15    # small delay between actions

def activate_ctrader_window() -> bool:
    """Activate the cTrader window. Returns True if found and activated."""
    try:
        windows = gw.getWindowsWithTitle("cTrader")
        if not windows:
            # Try partial match
            all_windows = gw.getAllTitles()
            for title in all_windows:
                if "cTrader" in title:
                    windows = gw.getWindowsWithTitle(title)
                    break
        if windows:
            window = windows[0]
            window.activate()
            time.sleep(0.5)  # Wait for window to be active
            return True
        else:
            logger.error("cTrader window not found")
            return False
    except Exception as e:
        logger.error(f"Failed to activate cTrader window: {e}")
        return False

# ── Field positions (pixels) — set via calibrate() or manually ───────────────
# These are the centre coordinates of each input field in cTrader's order panel.
# Run calibrate() with cTrader open to record them automatically.
FIELD_POSITIONS: dict = {
    "buy_btn":     (4641, 253),   # calibrated 2026-04-16
    "sell_btn":    (4480, 250),   # calibrated 2026-04-16
    "quantity":    (4451, 337),   # calibrated 2026-04-16
    "stop_loss":   (4470, 421),   # Est. Price field (SL row)
    "take_profit": (4663, 421),   # Est. Price field (TP row)
    "place_order": (4555, 559),
    "close_trade": (4343, 1107),  # close/X button on open position
    "confirm_order": None,  # No confirmation dialog in cTrader
}
# ─────────────────────────────────────────────────────────────────────────────


def calibrate() -> None:
    """
    Interactive calibration — moves mouse to let you record field positions.
    Run once with cTrader open and the order panel visible.
    Results printed to console — paste into FIELD_POSITIONS above.
    """
    import json

    steps = [
        ("buy_btn",     "the BUY button (top right, green)"),
        ("sell_btn",    "the SELL button (top left, orange)"),
        ("quantity",    "the Quantity input field"),
        ("stop_loss",   "the SL Est. Price field (left price input)"),
        ("take_profit", "the TP Est. Price field (right price input)"),
        ("place_order", "the Place Order button"),
        ("close_trade", "the X / close button on an open position"),
        ("confirm_order", "the OK / Confirm button in the order confirmation dialog (if it appears)"),
    ]
    recorded = {}

    print("\n=== cTrader Field Calibration ===")
    print("Move your mouse to each field and press Enter to record its position.")
    print("Make sure cTrader is open with the order panel visible.\n")

    for field, description in steps:
        input(f"  Move mouse to [{description}], then press Enter...")
        x, y = pyautogui.position()
        recorded[field] = (x, y)
        print(f"  Recorded {field}: ({x}, {y})")

    print("\n✅ Calibration complete. Add these to FIELD_POSITIONS in ctrader_executor.py:")
    print(json.dumps(recorded, indent=2))
    return recorded


def _click_field(pos: tuple, value: str) -> None:
    """Click a field, clear it, and type the value."""
    if pos is None:
        raise ValueError("Field position not calibrated. Run calibrate() first.")
    x, y = pos
    # Triple-click selects all text in the field reliably (ctrl+a alone fails in cTrader)
    pyautogui.click(x, y, clicks=3, interval=0.08)
    time.sleep(0.15)
    pyautogui.press("delete")
    time.sleep(0.05)
    # Belt-and-suspenders: select any remnants then overwrite via clipboard
    pyautogui.hotkey("ctrl", "a")
    time.sleep(0.05)
    pyperclip.copy(str(value))
    pyautogui.hotkey("ctrl", "v")
    time.sleep(0.15)


def calculate_lot_size(
    balance: float,
    entry: float,
    sl: float,
    risk_pct: float = 0.005,
    max_lot: float  = 0.3,
) -> float:
    """
    XAUUSD position sizing.
    risk_usd = balance * risk_pct
    raw_lot  = risk_usd / (sl_distance * entry * 0.01)
    Rounded DOWN to nearest 0.1, capped at max_lot.
    """
    sl_distance = abs(entry - sl)
    if sl_distance < 0.1:
        logger.warning(f"SL distance too small ({sl_distance}) — defaulting to min lot 0.01")
        return 0.01

    risk_usd = balance * risk_pct
    # XAUUSD: dollar risk = sl_distance * lot * 100
    raw_lot  = risk_usd / (sl_distance * 100)
    capped   = min(raw_lot, max_lot)
    # Round DOWN to nearest 0.01
    final    = round(int(capped * 100) / 100, 2)
    final    = max(final, 0.01)   # minimum 0.01 lots

    logger.info(
        f"Lot calc: balance={balance} risk%={risk_pct} "
        f"entry={entry} sl={sl} sl_dist={sl_distance:.2f} "
        f"raw={raw_lot:.3f} capped={capped:.3f} final={final}"
    )
    return final


def validate_fields(quantity: float, sl: float, tp: float, entry: float, side: str = "Buy", check_calibration: bool = True) -> list:
    """Returns list of validation errors. Empty = all good."""
    errors = []
    if quantity <= 0:
        errors.append(f"Invalid quantity: {quantity}")
    if sl <= 0:
        errors.append(f"Invalid SL: {sl}")
    if tp <= 0:
        errors.append(f"Invalid TP: {tp}")
    if side == "Buy":
        if sl >= entry:
            errors.append(f"SL ({sl}) must be below entry ({entry}) for Buy")
        if tp <= entry:
            errors.append(f"TP ({tp}) must be above entry ({entry}) for Buy")
    else:  # Sell
        if sl <= entry:
            errors.append(f"SL ({sl}) must be above entry ({entry}) for Sell")
        if tp >= entry:
            errors.append(f"TP ({tp}) must be below entry ({entry}) for Sell")
    if check_calibration:
        side_key = "buy_btn" if side == "Buy" else "sell_btn"
        required = [side_key, "quantity", "stop_loss", "take_profit", "place_order"]
        missing  = [k for k in required if not FIELD_POSITIONS.get(k)]
        if missing:
            errors.append(f"Not calibrated: {missing} — run calibrate() first")
    return errors


def execute_trade(
    entry: float,
    sl: float,
    tp: float,
    balance: float,
    side: str       = "Buy",
    risk_pct: float = 0.005,
    max_lot: float  = 0.3,
    dry_run: bool   = True,
) -> dict:
    """
    Places a Buy or Sell order in cTrader via UI automation.

    Args:
        entry:    Entry price (from Claude signal)
        sl:       Stop loss price
        tp:       Take profit price
        balance:  Current account balance
        side:     "Buy" or "Sell"
        risk_pct: Risk per trade as decimal (0.005 = 0.5%)
        max_lot:  Maximum allowed lot size
        dry_run:  If True, logs what would happen but doesn't click anything

    Returns:
        dict with status, lot_size, risk_usd, errors
    """
    lot_size = calculate_lot_size(balance, entry, sl, risk_pct, max_lot)
    errors   = validate_fields(lot_size, sl, tp, entry, side=side, check_calibration=not dry_run)

    result = {
        "status":   "dry_run" if dry_run else "pending",
        "lot_size": lot_size,
        "risk_usd": round(balance * risk_pct, 2),
        "entry":    entry,
        "sl":       sl,
        "tp":       tp,
        "errors":   errors,
    }

    if errors:
        logger.error(f"Trade validation failed: {errors}")
        result["status"] = "error"
        return result

    if dry_run:
        logger.info(
            f"[DRY RUN] Would place {side.upper()}: qty={lot_size} sl={sl} tp={tp} "
            f"risk=${result['risk_usd']}"
        )
        result["status"] = "dry_run"
        return result

    # Activate cTrader window
    if not activate_ctrader_window():
        result["status"] = "error"
        result["errors"].append("Could not activate cTrader window")
        return result

    try:
        logger.info(f"Placing {side.upper()} order: qty={lot_size} entry={entry} sl={sl} tp={tp}")

        # Step 1: Click Buy or Sell button to set direction
        side_key = "buy_btn" if side == "Buy" else "sell_btn"
        side_pos  = FIELD_POSITIONS.get(side_key)
        if side_pos is None:
            raise ValueError(f"{side_key} not calibrated — run calibrate() first")
        pyautogui.click(side_pos[0], side_pos[1])
        time.sleep(0.2)
        logger.info(f"  ✓ {side.upper()} button clicked")

        # Step 2: Quantity
        _click_field(FIELD_POSITIONS["quantity"], lot_size)
        logger.info(f"  ✓ Quantity set: {lot_size}")

        # Step 3: Stop Loss
        _click_field(FIELD_POSITIONS["stop_loss"], sl)
        logger.info(f"  ✓ Stop Loss set: {sl}")

        # Step 4: Take Profit
        _click_field(FIELD_POSITIONS["take_profit"], tp)
        logger.info(f"  ✓ Take Profit set: {tp}")

        # Step 5: Final pause for human review
        time.sleep(0.5)

        # Step 6: Click Place Order
        pos = FIELD_POSITIONS["place_order"]
        pyautogui.click(pos[0], pos[1])
        logger.info("  ✓ Place Order clicked")

        # Step 7: If confirmation dialog appears, click confirm
        confirm_pos = FIELD_POSITIONS.get("confirm_order")
        if confirm_pos:
            time.sleep(0.5)  # Wait for dialog
            pyautogui.click(confirm_pos[0], confirm_pos[1])
            logger.info("  ✓ Order confirmed")

        result["status"] = "submitted"

    except Exception as e:
        logger.error(f"Order execution failed: {e}")
        result["status"] = "error"
        result["errors"].append(str(e))

    return result


def manual_close(dry_run: bool = True) -> bool:
    """
    Manual trade exit — clicks the close/X button on the open position.
    Requires FIELD_POSITIONS["close_trade"] to be calibrated.
    """
    close_pos = FIELD_POSITIONS.get("close_trade")

    if dry_run:
        logger.info("[DRY RUN] Would click close trade button")
        return True

    if close_pos is None:
        logger.error("close_trade position not calibrated")
        return False

    try:
        pyautogui.click(close_pos[0], close_pos[1])
        logger.info("Manual close triggered")
        return True
    except Exception as e:
        logger.error(f"Manual close failed: {e}")
        return False


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")
    print("Run calibrate() to record field positions, then execute_trade() to place orders.")
    print("Example dry run:")
    result = execute_trade(entry=4720, sl=4715, tp=4740, balance=9811.41, dry_run=True)
    print(result)
