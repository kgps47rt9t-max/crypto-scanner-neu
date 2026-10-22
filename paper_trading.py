#!/usr/bin/env python3
"""Virtual-only paper trading based on scanner_log.csv. Never sends blockchain transactions."""
from __future__ import annotations

import csv
import json
import logging
import time
from datetime import datetime, timezone, timedelta
from pathlib import Path

import requests

API_ROOT = "https://api.geckoterminal.com/api/v2"
STATE_PATH = Path("paper_trading_state.json")
TRADES_PATH = Path("paper_trades.csv")
EQUITY_PATH = Path("paper_equity.csv")
SCANNER_LOG_PATH = Path("scanner_log.csv")

START_CAPITAL_USD = 1000.0
POSITION_SIZE_USD = 20.0
MAX_OPEN_POSITIONS = 10
STOP_LOSS_PCT = -0.10
TAKE_PROFIT_PCT = 0.20
MAX_HOLD_DAYS = 7
# Simplified simulation assumptions, not actual venue-specific fees.
ESTIMATED_COST_PER_SIDE = 0.005  # 0.3% fee + 0.2% slippage per side
MISSING_PRICE_GRACE_HOURS = 72
MISSING_PRICE_RETRIES_BEFORE_REVIEW = 6
STALE_PRICE_HOURS = 24
TEST_DAYS = 60
REQUEST_TIMEOUT = 15
REQUEST_DELAY_SECONDS = 0.4

LOG = logging.getLogger("paper-trading")
logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")

TRADE_FIELDS = [
    "opened_at_utc", "closed_at_utc", "network", "pool_address", "pool_name",
    "token_symbol", "entry_price_usd", "exit_price_usd", "position_usd",
    "estimated_cost_per_side_pct", "quantity_after_entry_costs", "exit_reason",
    "gross_price_change_pct", "net_pnl_usd", "status", "notes"
]
EQUITY_FIELDS = [
    "date_utc", "cash_usd", "open_positions", "open_position_value_usd",
    "total_equity_usd", "realized_pnl_usd", "unrealized_pnl_usd",
    "stale_positions", "unpriced_positions", "test_day"
]
SESSION = requests.Session()
SESSION.headers.update({
    "Accept": "application/json;version=20230302",
    "User-Agent": "ReadonlyPaperTrading-v1.1"
})
_last_request = 0.0


def now_utc() -> datetime:
    return datetime.now(timezone.utc)


def iso(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).isoformat()


def parse_iso(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc)
    except (TypeError, ValueError):
        return None


def read_rows(path: Path) -> list[dict[str, str]]:
    if not path.exists():
        return []
    with path.open("r", newline="", encoding="utf-8") as f:
        return list(csv.DictReader(f))


def write_rows(path: Path, fields: list[str], rows: list[dict]) -> None:
    tmp = path.with_suffix(path.suffix + ".tmp")
    with tmp.open("w", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=fields, extrasaction="ignore")
        writer.writeheader()
        writer.writerows(rows)
    tmp.replace(path)


def append_row(path: Path, fields: list[str], row: dict) -> None:
    new_file = not path.exists() or path.stat().st_size == 0
    with path.open("a", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=fields, extrasaction="ignore")
        if new_file:
            writer.writeheader()
        writer.writerow(row)


def load_state() -> dict:
    if not STATE_PATH.exists():
        return {
            "started_at_utc": iso(now_utc()),
            "cash_usd": START_CAPITAL_USD,
            "positions": [],
            "seen_pools": [],
            "realized_pnl_usd": 0.0,
            "missing_price_events": {},
            "test_status": "RUNNING",
        }
    try:
        state = json.loads(STATE_PATH.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise RuntimeError(
            "paper_trading_state.json ist nicht lesbar. Aus Sicherheitsgründen "
            "wird kein neuer Kontostand angelegt; bitte die Datei wiederherstellen."
        ) from exc
    state.setdefault("cash_usd", START_CAPITAL_USD)
    state.setdefault("positions", [])
    state.setdefault("seen_pools", [])
    state.setdefault("realized_pnl_usd", 0.0)
    state.setdefault("missing_price_events", {})
    state.setdefault("test_status", "RUNNING")
    return state


def save_state(state: dict) -> None:
    tmp = STATE_PATH.with_suffix(".tmp")
    tmp.write_text(json.dumps(state, indent=2) + "\n", encoding="utf-8")
    tmp.replace(STATE_PATH)


def get_pool_price(network: str, address: str) -> tuple[float | None, str]:
    """Returns (price, status). No fabricated price is ever used for a trade."""
    global _last_request
    elapsed = time.monotonic() - _last_request
    if elapsed < REQUEST_DELAY_SECONDS:
        time.sleep(REQUEST_DELAY_SECONDS - elapsed)
    _last_request = time.monotonic()
    try:
        response = SESSION.get(
            f"{API_ROOT}/networks/{network}/pools/{address}",
            timeout=REQUEST_TIMEOUT
        )
        if response.status_code == 404:
            return None, "NOT_FOUND"
        if response.status_code == 429:
            return None, "API_RATE_LIMIT"
        response.raise_for_status()
        attrs = (response.json().get("data") or {}).get("attributes") or {}
        raw = attrs.get("base_token_price_usd")
        price = float(raw) if raw not in (None, "") else 0.0
        if price <= 0 or price != price or price in (float("inf"), float("-inf")):
            return None, "NO_VALID_PRICE"
        return price, "OK"
    except requests.RequestException as exc:
        LOG.warning("Kursabruf für %s fehlgeschlagen (%s).", address, type(exc).__name__)
        return None, "REQUEST_ERROR"
    except (ValueError, TypeError):
        return None, "INVALID_RESPONSE"


def close_position(state: dict, pos: dict, exit_price: float, reason: str,
                   closed_at: datetime, notes: str = "") -> None:
    entry = float(pos["entry_price_usd"])
    qty = float(pos["quantity_after_entry_costs"])
    invested = float(pos["position_usd"])
    # Exit-side estimated fee/slippage is deducted from actual returned price.
    proceeds = qty * exit_price * (1.0 - ESTIMATED_COST_PER_SIDE)
    pnl = proceeds - invested
    gross_change_pct = (exit_price / entry - 1.0) * 100.0
    state["cash_usd"] = float(state["cash_usd"]) + proceeds
    state["realized_pnl_usd"] = float(state["realized_pnl_usd"]) + pnl
    append_row(TRADES_PATH, TRADE_FIELDS, {
        "opened_at_utc": pos["opened_at_utc"],
        "closed_at_utc": iso(closed_at),
        "network": pos["network"],
        "pool_address": pos["pool_address"],
        "pool_name": pos.get("pool_name", ""),
        "token_symbol": pos.get("token_symbol", ""),
        "entry_price_usd": f"{entry:.12g}",
        "exit_price_usd": f"{exit_price:.12g}",
        "position_usd": f"{invested:.2f}",
        "estimated_cost_per_side_pct": f"{ESTIMATED_COST_PER_SIDE * 100:.2f}",
        "quantity_after_entry_costs": f"{qty:.12g}",
        "exit_reason": reason,
        "gross_price_change_pct": f"{gross_change_pct:.4f}",
        "net_pnl_usd": f"{pnl:.4f}",
        "status": "CLOSED",
        "notes": notes,
    })
    LOG.info("PAPER-VERKAUF %s: %s, Netto-P/L $%.2f", pos.get("token_symbol", "?"), reason, pnl)


def append_terminal_loss(state: dict, pos: dict, closed_at: datetime, reason: str) -> None:
    """Conservative accounting convention: a confirmed long outage/delisting is treated as -100%."""
    invested = float(pos["position_usd"])
    state["realized_pnl_usd"] = float(state["realized_pnl_usd"]) - invested
    # The position was funded from cash at entry; a total loss returns $0.
    append_row(TRADES_PATH, TRADE_FIELDS, {
        "opened_at_utc": pos["opened_at_utc"],
        "closed_at_utc": iso(closed_at),
        "network": pos["network"],
        "pool_address": pos["pool_address"],
        "pool_name": pos.get("pool_name", ""),
        "token_symbol": pos.get("token_symbol", ""),
        "entry_price_usd": pos["entry_price_usd"],
        "exit_price_usd": "0",
        "position_usd": f"{invested:.2f}",
        "estimated_cost_per_side_pct": f"{ESTIMATED_COST_PER_SIDE * 100:.2f}",
        "quantity_after_entry_costs": pos["quantity_after_entry_costs"],
        "exit_reason": reason,
        "gross_price_change_pct": "-100.0000",
        "net_pnl_usd": f"{-invested:.4f}",
        "status": "CLOSED_TOTAL_LOSS_ASSUMPTION",
        "notes": "Konservative Testannahme nach wiederholtem Kursausfall; kein Beweis, dass der Token real wertlos ist.",
    })

def valid_candidate(row: dict[str, str]) -> bool:
    try:
        age = float(row.get("pool_age_hours", ""))
        liquidity = float(row.get("pool_liquidity_usd", ""))
    except (ValueError, TypeError):
        return False

    return (
        row.get("candidate_status") == "WATCHLIST_REVIEW"
        and row.get("network") in {"solana", "eth"}
        and 0 <= age <= 168
        and liquidity >= 10000
    )
def get_latest_candidates() -> list[dict[str, str]]:
    rows = read_rows(SCANNER_LOG_PATH)
    if not rows:
        return []
    latest_stamp = max((r.get("observed_at_utc", "") for r in rows), default="")
    return [
        row for row in rows
        if row.get("observed_at_utc") == latest_stamp
        and valid_candidate(row)
    ]


def record_equity(state: dict, current_prices: dict[str, float], now: datetime,
                  stale_keys: set[str], unpriced_keys: set[str]) -> None:
    open_value = 0.0
    unrealized = 0.0
    for pos in state["positions"]:
        key = f'{pos["network"]}:{pos["pool_address"].lower()}'
        price = current_prices.get(key)
        if price is None:
            price = float(pos.get("last_price_usd", pos["entry_price_usd"]))
        value_after_exit_cost = float(pos["quantity_after_entry_costs"]) * price * (1.0 - ESTIMATED_COST_PER_SIDE)
        open_value += value_after_exit_cost
        unrealized += value_after_exit_cost - float(pos["position_usd"])
    day = now.date().isoformat()
    old = [r for r in read_rows(EQUITY_PATH) if r.get("date_utc") != day]
    started = parse_iso(state["started_at_utc"]) or now
    test_day = max(1, (now.date() - started.date()).days + 1)
    old.append({
        "date_utc": day,
        "cash_usd": f'{float(state["cash_usd"]):.4f}',
        "open_positions": len(state["positions"]),
        "open_position_value_usd": f"{open_value:.4f}",
        "total_equity_usd": f'{float(state["cash_usd"]) + open_value:.4f}',
        "realized_pnl_usd": f'{float(state["realized_pnl_usd"]):.4f}',
        "unrealized_pnl_usd": f"{unrealized:.4f}",
        "stale_positions": len(stale_keys),
        "unpriced_positions": len(unpriced_keys),
        "test_day": min(TEST_DAYS, test_day),
    })
    old.sort(key=lambda r: r.get("date_utc", ""))
    write_rows(EQUITY_PATH, EQUITY_FIELDS, old)


def main() -> int:
    if not SCANNER_LOG_PATH.exists():
        raise RuntimeError("scanner_log.csv fehlt. Bitte zuerst den bestehenden Scanner laufen lassen.")
    state = load_state()
    current_time = now_utc()
    start = parse_iso(state["started_at_utc"]) or current_time
    elapsed_days = (current_time - start).total_seconds() / 86400
    if elapsed_days >= TEST_DAYS:
        state["test_status"] = "COMPLETED"
        save_state(state)
        LOG.info("60-Tage-Test beendet. Keine neuen Positionen mehr. Offene Positionen bleiben in der Schlussbewertung sichtbar.")
        # Continue valuation using last prices, but do not create entries.
        allow_entries = False
    else:
        allow_entries = state.get("test_status") != "COMPLETED"

    candidates = get_latest_candidates()
    prices: dict[str, float] = {}
    stale_keys: set[str] = set()
    unpriced_keys: set[str] = set()
    missing = state["missing_price_events"]
    remaining = []

    # Existing positions are evaluated first. Failed requests never invent an exit price.
    for pos in state["positions"]:
        key = f'{pos["network"]}:{pos["pool_address"].lower()}'
        price, status = get_pool_price(pos["network"], pos["pool_address"])
        if price is not None:
            prices[key] = price
            pos["last_price_usd"] = price
            pos["last_price_at_utc"] = iso(current_time)
            missing.pop(key, None)
            opened = parse_iso(pos["opened_at_utc"]) or current_time
            held_days = (current_time - opened).total_seconds() / 86400
            change = price / float(pos["entry_price_usd"]) - 1.0
            exit_reason = None
            if change <= STOP_LOSS_PCT:
                exit_reason = "STOP_LOSS_THRESHOLD_CROSSED"
            elif change >= TAKE_PROFIT_PCT:
                exit_reason = "TAKE_PROFIT_THRESHOLD_CROSSED"
            elif held_days >= MAX_HOLD_DAYS:
                exit_reason = "MAX_HOLD_7_DAYS"
            if exit_reason:
                close_position(state, pos, price, exit_reason, current_time,
                               "Verkauf zum tatsächlich abgerufenen Kurs; Schwelle kann übersprungen worden sein.")
            else:
                remaining.append(pos)
        else:
            event = missing.setdefault(key, {
                "first_failed_at_utc": iso(current_time),
                "last_failed_at_utc": iso(current_time),
                "failed_attempts": 0,
                "last_status": status,
            })
            event["last_failed_at_utc"] = iso(current_time)
            event["failed_attempts"] = int(event.get("failed_attempts", 0)) + 1
            event["last_status"] = status
            first_failed = parse_iso(event.get("first_failed_at_utc")) or current_time
            failure_hours = (current_time - first_failed).total_seconds() / 3600
            # Treat 404 as stronger evidence, but still require repeated attempts over grace period.
            if failure_hours >= MISSING_PRICE_GRACE_HOURS and int(event["failed_attempts"]) >= MISSING_PRICE_RETRIES_BEFORE_REVIEW:
                append_terminal_loss(state, pos, current_time, "PROLONGED_UNAVAILABLE_TOTAL_LOSS_ASSUMPTION")
                LOG.warning("Position %s nach %d Fehlversuchen über %.1f Stunden konservativ als Totalverlust verbucht.",
                            key, event["failed_attempts"], failure_hours)
                missing.pop(key, None)
            else:
                remaining.append(pos)
                unpriced_keys.add(key)
                last_at = parse_iso(pos.get("last_price_at_utc"))
                if last_at and (current_time - last_at).total_seconds() > STALE_PRICE_HOURS * 3600:
                    stale_keys.add(key)
                LOG.warning("Kein Kurs für %s (%s); Position bleibt offen, kein fiktiver Verkauf.", key, status)
        time.sleep(REQUEST_DELAY_SECONDS)
    state["positions"] = remaining

    seen = set(state["seen_pools"])
    if allow_entries:
        for row in candidates:
            network = (row.get("network") or "").strip()
            address = (row.get("pool_address") or "").strip()
            key = f"{network}:{address.lower()}"
            if not address or network not in {"solana", "eth"} or key in seen:
                continue
            if len(state["positions"]) >= MAX_OPEN_POSITIONS or float(state["cash_usd"]) < POSITION_SIZE_USD:
                break
            price, status = get_pool_price(network, address)
            if price is None:
                LOG.warning("Kein verlässlicher Einstiegskurs für %s (%s); Einstieg ausgelassen.", key, status)
                continue
            quantity = POSITION_SIZE_USD * (1.0 - ESTIMATED_COST_PER_SIDE) / price
            pos = {
                "opened_at_utc": iso(current_time),
                "network": network,
                "pool_address": address,
                "pool_name": row.get("pool_name", ""),
                "token_symbol": row.get("base_token_symbol", ""),
                "entry_price_usd": price,
                "last_price_usd": price,
                "last_price_at_utc": iso(current_time),
                "position_usd": POSITION_SIZE_USD,
                "quantity_after_entry_costs": quantity,
            }
            state["cash_usd"] = float(state["cash_usd"]) - POSITION_SIZE_USD
            state["positions"].append(pos)
            state["seen_pools"].append(key)
            seen.add(key)
            prices[key] = price
            LOG.info("PAPER-EINSTIEG %s (%s) bei $%.10g; Einsatz $%.2f.",
                     pos["token_symbol"], network, price, POSITION_SIZE_USD)
            time.sleep(REQUEST_DELAY_SECONDS)

    record_equity(state, prices, current_time, stale_keys, unpriced_keys)
    save_state(state)
    LOG.info("Paper Trading: Kasse $%.2f | offene Positionen %d/%d | Teststatus %s",
             float(state["cash_usd"]), len(state["positions"]), MAX_OPEN_POSITIONS, state.get("test_status", "RUNNING"))
    LOG.info("Nur Simulation: keine Wallet, keine privaten Schlüssel, keine Transaktionen.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
