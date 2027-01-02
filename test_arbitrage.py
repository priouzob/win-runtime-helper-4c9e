import json
import tempfile
import unittest
import urllib.error
import urllib.request
from pathlib import Path
from unittest.mock import MagicMock, patch

from arbitrage_scanner import (
    ArbitrageManager,
    ArbitrageStore,
    DEFAULT_CONFIG,
    DEFAULT_WATCHLIST,
    _fetch_eldorado_offers,
    _is_combo_bundle_offer,
    _pick_benchmark_price,
    build_market_search_queries,
    build_seo_description,
    build_seo_title,
    compute_economics,
    extract_min_resource_value,
    match_offer_to_sku,
    parse_chess_offer_intel,
    pick_tier_benchmark,
    score_deal_opportunity,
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
                        if path.startswith("/arbitrage?token="):
                            self.assertIn(b"window.__SALE_TOKEN__", body)
                            self.assertIn(b"sale_ui_token=", resp.headers.get("Set-Cookie", "").encode("utf-8"))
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

    def test_word_boundary_exclude_fixes_monthly_more_between_and_arena_false_rejects(self):
        hsr_eu = next(x for x in DEFAULT_WATCHLIST if x["id"] == "hsr_eu_50k_jade")
        # 'Monthly Pass', '+ more', 'Arena' must NOT trigger 'mo' or 'na' exclusions
        ok1, r1, _ = match_offer_to_sku(
            {"game_id": "137", "title": "EU | 60000 Stellar Jade | Monthly Pass + more", "env_text": "Europe"},
            hsr_eu,
        )
        self.assertTrue(ok1, msg=r1)
        ok2, r2, _ = match_offer_to_sku(
            {"game_id": "137", "title": "EU | 55000 Stellar Jade | Arena ready", "env_text": "Europe"},
            hsr_eu,
        )
        self.assertTrue(ok2, msg=r2)
        # Real 'MO' or 'NA' region tokens MUST still be blocked
        self.assertFalse(match_offer_to_sku({"game_id": "137", "title": "MO 60000 Stellar Jade"}, hsr_eu)[0])
        self.assertFalse(match_offer_to_sku({"game_id": "137", "title": "NA|60000 Stellar Jade"}, hsr_eu)[0])
        zzz_eu = next(x for x in DEFAULT_WATCHLIST if x["id"] == "zzz_eu_25k_poly")
        self.assertTrue(match_offer_to_sku({"game_id": "194", "title": "EU 30000 Polychrome between two banners", "env_text": "Europe"}, zzz_eu)[0])
        self.assertFalse(match_offer_to_sku({"game_id": "194", "title": "TW 30000 Polychrome"}, zzz_eu)[0])

    def test_dismissed_keys_prune_stale_and_price_drop_delta(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = ArbitrageStore(Path(tmp) / "arb.json")
            a1 = {"id": "a1", "dedup_key": "hsr_eu:funpay:999:14.00", "ts": "2026-12-30T01:00:00Z"}
            store.save_scan_results({}, [a1], {}, 50)
            self.assertTrue(store.dismiss_alert("a1"))
            # Same offer & price must stay hidden on next scan
            self.assertEqual(store.save_scan_results({}, [{**a1, "id": "a1b"}], {}, 60), 0)
            self.assertEqual(len(store.snapshot()["alerts"]), 0)

            # New offer a2, then drops price -> tracked with negative price_delta_usd, old becomes stale and pruned
            a2 = {"id": "a2", "dedup_key": "hsr_eu:funpay:777:15.00", "ts": "2026-12-30T01:05:00Z"}
            store.save_scan_results({}, [a2], {}, 60)
            a2_drop = {"id": "a3", "dedup_key": "hsr_eu:funpay:777:12.50", "ts": "2026-12-30T01:10:00Z"}
            store.save_scan_results({}, [a2_drop], {}, 60)
            al_map = {a["id"]: a for a in store.snapshot()["alerts"]}
            self.assertEqual(al_map["a3"]["price_delta_usd"], -2.5)
            self.assertEqual(al_map["a3"]["prev_price_usd"], 15.0)
            self.assertFalse(al_map["a2"]["is_live"])
            removed = store.prune_stale_alerts()
            self.assertEqual(removed, 1)
            self.assertEqual([a["id"] for a in store.snapshot()["alerts"]], ["a3"])

    def test_fetch_eldorado_offers_paginates_and_deduplicates(self):
        def _fake_get(url, params=None, headers=None, timeout=None):
            pg = int((params or {}).get("pageIndex", 1))
            resp = MagicMock()
            resp.status_code = 200
            if pg == 1:
                rows = [
                    {"offer": {"id": "o1", "gameId": "137", "offerTitle": "EU 60k Jade", "pricePerUnitInUSD": {"amount": 10.0}}, "user": {"username": "s1"}, "userOrderInfo": {"positiveCount": 100}},
                    {"offer": {"id": "o2", "gameId": "137", "offerTitle": "EU 60k Jade", "pricePerUnitInUSD": {"amount": 12.0}}, "user": {"username": "s2"}, "userOrderInfo": {"positiveCount": 100}},
                ]
            else:
                rows = [
                    {"offer": {"id": "o2", "gameId": "137", "offerTitle": "EU 60k Jade", "pricePerUnitInUSD": {"amount": 12.0}}, "user": {"username": "s2"}, "userOrderInfo": {"positiveCount": 100}},
                    {"offer": {"id": "o3", "gameId": "137", "offerTitle": "EU 60k Jade", "pricePerUnitInUSD": {"amount": 15.0}}, "user": {"username": "s3"}, "userOrderInfo": {"positiveCount": 100}},
                ]
            resp.json.return_value = {"recordCount": 120, "results": rows}
            return resp

        with patch("arbitrage_scanner.requests.get", side_effect=_fake_get):
            out, meta = _fetch_eldorado_offers("137", "50000", page_size=50, max_pages=2)
        self.assertTrue(meta["ok"])
        self.assertEqual(meta["pages_fetched"], 2)
        self.assertEqual([x["offer_id"] for x in out], ["o1", "o2", "o3"])

    def test_store_auto_backfills_verified_g2g_slugs_and_reprice_skips_combos(self):
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / "arb.json"
            p.write_text(json.dumps({
                "watchlist": [{"id": "hsr_eu_50k_jade", "enabled": True, "g2g_seo_term": "", "eldorado_game_id": "137", "must_include_any": ["jade"], "resource_regex": r"(?:stellar\s*)?jade", "resource_min": 50000, "region": "EU"}],
            }), encoding="utf-8")
            store = ArbitrageStore(p)
            self.assertEqual(store.snapshot()["watchlist"][0]["g2g_seo_term"], "honkai-star-rail-accounts")

            # Repricer skips combo bundle competitor for pure item & flags upward margin capture
            it = store.upsert_inventory_item({
                "sku_id": "hsr_eu_50k_jade",
                "game_name": "Honkai: Star Rail",
                "eldorado_game_id": "137",
                "source": "funpay",
                "buy_price_usd": 12.0,
                "sell_price_usd": 20.0,
                "title": "Honkai: Star Rail | EU | 60K+ Stellar Jade | Full Email Access",
                "status": "listed",
                "offer_id": "mine-1",
            })
            fake_rows = [
                {"source": "eldorado", "offer_id": "combo-1", "game_id": "137", "title": "EU | 60000 Stellar Jade | Sparxie + Dazzled", "description": "", "env_text": "Europe", "price_usd": 15.0, "seller": "S1", "seller_reviews": 200, "seller_rating_pct": 99.0},
                {"source": "eldorado", "offer_id": "pure-1", "game_id": "137", "title": "EU | 60000 Stellar Jade | 120 Pass", "description": "", "env_text": "Europe", "price_usd": 25.0, "seller": "S2", "seller_reviews": 200, "seller_rating_pct": 99.0},
            ]
            mgr = ArbitrageManager(MagicMock(), store=store)
            with patch("arbitrage_scanner._fetch_eldorado_offers", return_value=(fake_rows, {"ok": True})):
                rep = mgr.run_reprice_cycle(dry_run=True)
            self.assertEqual(rep["results"][0]["lowest_competitor"], 25.0)
            self.assertEqual(rep["results"][0]["new_price"], 24.95)
            self.assertEqual(rep["results"][0]["direction"], "up")

    def test_sniper_page_without_token_shows_french_session_help(self):
        with tempfile.TemporaryDirectory() as tmp:
            srv = LocalSaleServer(lambda: [], lambda: {}, base_dir=Path(tmp))
            url = srv.start()
            base_url = url.split("?", 1)[0].rstrip("/")
            try:
                req = urllib.request.Request(base_url + "/arbitrage", headers={"Accept": "text/html"})
                try:
                    urllib.request.urlopen(req, timeout=5)
                    self.fail("Unauthorized HTML page should return 401")
                except urllib.error.HTTPError as exc:
                    self.assertEqual(exc.code, 401)
                    body = exc.read()
                    self.assertIn(b"Sniper Eldorado inaccessible", body)
                    self.assertNotIn(b'{"ok": false, "error": "Unauthorized"}', body)
                with urllib.request.urlopen(f"{base_url}/?token={srv._token}", timeout=5) as primed:
                    cookie = primed.headers.get("Set-Cookie", "").split(";", 1)[0]
                follow = urllib.request.Request(base_url + "/arbitrage", headers={"Cookie": cookie, "Accept": "text/html"})
                with urllib.request.urlopen(follow, timeout=5) as resp:
                    self.assertEqual(resp.status, 200)
                    self.assertIn(b"Sniper Eldorado", resp.read())
            finally:
                srv.stop()

    def test_sale_token_and_port_survive_restart(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            srv1 = LocalSaleServer(lambda: [], lambda: {}, base_dir=base)
            url1 = srv1.start()
            tok1, port1 = srv1._token, srv1._port
            srv1.stop()
            srv2 = LocalSaleServer(lambda: [], lambda: {}, base_dir=base)
            url2 = srv2.start()
            try:
                self.assertEqual(srv2._token, tok1)
                self.assertIn(f"token={tok1}", url2)
                reopen = url1.replace("/?", "/arbitrage?") if srv2._port == port1 else url2.replace("/?", "/arbitrage?")
                with urllib.request.urlopen(reopen, timeout=5) as resp:
                    self.assertEqual(resp.status, 200)
            finally:
                srv2.stop()

    def test_search_queries_cover_k_notation_and_tier_benchmark(self):
        hsr = next(x for x in DEFAULT_WATCHLIST if x["id"] == "hsr_eu_50k_jade")
        queries = build_market_search_queries(hsr)
        self.assertIn("50000", queries)
        self.assertTrue(any(q.lower() == "50k" for q in queries))
        pool = [
            {"offer_id": "a", "price_usd": 18.0, "specs": {"resource_val": 52000}},
            {"offer_id": "b", "price_usd": 19.5, "specs": {"resource_val": 54000}},
            {"offer_id": "c", "price_usd": 21.0, "specs": {"resource_val": 56000}},
            {"offer_id": "whale", "price_usd": 40.0, "specs": {"resource_val": 120000}},
        ]
        price, tier = pick_tier_benchmark(pool, {"offer_id": "buy", "specs": {"resource_val": 53000}}, 30.0, "p25_safe")
        self.assertEqual(len(tier), 3)
        self.assertLess(price, 22.0)
        ranked = score_deal_opportunity(
            {"source": "funpay", "price_usd": 12.0, "instant": True, "seller_reviews": 120, "seller_rating_pct": 99.0, "is_bundle": False},
            {"net_profit_usd": 5.5, "roi_pct": 32.0},
            tier,
            [{"source": "funpay", "price_usd": 12.0}, {"source": "funpay", "price_usd": 18.0}],
        )
        self.assertGreaterEqual(ranked["opportunity_score"], 50)
        self.assertGreater(ranked["expected_profit_usd"], 0)

    def test_chess_intel_keeps_only_fee_positive_flips(self):
        cheap = {
            "offer_id": "c1", "title": "2100+ Blitz Full Email Access", "price_usd": 1.10,
            "instant": True, "seller": "CheapBlitz", "seller_reviews": 80, "seller_rating_pct": 99.0,
            "url": "https://example.test/c1",
        }
        market = [
            cheap,
            {"offer_id": "m1", "title": "2120 Blitz Full Access", "price_usd": 4.80, "instant": True, "seller": "A", "seller_reviews": 90, "seller_rating_pct": 99.0, "url": "u1"},
            {"offer_id": "m2", "title": "2150 Blitz Full Access", "price_usd": 5.10, "instant": True, "seller": "B", "seller_reviews": 90, "seller_rating_pct": 99.0, "url": "u2"},
            {"offer_id": "m3", "title": "2180 Blitz Full Access", "price_usd": 5.40, "instant": True, "seller": "C", "seller_reviews": 90, "seller_rating_pct": 99.0, "url": "u3"},
            {"offer_id": "thin", "title": "2110 Blitz Full Access", "price_usd": 4.40, "instant": True, "seller": "Thin", "seller_reviews": 90, "seller_rating_pct": 99.0, "url": "u4"},
        ]
        with tempfile.TemporaryDirectory() as tmp:
            store = ArbitrageStore(Path(tmp) / "arb.json")
            mgr = ArbitrageManager(MagicMock(), store=store)
            with patch("arbitrage_scanner._fetch_chess_market_offers", return_value=(market, {"ok": True, "total_records": 5})):
                intel = mgr.run_chess_intel_scan()
        deals = intel.get("deals") or []
        ids_prices = {d["ask_usd"] for d in deals}
        self.assertIn(1.10, ids_prices)
        self.assertNotIn(4.40, ids_prices)
        self.assertTrue(all(d["net_profit_usd"] >= 0.75 for d in deals))

    def test_benchmark_p25_safe_caps_at_second_cheapest_competitor(self):
        # Prevents deep pages ($28-$40) from hiding a real 2nd competitor at $13.52
        prices = [10.88, 13.52, 27.99, 29.99, 30.64, 30.99, 36.00, 37.21, 38.91]
        self.assertEqual(_pick_benchmark_price(prices, "p25_safe"), 13.52)
        self.assertEqual(_pick_benchmark_price(prices, "lowest_safe"), 10.88)
        self.assertEqual(_pick_benchmark_price(prices, "median_safe"), 30.64)


if __name__ == "__main__":
    unittest.main()
