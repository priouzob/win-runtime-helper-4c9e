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
    _is_combo_bundle_offer,
    build_seo_description,
    build_seo_title,
    compute_economics,
    extract_min_resource_value,
    match_offer_to_sku,
    parse_chess_offer_intel,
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
                    self.assertIn("server_now", payload)
                    self.assertIn("chess_intel", payload)
            finally:
                srv.stop()

    def test_combo_bundle_filter_blocks_limited_character_and_light_cone(self):
        self.assertTrue(_is_combo_bundle_offer("EU | 50K+ Stellar Jade | Sparxie + Dazzled by a Flowery World"))
        self.assertTrue(_is_combo_bundle_offer("Asia | 60k Jade + Firefly E2 + Signature Light Cone"))
        self.assertFalse(_is_combo_bundle_offer("EU | 60000 Stellar Jade | 120 Pass Tickets | Full Access"))
        self.assertFalse(_is_combo_bundle_offer("America | AR 50 | 60000+ Stellar Jade | Immediate Delivery"))

    def test_parse_chess_offer_intel_handles_years_ranges_services_and_fresh(self):
        # Year tokens must NOT turn OG accounts into 2000+ ELO
        og = parse_chess_offer_intel({"title": "OG 2021 Chess.com Account | Full Email Access", "price_usd": 1.0, "instant": True})
        self.assertEqual(og["bracket"], "OG / Ancien")
        self.assertEqual(og["canonical_elo"], 0)
        self.assertEqual(og["og_year"], 2021)

        og26 = parse_chess_offer_intel({"title": "2026 Created Account | Full Access", "price_usd": 0.49, "instant": True})
        self.assertEqual(og26["bracket"], "OG / Ancien")
        self.assertLess(og26["canonical_elo"], 1200)

        # Custom/service offers excluded
        svc = parse_chess_offer_intel({"title": "Chess.com Custom Elo Account - Lichess & Blitz", "price_usd": 0.05})
        self.assertEqual(svc["kind"], "service")

        # Diamond separated from rated brackets
        dia = parse_chess_offer_intel({"title": "Diamond Membership 1 Year + 2100 Blitz", "price_usd": 8.0})
        self.assertEqual(dia["bracket"], "Diamond / Premium")

        # Range bait conservatively uses lower bound
        rng = parse_chess_offer_intel({"title": "Chess.com 1500 - 2000 Elo Blitz Full Access", "price_usd": 0.99})
        self.assertTrue(rng["is_range_bait"])
        self.assertEqual(rng["canonical_elo"], 1500)
        self.assertEqual(rng["bracket"], "1300–1799")

        # Multi-mode prioritizes Blitz
        rated = parse_chess_offer_intel({"title": "2100+ Blitz • 2000 Rapid | Full Email Access", "price_usd": 4.99, "instant": True})
        self.assertEqual(rated["bracket"], "2100–2199")
        self.assertEqual(rated["mode"], "Blitz")
        self.assertEqual(rated["canonical_elo"], 2100)
        self.assertTrue(rated["has_email"])
        self.assertTrue(rated["is_instant"])

        # Fresh 800 vs Fresh 1500
        f800 = parse_chess_offer_intel({"title": "Chess.com 800 ELO Fresh Account • All Modes 800", "price_usd": 0.05})
        f1500 = parse_chess_offer_intel({"title": "Chess.com 1500 ELO Fresh Account • All Modes 1500", "price_usd": 0.10})
        self.assertEqual(f800["bracket"], "Fresh 800")
        self.assertEqual(f1500["bracket"], "Fresh 1500")

    def test_alert_freshness_lifecycle_tracks_live_seen_count_and_stale(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = ArbitrageStore(Path(tmp) / "arb.json")
            a1 = {"id": "a1", "dedup_key": "k1", "ts": "2026-12-30T01:00:00Z", "ref_eldorado_title": "Pure 60k"}
            a2 = {"id": "a2", "dedup_key": "k2", "ts": "2026-12-30T01:00:00Z", "ref_eldorado_title": "Pure NA"}

            added1 = store.save_scan_results({}, [a1, a2], {}, 100)
            self.assertEqual(added1, 2)
            alerts = {a["id"]: a for a in store.snapshot()["alerts"]}
            self.assertTrue(alerts["a1"]["is_live"])
            self.assertEqual(alerts["a1"]["seen_count"], 1)

            # Second scan: only a1 remains live, a2 disappears
            added2 = store.save_scan_results({}, [{**a1, "ref_eldorado_title": "Pure 60k v2"}], {}, 120)
            self.assertEqual(added2, 0)
            ordered = store.snapshot()["alerts"]
            self.assertEqual(ordered[0]["id"], "a1")
            self.assertTrue(ordered[0]["is_live"])
            self.assertEqual(ordered[0]["seen_count"], 2)
            self.assertEqual(ordered[0]["first_seen_at"], "2026-12-30T01:00:00Z")
            self.assertEqual(ordered[0]["ref_eldorado_title"], "Pure 60k v2")
            self.assertFalse(ordered[1]["is_live"])
            self.assertEqual(ordered[1]["id"], "a2")
            self.assertEqual(ordered[1]["seen_count"], 1)


if __name__ == "__main__":
    unittest.main()
