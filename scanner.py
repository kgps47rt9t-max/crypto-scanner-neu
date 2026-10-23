#!/usr/bin/env python3
"""Read-only GeckoTerminal pool scanner for Solana and Ethereum, with optional Telegram alerts."""
from __future__ import annotations

import argparse
import csv
import json
import logging
import os
import sys
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional

import requests

API_ROOT = "https://api.geckoterminal.com/api/v2"
CSV_FIELDS = [
    "observed_at_utc", "network", "pool_address", "pool_name",
    "base_token_name", "base_token_symbol", "quote_token_name",
    "quote_token_symbol", "base_token_price_usd", "pool_liquidity_usd",
    "volume_24h_usd", "pool_created_at_utc", "pool_age_hours",
    "risk_level", "risk_reasons", "candidate_status", "candidate_reasons", "data_source"
]
STATE_PATH = Path(os.environ.get("TELEGRAM_STATE_FILE", "telegram_notified.json"))
MAX_MESSAGE_LENGTH = 3900

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(message)s",
    datefmt="%H:%M:%S",
)
LOG = logging.getLogger("crypto-scanner")


def utc_now() -> datetime:
    return datetime.now(timezone.utc)


def parse_datetime(value: Any) -> Optional[datetime]:
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=timezone.utc)
        return parsed.astimezone(timezone.utc)
    except (TypeError, ValueError):
        return None


def as_float(value: Any) -> Optional[float]:
    try:
        if value is None or value == "":
            return None
        result = float(value)
        if result != result or result in (float("inf"), float("-inf")):
            return None
        return result
    except (TypeError, ValueError):
        return None


@dataclass
class PoolRecord:
    network: str
    pool_address: str
    pool_name: str = ""
    base_token_name: str = ""
    base_token_symbol: str = ""
    quote_token_name: str = ""
    quote_token_symbol: str = ""
    base_token_price_usd: Optional[float] = None
    pool_liquidity_usd: Optional[float] = None
    volume_24h_usd: Optional[float] = None
    pool_created_at_utc: str = ""
    pool_age_hours: Optional[float] = None
    risk_level: str = "UNKNOWN"
    risk_reasons: str = ""
    candidate_status: str = "REJECT_FILTER"
    candidate_reasons: str = ""
    data_source: str = "GeckoTerminal public API"

    def to_csv_row(self, observed_at: str) -> dict[str, Any]:
        row = {key: "" for key in CSV_FIELDS}
        row.update({
            "observed_at_utc": observed_at,
            "network": self.network,
            "pool_address": self.pool_address,
            "pool_name": self.pool_name,
            "base_token_name": self.base_token_name,
            "base_token_symbol": self.base_token_symbol,
            "quote_token_name": self.quote_token_name,
            "quote_token_symbol": self.quote_token_symbol,
            "base_token_price_usd": self.base_token_price_usd if self.base_token_price_usd is not None else "",
            "pool_liquidity_usd": self.pool_liquidity_usd if self.pool_liquidity_usd is not None else "",
            "volume_24h_usd": self.volume_24h_usd if self.volume_24h_usd is not None else "",
            "pool_created_at_utc": self.pool_created_at_utc,
            "pool_age_hours": round(self.pool_age_hours, 3) if self.pool_age_hours is not None else "",
            "risk_level": self.risk_level,
            "risk_reasons": self.risk_reasons,
            "candidate_status": self.candidate_status,
            "candidate_reasons": self.candidate_reasons,
            "data_source": self.data_source,
        })
        return row


def extract_pool(network: str, item: dict[str, Any]) -> PoolRecord:
    attrs = item.get("attributes") or {}
    rels = item.get("relationships") or {}
    base_rel = ((rels.get("base_token") or {}).get("data") or {})
    quote_rel = ((rels.get("quote_token") or {}).get("data") or {})
    base_attrs = (item.get("base_token") or {}).get("attributes") or {}
    quote_attrs = (item.get("quote_token") or {}).get("attributes") or {}
    included = item.get("_included") or []
    included_by_id = {x.get("id"): (x.get("attributes") or {}) for x in included if x.get("id")}
    base_attrs = included_by_id.get(base_rel.get("id"), base_attrs)
    quote_attrs = included_by_id.get(quote_rel.get("id"), quote_attrs)

    created = parse_datetime(attrs.get("pool_created_at"))
    age = max(0.0, (utc_now() - created).total_seconds() / 3600) if created else None
    price = as_float(attrs.get("base_token_price_usd"))
    liquidity = as_float(attrs.get("reserve_in_usd"))
    volume_obj = attrs.get("volume_usd") or {}
    volume = as_float(volume_obj.get("h24") if isinstance(volume_obj, dict) else None)
    address = attrs.get("address") or item.get("id", "").split("_", 1)[-1]

    return PoolRecord(
        network=network,
        pool_address=str(address or ""),
        pool_name=str(attrs.get("name") or ""),
        base_token_name=str(base_attrs.get("name") or ""),
        base_token_symbol=str(base_attrs.get("symbol") or ""),
        quote_token_name=str(quote_attrs.get("name") or ""),
        quote_token_symbol=str(quote_attrs.get("symbol") or ""),
        base_token_price_usd=price,
        pool_liquidity_usd=liquidity,
        volume_24h_usd=volume,
        pool_created_at_utc=created.isoformat() if created else "",
        pool_age_hours=age,
    )


def assess_risk(record: PoolRecord, config: dict[str, Any]) -> PoolRecord:
    reasons: list[str] = []
    liquidity = record.pool_liquidity_usd
    price = record.base_token_price_usd
    volume = record.volume_24h_usd
    min_liquidity = float(config.get("min_liquidity_usd", 10000))
    age_limit = float(config.get("max_pool_age_hours", 24))
    medium_multiplier = float(config.get("medium_liquidity_multiplier", 2.0))
    high = False
    medium = False

    if not record.pool_address:
        reasons.append("pool address missing")
        high = True
    if liquidity is None:
        reasons.append("liquidity data missing")
        high = True
    elif liquidity < min_liquidity:
        reasons.append(f"liquidity below ${min_liquidity:,.0f} threshold")
        high = True
    elif liquidity < min_liquidity * medium_multiplier:
        reasons.append("liquidity only modestly above threshold")
        medium = True
    if price is None or price <= 0:
        reasons.append("price missing or non-positive")
        high = True
    if volume is None:
        reasons.append("24h volume unavailable")
        medium = True
    elif volume <= 0:
        reasons.append("24h volume is zero")
        medium = True
    if record.pool_age_hours is None:
        reasons.append("pool age unavailable")
        medium = True
    elif record.pool_age_hours < age_limit:
        reasons.append(f"pool younger than {age_limit:g} hours")
        medium = True

    reasons.append("holder concentration and contract permissions not verified")
    record.risk_level = "HIGH" if high else ("MEDIUM" if medium else "LOWER_FLAGS")
    record.risk_reasons = "; ".join(reasons)
    return record


def assess_candidate(record: PoolRecord, config: dict[str, Any]) -> PoolRecord:
    """Conservative observation filter; passing is not a buy signal."""
    reasons: list[str] = []
    min_liquidity = float(config.get("candidate_min_liquidity_usd", 25000))
    min_volume = float(config.get("candidate_min_volume_24h_usd", 10000))
    min_age = float(config.get("candidate_min_age_hours", 24))

    if not record.pool_address:
        reasons.append("pool address missing")
    if not record.base_token_symbol or not record.quote_token_symbol:
        reasons.append("token symbol data missing")
    if record.base_token_price_usd is None or record.base_token_price_usd <= 0:
        reasons.append("price missing or non-positive")
    if record.pool_liquidity_usd is None:
        reasons.append("liquidity data missing")
    elif record.pool_liquidity_usd < min_liquidity:
        reasons.append(f"liquidity below ${min_liquidity:,.0f}")
    if record.volume_24h_usd is None:
        reasons.append("24h volume unavailable")
    elif record.volume_24h_usd < min_volume:
        reasons.append(f"24h volume below ${min_volume:,.0f}")
    if record.pool_age_hours is None:
        reasons.append("pool age unavailable")
    elif record.pool_age_hours < min_age:
        reasons.append(f"pool younger than {min_age:g} hours")

    reasons.append("holder concentration and contract permissions still unverified")
    blockers = {
        "pool address missing", "token symbol data missing",
        "price missing or non-positive", "liquidity data missing",
        f"liquidity below ${min_liquidity:,.0f}", "24h volume unavailable",
        f"24h volume below ${min_volume:,.0f}", "pool age unavailable",
        f"pool younger than {min_age:g} hours",
    }
    record.candidate_status = "REJECT_FILTER" if any(r in blockers for r in reasons) else "WATCHLIST_REVIEW"
    record.candidate_reasons = "; ".join(reasons)
    return record


def send_telegram_message(message: str) -> bool:
    """Send a Telegram message. Secrets are read from environment variables."""
    token = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
    chat_id = os.environ.get("TELEGRAM_CHAT_ID", "").strip()
    if not token or not chat_id:
        LOG.info("Telegram-Secrets nicht gesetzt; Benachrichtigungen übersprungen.")
        return False
    url = f"https://api.telegram.org/bot{token}/sendMessage"
    try:
        response = requests.post(
            url,
            data={"chat_id": chat_id, "text": message},
            timeout=15,
        )
        response.raise_for_status()
        body = response.json()
        if not body.get("ok"):
            LOG.warning("Telegram hat die Nachricht nicht bestätigt.")
            return False
        return True
    except (requests.RequestException, ValueError):
        # Avoid logging URL/request details because the URL contains the bot token.
        LOG.warning("Telegram-Versand fehlgeschlagen. Bitte Secrets und Bot-Chat prüfen.")
        return False


def load_notified_state(path: Path) -> set[str]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        items = data.get("notified_pool_keys", [])
        return {str(x) for x in items} if isinstance(items, list) else set()
    except FileNotFoundError:
        return set()
    except (OSError, json.JSONDecodeError):
        LOG.warning("Telegram-Statusdatei fehlt oder ist ungültig; starte mit leerem Status.")
        return set()


def save_notified_state(path: Path, keys: set[str]) -> None:
    path.write_text(
        json.dumps({"notified_pool_keys": sorted(keys)}, indent=2) + "\n",
        encoding="utf-8",
    )


def notify_new_candidates(records: list[PoolRecord], path: Path = STATE_PATH) -> None:
    """Send once per network+pool address; successful sends are saved for workflow commit."""
    if not os.environ.get("TELEGRAM_BOT_TOKEN") or not os.environ.get("TELEGRAM_CHAT_ID"):
        LOG.info("Telegram nicht aktiviert; überspringe Kandidatenbenachrichtigungen.")
        return

    notified = load_notified_state(path)
    changed = False
    for record in records:
        if record.candidate_status != "WATCHLIST_REVIEW" or not record.pool_address:
            continue
        key = f"{record.network}:{record.pool_address.lower()}"
        if key in notified:
            continue

        symbol = record.base_token_symbol or record.base_token_name or "Unbekannter Token"
        quote = record.quote_token_symbol or "?"
        price = f"${record.base_token_price_usd:,.8g}" if record.base_token_price_usd is not None else "n/a"
        liquidity = f"${record.pool_liquidity_usd:,.0f}" if record.pool_liquidity_usd is not None else "n/a"
        volume = f"${record.volume_24h_usd:,.0f}" if record.volume_24h_usd is not None else "n/a"
        age = f"{record.pool_age_hours:.1f} Stunden" if record.pool_age_hours is not None else "unbekannt"
        message = (
            f"🔎 Crypto-Scanner: neuer Watchlist-Kandidat\n"
            f"Netzwerk: {record.network}\n"
            f"Token: {symbol}/{quote}\n"
            f"Preis: {price}\nLiquidität: {liquidity}\n"
            f"24h-Volumen: {volume}\nPool-Alter: {age}\n"
            f"Pool-Adresse: {record.pool_address}\n\n"
            f"Filterstatus: WATCHLIST_REVIEW\n"
            f"Hinweis: Keine Kaufempfehlung. Holder-Verteilung und Contract-Berechtigungen sind nicht verifiziert."
        )
        if len(message) > MAX_MESSAGE_LENGTH:
            message = message[:MAX_MESSAGE_LENGTH]
        if send_telegram_message(message):
            notified.add(key)
            changed = True
            LOG.info("Telegram-Benachrichtigung gesendet: %s:%s", record.network, record.pool_address)
        else:
            LOG.warning("Kandidat nicht als benachrichtigt markiert; Versand kann später erneut versucht werden.")

    if changed:
        try:
            save_notified_state(path, notified)
        except OSError:
            LOG.exception("Telegram-Status konnte nicht gespeichert werden; doppelte Meldung ist beim nächsten Lauf möglich.")


class GeckoTerminalClient:
    def __init__(self, timeout: float = 15, delay: float = 1.2, user_agent: str = "CryptoScanner-v0.2-readonly"):
        self.timeout = timeout
        self.delay = max(0.0, delay)
        self.session = requests.Session()
        self.session.headers.update({
            "Accept": "application/json;version=20230302",
            "User-Agent": user_agent,
        })
        self._last_request = 0.0

    def _get_json(self, path: str) -> dict[str, Any]:
        elapsed = time.monotonic() - self._last_request
        if elapsed < self.delay:
            time.sleep(self.delay - elapsed)
        url = f"{API_ROOT}{path}"
        self._last_request = time.monotonic()
        response = self.session.get(url, timeout=self.timeout)
        if response.status_code == 429:
            raise RuntimeError("API rate limit (HTTP 429); increase request delay or wait before retrying.")
        response.raise_for_status()
        try:
            return response.json()
        except ValueError as exc:
            raise RuntimeError("API returned invalid JSON") from exc

    def get_new_pools(self, network: str, limit: int) -> list[dict[str, Any]]:
        result = []
        seen = set()
        included = []

        if limit <= 0:
            return result

        for page in range(1, 11):
            payload = self._get_json(
                f"/networks/{network}/new_pools?page={page}&include=base_token,quote_token"
            )
            data = payload.get("data") or []
            included.extend(payload.get("included") or [])

            if not data:
                break

            for item in data:
                address = item.get("id")
                if not address or address in seen:
                    continue

                seen.add(address)
                result.append(dict(item))

                if len(result) >= limit:
                    break

            if len(result) >= limit:
                break

        for item in result:
            item["_included"] = included

        return result


    def get_established_pools(self, network: str, limit: int) -> list[dict[str, Any]]:
        payload = self._get_json(f"/networks/{network}/pools?page=1&include=base_token,quote_token")
        data = payload.get("data") or []
        included = payload.get("included") or []
        result = []
        for item in data[:max(0, limit)]:
            copy = dict(item)
            copy["_included"] = included
            result.append(copy)
        return result

    def get_pool(self, network: str, address: str) -> Optional[dict[str, Any]]:
        payload = self._get_json(f"/networks/{network}/pools/{address}?include=base_token,quote_token")
        item = payload.get("data")
        if not item:
            return None
        copy = dict(item)
        copy["_included"] = payload.get("included") or []
        return copy


def load_config(path: Path) -> dict[str, Any]:
    with path.open("r", encoding="utf-8") as handle:
        config = json.load(handle)
    networks = config.get("networks", ["solana", "eth"])
    allowed = {"solana", "eth"}
    bad = [n for n in networks if n not in allowed]
    if bad:
        raise ValueError(f"Unsupported network ID(s): {bad}. Allowed: solana, eth")
    config["networks"] = networks
    return config


def ensure_csv_header(path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    if not path.exists() or path.stat().st_size == 0:
        with path.open("w", newline="", encoding="utf-8") as handle:
            csv.DictWriter(handle, fieldnames=CSV_FIELDS).writeheader()


def append_records(path: Path, records: list[PoolRecord], observed_at: str) -> None:
    ensure_csv_header(path)
    with path.open("a", newline="", encoding="utf-8") as handle:
        writer = csv.DictWriter(handle, fieldnames=CSV_FIELDS)
        for record in records:
            writer.writerow(record.to_csv_row(observed_at))


def print_record(record: PoolRecord) -> None:
    price = f"${record.base_token_price_usd:,.8g}" if record.base_token_price_usd is not None else "n/a"
    liq = f"${record.pool_liquidity_usd:,.0f}" if record.pool_liquidity_usd is not None else "n/a"
    vol = f"${record.volume_24h_usd:,.0f}" if record.volume_24h_usd is not None else "n/a"
    age = f"{record.pool_age_hours:.1f}h" if record.pool_age_hours is not None else "n/a"
    label = record.base_token_symbol or record.pool_name or "(unbekannter Pool)"
    print(f"[{record.risk_level}] {record.network} | {label} | Preis {price} | Liquidität {liq} | 24h-Volumen {vol} | Alter {age}")
    print(f"    Pool: {record.pool_address}")
    print(f"    Hinweise: {record.risk_reasons}")
    print(f"    Filter: {record.candidate_status} | {record.candidate_reasons}")


def scan_once(config: dict[str, Any], client: Any) -> list[PoolRecord]:
    all_records: list[PoolRecord] = []
    limit = int(config.get("new_pools_per_network", 1000))
    established = config.get("established_pool_addresses") or {}
    seen: set[tuple[str, str]] = set()

    for network in config["networks"]:
        LOG.info("Scanne neue Pools auf %s ...", network)
        try:
            for item in client.get_new_pools(network, limit):
                try:
                    record = assess_candidate(assess_risk(extract_pool(network, item), config), config)
                    key = (network, record.pool_address.lower())
                    if key not in seen:
                        seen.add(key)
                        all_records.append(record)
                except Exception as exc:
                    LOG.warning("Pool-Daten auf %s konnten nicht verarbeitet werden: %s", network, exc)
        except Exception as exc:
            LOG.error("Neue Pools für %s nicht abrufbar: %s", network, exc)

        established_limit = int(config.get("established_pools_per_network", 5))
        try:
            LOG.info("Scanne zusätzlich aktive/bekannte Pools auf %s ...", network)
            for item in client.get_established_pools(network, established_limit):
                try:
                    record = assess_candidate(assess_risk(extract_pool(network, item), config), config)
                    key = (network, record.pool_address.lower())
                    if key not in seen:
                        seen.add(key)
                        all_records.append(record)
                except Exception as exc:
                    LOG.warning("Aktiver Pool auf %s konnte nicht verarbeitet werden: %s", network, exc)
        except Exception as exc:
            LOG.warning("Aktive Pools für %s nicht abrufbar: %s", network, exc)

        for address in (established.get(network) or []):
            try:
                item = client.get_pool(network, str(address))
                if item:
                    record = assess_candidate(assess_risk(extract_pool(network, item), config), config)
                    key = (network, record.pool_address.lower())
                    if key not in seen:
                        seen.add(key)
                        all_records.append(record)
            except Exception as exc:
                LOG.warning("Bekannter Pool %s (%s) nicht abrufbar: %s", network, address, exc)

    timestamp = utc_now().isoformat()
    csv_path = Path(config.get("csv_path", "scanner_log.csv"))
    try:
        append_records(csv_path, all_records, timestamp)
    except OSError as exc:
        LOG.error("CSV-Protokoll konnte nicht geschrieben werden: %s", exc)

    # Notify after writing the scan results. A successful send is tracked in
    # telegram_notified.json, which the GitHub workflow commits for future runs.
    notify_new_candidates(all_records)

    print(f"\n=== Scan abgeschlossen: {timestamp} | {len(all_records)} Pool(s) ===")
    if not all_records:
        print("Keine Pools erhalten. API-Erreichbarkeit und Limits prüfen.")
    for record in all_records:
        print_record(record)
    print(f"CSV-Protokoll: {csv_path.resolve()}\n")
    return all_records


def main() -> int:
    parser = argparse.ArgumentParser(description="Read-only Solana + Ethereum pool scanner")
    parser.add_argument("--config", default="config.json", help="Konfigurationsdatei (Standard: config.json; sonst config.example.json)")
    parser.add_argument("--once", action="store_true", help="Nur einen Scan durchführen")
    parser.add_argument("--interval", type=int, help="Intervall in Sekunden; überschreibt die Konfiguration")
    args = parser.parse_args()

    config_path = Path(args.config)
    if not config_path.exists() and args.config == "config.json":
        config_path = Path("config.example.json")
    try:
        config = load_config(config_path)
    except (OSError, json.JSONDecodeError, ValueError) as exc:
        LOG.error("Konfiguration kann nicht geladen werden: %s", exc)
        return 2

    timeout = float(config.get("request_timeout_seconds", 15))
    delay = float(config.get("request_delay_seconds", 1.2))
    client = GeckoTerminalClient(timeout=timeout, delay=delay, user_agent=str(config.get("user_agent", "CryptoScanner-v0.2-readonly")))
    interval = max(30, int(args.interval or config.get("poll_interval_seconds", 300)))
    LOG.info("Read-only Scanner gestartet. Netzwerke: %s. Intervall: %ss.", ", ".join(config["networks"]), interval)
    LOG.info("Es werden keine Wallets verbunden und keine Transaktionen ausgeführt.")

    if args.once:
        scan_once(config, client)
        return 0

    try:
        while True:
            started = time.monotonic()
            scan_once(config, client)
            elapsed = time.monotonic() - started
            time.sleep(max(1, interval - elapsed))
    except KeyboardInterrupt:
        print("\nBeendet.")
        return 0


if __name__ == "__main__":
    sys.exit(main())
