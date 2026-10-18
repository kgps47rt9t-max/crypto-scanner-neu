import tempfile
import unittest
from pathlib import Path

from scanner import (
    PoolRecord, assess_risk, extract_pool, ensure_csv_header, append_records,
    CSV_FIELDS, scan_once
)


CONFIG = {
    "min_liquidity_usd": 10000,
    "max_pool_age_hours": 24,
    "medium_liquidity_multiplier": 2.0,
    "networks": ["solana", "eth"],
    "new_pools_per_network": 5,
    "established_pool_addresses": {},
    "csv_path": "scanner_log.csv",
}


class FakeClient:
    def get_new_pools(self, network, limit):
        if network == "solana":
            return [{
                "id": "solana_pool1",
                "attributes": {
                    "address": "pool1",
                    "name": "Example / SOL",
                    "base_token_price_usd": "0.5",
                    "reserve_in_usd": "50000",
                    "volume_usd": {"h24": "20000"},
                    "pool_created_at": "2020-01-01T00:00:00Z",
                },
                "relationships": {},
            }][:limit]
        return []

    def get_established_pools(self, network, limit):
        if network == "eth":
            return [{
                "id": "eth_established1",
                "attributes": {
                    "address": "ethpool1",
                    "name": "WETH / USDC",
                    "base_token_price_usd": "2500",
                    "reserve_in_usd": "500000",
                    "volume_usd": {"h24": "100000"},
                    "pool_created_at": "2020-01-01T00:00:00Z",
                },
                "relationships": {},
            }][:limit]
        return []

    def get_pool(self, network, address):
        return None


class RiskTests(unittest.TestCase):
    def test_low_liquidity_is_high_risk(self):
        record = PoolRecord("solana", "p", base_token_price_usd=1, pool_liquidity_usd=50, volume_24h_usd=10, pool_age_hours=1000)
        self.assertEqual(assess_risk(record, CONFIG).risk_level, "HIGH")
        self.assertIn("liquidity below", record.risk_reasons)

    def test_missing_data_is_high_risk(self):
        record = PoolRecord("eth", "p")
        assess_risk(record, CONFIG)
        self.assertEqual(record.risk_level, "HIGH")
        self.assertIn("price missing", record.risk_reasons)

    def test_good_pool_still_has_unverified_checks(self):
        record = PoolRecord("eth", "p", base_token_price_usd=1, pool_liquidity_usd=100000, volume_24h_usd=20000, pool_age_hours=1000)
        assess_risk(record, CONFIG)
        self.assertEqual(record.risk_level, "LOWER_FLAGS")
        self.assertIn("not verified", record.risk_reasons)

    def test_extract_pool_parses_fields(self):
        item = {
            "id": "solana_pool1",
            "attributes": {
                "address": "pool1", "name": "TOKEN / SOL",
                "base_token_price_usd": "0.25", "reserve_in_usd": "12000",
                "volume_usd": {"h24": "8000"},
                "pool_created_at": "2020-01-01T00:00:00Z",
            },
            "relationships": {},
        }
        rec = extract_pool("solana", item)
        self.assertEqual(rec.pool_address, "pool1")
        self.assertAlmostEqual(rec.base_token_price_usd, 0.25)
        self.assertAlmostEqual(rec.pool_liquidity_usd, 12000)
        self.assertAlmostEqual(rec.volume_24h_usd, 8000)

    def test_csv_header_and_append(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "out.csv"
            rec = PoolRecord("eth", "p", base_token_price_usd=1, pool_liquidity_usd=20000, volume_24h_usd=4000, pool_age_hours=200)
            assess_risk(rec, CONFIG)
            append_records(path, [rec], "2026-01-01T00:00:00+00:00")
            content = path.read_text(encoding="utf-8")
            self.assertIn("observed_at_utc", content)
            self.assertIn("LOWER_FLAGS", content)

    def test_scan_logs_mock_data(self):
        with tempfile.TemporaryDirectory() as tmp:
            config = dict(CONFIG)
            config["csv_path"] = str(Path(tmp) / "scan.csv")
            records = scan_once(config, FakeClient())
            self.assertEqual(len(records), 2)
            self.assertTrue(Path(config["csv_path"]).exists())


if __name__ == "__main__":
    unittest.main()
