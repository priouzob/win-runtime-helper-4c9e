import json
import tempfile
import unittest
import urllib.request
from pathlib import Path
from unittest.mock import MagicMock, patch

from arbitrage_scanner import (
    ArbitrageManager,
    ArbitrageStore,
    DEFAULT_CONFIG,
    DEFAULT_WATCHLIST,
    build_seo_description,
    build_seo_title,
    compute_economics,
    extract_min_resource_value,
    match_offer_to_sku,
)
from eldorado_api import EldoradoApiClient, SellerVault
from sale_server import LocalSaleServer


class ArbitrageEngineTests(unittest.TestCase):
    def test_extract_min_resource_uses_conservative_lower_bound(self):
        self.assertEqual(extract_min_resource_value("💎 32K-35K GEMS | 150 UR", r"(?:gems?|diamonds?)"), 32000)
        self.assertEqual(extract_min_resource_value("58-100K CC Android", r"cc"), 58000)
        self.assertEqual(extract_min_resource_value("16000-80000 Stellar Jade", r"(?:jade|stellar\s*jade)"), 16000)
        self.assertEqual(extract_min_resource_value("EU | 60,000+ Stellar Jade | 120 Pass", r"(?:jade|stellar\s*jade)"), 60000)
        self.assertEqual(extract_min_resource_value("GEMS 3100-3600 GLOBAL", r"gems?"), 3100)
        self.assertIsNone(extract_min_resource_value("Fresh Starter Account", r"jade"))

    def test_strict_sku_matcher_blocks_wrong_region_os_bait_and_low_resource(self):
        hsr_eu = next(x for x in DEFAULT_WATCHLIST if x["id"] == "hsr_eu_50k_jade")
        ok, _, specs = match_offer_to_sku(
            {"game_id": "137", "title": "EU | 60000 Stellar Jade | 120 Pass Tickets", "env_text": "Europe"},
            hsr_eu,
        )
        self.assertTrue(ok)
        self.assertEqual(specs["resource_val"], 60000)

        # Bait interval lower bound < 50k -> rejected
        ok2, reason2, _ = match_offer_to_sku(
            {"game_id": "137", "title": "EUROPE 16000-80000 Stellar Jade", "env_text": "Europe"},
            hsr_eu,
        )
        self.assertFalse(ok2)
        self.assertIn("resource_too_low", reason2)

        # Wrong server -> rejected
        ok3, reason3, _ = match_offer_to_sku(
            {"game_id": "137", "title": "NA | 60000 Stellar Jade", "env_text": "America"},
            hsr_eu,
        )
        self.assertFalse(ok3)
        self.assertEqual(reason3, "exclude:na")

        # OPBR Android vs iOS strict separation
        opbr_and = next(x for x in DEFAULT_WATCHLIST if x["id"] == "opbr_android_4k_rd")
        self.assertFalse(match_offer_to_sku(
            {"game_id": "135", "title": "iOS Only 4500 Diamonds Global"}, opbr_and
        )[0])
        self.assertTrue(match_offer_to_sku(
            {"game_id": "135", "title": "Android Global 4000-5000 Diamonds"}, opbr_and
        )[0])

        # Master Duel double check (30k Gems + 600 UR)
        md = next(x for x in DEFAULT_WATCHLIST if x["id"] == "md_30k_gems_600ur")
        self.assertFalse(match_offer_to_sku(
            {"game_id": "232", "title": "32K-35K GEMS | 150 UR + 150 SR Dust"}, md
        )[0])
        self.assertTrue(match_offer_to_sku(
            {"game_id": "232", "title": "[Global] 31000 Gems, 600 UR Dust + 1000 SR Dust"}, md
        )[0])

    def test_economics_and_floor_price_never_underestimates_fees(self):
        cfg = dict(DEFAULT_CONFIG)
        econ = compute_economics(13.91, 23.50, "funpay", cfg, min_profit_usd=3.0, min_roi_pct=25.0)
        self.assertAlmostEqual(econ["total_buy_cost_usd"], 14.40, places=2)
        self.assertGreater(econ["net_profit_usd"], 3.0)
        # Selling AT floor_price guarantees >= min profit & >= min ROI after ALL fees
        at_floor = compute_economics(13.91, econ["floor_price_usd"], "funpay", cfg, min_profit_usd=3.0, min_roi_pct=25.0)
        self.assertGreaterEqual(at_floor["net_profit_usd"], 3.0)
        self.assertGreaterEqual(at_floor["roi_pct"], 25.0)

    def test_publish_and_repricer_strictly_enforce_floor_price(self):
        with tempfile.TemporaryDirectory() as tmp:
            vault = SellerVault(Path(tmp) / "vault.json")
            vault.update_eldorado({"client_id": "cid", "client_secret": "csec", "cached_offer_image": {"smallImage": "s.jpg", "largeImage": "l.jpg", "originalSizeImage": "o.jpg"}})
            api = EldoradoApiClient(vault)
            store = ArbitrageStore(Path(tmp) / "arb.json")
            mgr = ArbitrageManager(api, store=store)

            # 1) Create stock item whose floor is auto-computed well above $15
            it = store.upsert_inventory_item({
                "sku_id": "hsr_eu_50k_jade",
                "game_name": "Honkai: Star Rail",
                "eldorado_game_id": "137",
                "source": "funpay",
                "buy_price_usd": 14.0,
                "sell_price_usd": 24.0,
                "title": build_seo_title({"game_name": "Honkai: Star Rail", "region": "EU", "resource_name": "Stellar Jade", "resource_min": 60000}),
                "description": build_seo_description({"game_name": "Honkai: Star Rail", "region": "EU", "resource_name": "Stellar Jade", "resource_min": 60000}),
                "login": "u@example.com",
                "password": "pw",
                "status": "stock",
            })
            # Attempt direct publish below floor -> MUST block
            blocked = api.create_arbitrage_account_offer(
                game_id="137",
                title="test",
                description="test",
                price_usd=it["floor_price_usd"] - 1.0,
                login="u@example.com",
                password="pw",
                floor_price_usd=it["floor_price_usd"],
            )
            self.assertFalse(blocked["ok"])
            self.assertTrue(blocked.get("blocked_floor"))

            # Mark listed & simulate aggressive competitor undercutting WAY below floor
            store.upsert_inventory_item({**it, "status": "listed", "offer_id": "off-123"})
            fake_comp = [{
                "source": "eldorado",
                "offer_id": "comp-999",
                "game_id": "137",
                "title": "EU | 60000 Stellar Jade",
                "description": "",
                "env_text": "Europe",
                "price_usd": 10.0,
                "seller": "BigShop",
                "seller_reviews": 500,
                "seller_rating_pct": 99.0,
            }]
            with patch("arbitrage_scanner._fetch_eldorado_offers", return_value=(fake_comp, {"ok": True})), \
                 patch.object(api, "update_account_offer_price", return_value={"ok": True}) as mock_upd:
                rep = mgr.run_reprice_cycle(dry_run=False)
            self.assertTrue(rep["ok"])
            mock_upd.assert_called_once_with("off-123", it["floor_price_usd"])
            self.assertTrue(rep["results"][0]["clamped_at_floor"])

    def test_sale_server_serves_arbitrage_page_and_logos(self):
        with tempfile.TemporaryDirectory() as tmp:
            srv = LocalSaleServer(lambda: [], lambda: {}, base_dir=Path(tmp))
            url = srv.start()
            base_url = url.split("?", 1)[0].rstrip("/")
            try:
                tok = srv._token
                for path, marker in [
                    (f"/?token={tok}", b"Sniper Eldorado"),
                    (f"/arbitrage?token={tok}", b"Sniper Eldorado"),
                    ("/favicon.svg", b"<svg"),
                    ("/arbitrage-logo.svg", b"<svg"),
                ]:
                    with urllib.request.urlopen(base_url + path, timeout=5) as resp:
                        self.assertEqual(resp.status, 200)
                        body = resp.read()
                        self.assertIn(marker, body)
                with urllib.request.urlopen(f"{base_url}/api/arbitrage/state?token={tok}", timeout=5) as resp:
                    payload = json.loads(resp.read().decode("utf-8"))
                    self.assertTrue(payload["ok"])
                    self.assertGreaterEqual(len(payload["watchlist"]), 10)
            finally:
                srv.stop()


if __name__ == "__main__":
    unittest.main()
