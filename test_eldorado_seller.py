# Chess Assistant Pro - test_eldorado_seller.py
import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

import requests

from autopilot import TIME_CONTROL_META, build_inspect_lobby_js
from eldorado_seller import (
    EldoradoApiClient,
    LocalSaleServer,
    SellerVault,
    _extract_verification_code,
    generate_offer_draft,
)


class SellerVaultAndDraftTests(unittest.TestCase):
    def test_vault_saves_and_reloads_account_and_eldorado_config(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            vpath = Path(tmp) / "seller_vault.json"
            vault = SellerVault(vpath)
            vault.update_eldorado({"client_id": "cid_123", "client_secret": "sec_abc", "default_price": 24.5})
            vault.save_account("acc_12", {
                "username": "SampleUser",
                "chess_email": "calm@example.com",
                "chess_password": "pw1",
                "mail_password": "pw2",
                "price": 29.99,
            })

            reloaded = SellerVault(vpath)
            snap = reloaded.snapshot()
            self.assertEqual(snap["eldorado"]["client_id"], "cid_123")
            self.assertEqual(snap["eldorado"]["default_price"], 24.5)
            acc = reloaded.get_account("acc_12")
            self.assertEqual(acc["chess_email"], "calm@example.com")
            self.assertEqual(acc["chess_password"], "pw1")
            self.assertEqual(acc["mail_password"], "pw2")
            self.assertEqual(acc["price"], 29.99)

    def test_generate_offer_draft_uses_best_rating_and_credentials(self) -> None:
        draft = generate_offer_draft(
            profile={"id": "acc_12", "label": "Compte #12", "username": "SampleUser"},
            badge={
                "banned": False,
                "modes": [
                    {"code": "B", "label": "Blitz", "rating": 2058},
                    {"code": "Bu", "label": "Bullet", "rating": 1880},
                    {"code": "R", "label": "Rapide", "rating": 1915},
                ],
            },
            vault_acc={
                "chess_email": "calm@proton.me",
                "chess_password": "chess_pw",
                "mail_password": "mail_pw",
                "price": 34.0,
            },
            el_defaults={"currency": "USD"},
        )
        self.assertEqual(draft["best_elo"], 2058)
        self.assertEqual(draft["best_mode"], "Blitz")
        self.assertRegex(
            draft["title"],
            r"^Chess\.com 2000\+ Blitz · Rapid 2000\+ · (?:Full Email Access|Clean History · No Bans|Full Ownership)$",
        )
        self.assertNotIn("Instant Delivery", draft["title"])
        self.assertIn("2050–2100 Blitz Elo", draft["description"])
        self.assertIn("🏆 Blitz rating: 2058 Elo", draft["description"])
        self.assertIn("🏆 Bullet rating: 1880 Elo", draft["description"])
        self.assertIn("🏆 Rapid rating: 1915 Elo", draft["description"])
        self.assertLess(draft["description"].index("🏆 Blitz rating:"), draft["description"].index("🏆 Rapid rating:"))
        self.assertLess(draft["description"].index("🏆 Rapid rating:"), draft["description"].index("🏆 Bullet rating:"))
        self.assertNotIn("SampleUser", draft["description"])
        self.assertNotIn("initialize at the listed Elo", draft["description"])

        # Blitz-only badge keeps round Blitz 2000+ and Rapid 2000+ in concise title and real Unrated in bio
        draft_2040 = generate_offer_draft(
            profile={"id": "acc_13", "label": "Compte #13", "username": "BlitzOnlyUser"},
            badge={"banned": False, "modes": [{"code": "B", "label": "Blitz", "rating": 2040}]},
            vault_acc={"chess_email": "b2040@outlook.com", "chess_password": "pw", "mail_password": "mpw"},
            el_defaults={},
        )
        self.assertRegex(
            draft_2040["title"],
            r"^Chess\.com 2000\+ Blitz · Rapid 2000\+ · (?:Full Email Access|Clean History · No Bans|Full Ownership)$",
        )
        self.assertNotIn("Instant Delivery", draft_2040["title"])
        self.assertIn("🏆 Bullet rating: Unrated", draft_2040["description"])
        self.assertIn("🏆 Rapid rating: Unrated", draft_2040["description"])
        self.assertNotIn("0 game", draft["description"].lower())
        self.assertNotIn("zero game", draft["description"].lower())
        self.assertNotIn("**", draft["description"])
        self.assertIn("calm@proton.me", draft["delivery_block"])
        self.assertIn("chess_pw", draft["delivery_block"])
        self.assertIn("mail_pw", draft["delivery_block"])
        self.assertEqual(draft["chess_login"], "calm@proton.me")
        self.assertEqual(draft["original_email"], "Yes")
        self.assertEqual(draft["mail_provider_url"], "https://mail.proton.me/")
        self.assertEqual(draft["additional_info"], "https://mail.proton.me/")
        self.assertEqual(draft["price"], 34.0)


class EldoradoApiTests(unittest.TestCase):
    def test_oauth_token_exchange_and_cache(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            vault = SellerVault(Path(tmp) / "seller_vault.json")
            api = EldoradoApiClient(vault)
            mock_resp = MagicMock()
            mock_resp.ok = True
            mock_resp.json.return_value = {
                "accessToken": "jwt_tok_999",
                "expiresIn": 900,
                "tokenType": "Bearer",
            }
            with patch("eldorado_seller.requests.post", return_value=mock_resp) as post_mock:
                res = api.request_token("my_cid", "my_sec")
                self.assertTrue(res["ok"])
                self.assertEqual(res["expires_in"], 900)
                tok, err = api.ensure_valid_token()
                self.assertEqual(tok, "jwt_tok_999")
                self.assertEqual(err, "")
                self.assertEqual(post_mock.call_count, 1)

    def test_create_account_offer_sends_official_dto_and_cached_image(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            vault = SellerVault(Path(tmp) / "seller_vault.json")
            vault.update_eldorado({
                "client_id": "cid",
                "client_secret": "sec",
                "access_token": "jwt_tok",
                "token_expires_at": 9999999999.0,
                "cached_offer_image": {
                    "smallImage": "small.jpg",
                    "largeImage": "large.jpg",
                    "originalSizeImage": "orig.jpg",
                },
            })
            api = EldoradoApiClient(vault)
            mock_resp = MagicMock()
            mock_resp.ok = True
            mock_resp.status_code = 201
            mock_resp.json.return_value = {"id": "offer-uuid-1"}
            with patch("eldorado_seller.requests.request", return_value=mock_resp) as req_mock:
                res = api.create_account_offer({
                    "title": "Chess.com 2000 Blitz",
                    "description": "Clean account",
                    "price": 25.0,
                    "currency": "USD",
                    "delivery_type": "instant",
                    "original_email": "Yes",
                    "chess_login": "SampleUser",
                    "chess_password": "pw1",
                    "chess_email": "calm@gmail.com",
                    "mail_password": "pw2",
                    "mail_provider_url": "https://mail.google.com",
                })
                self.assertTrue(res["ok"])
                _, kwargs = req_mock.call_args
                self.assertEqual(kwargs["headers"]["swagger"], "Swager request")
                body = kwargs["json"]
                self.assertEqual(body["augmentedGame"]["gameId"], "547")
                self.assertEqual(body["augmentedGame"]["category"], "Account")
                self.assertEqual(body["details"]["mainOfferImage"]["largeImage"], "large.jpg")
                self.assertEqual(body["accountDeliveryDetails"][0]["accountDetails"]["accountLogin"], "SampleUser")


class LocalSaleServerTests(unittest.TestCase):
    def test_server_requires_token_and_saves_account(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "assets").mkdir(parents=True)
            (root / "assets" / "offer_logo.jpg").write_bytes(b"fakejpg")
            srv = LocalSaleServer(
                get_profiles_fn=lambda: [{"id": "acc_1", "label": "Compte #1", "username": "SampleUser"}],
                get_badges_fn=lambda: {"sampleuser": {"banned": False, "modes": [{"code": "B", "label": "Blitz", "rating": 2006}]}},
                base_dir=root,
            )
            url = srv.start()
            try:
                base, q = url.split("?", 1)
                unauth = requests.get(f"{base}api/state", timeout=3)
                self.assertEqual(unauth.status_code, 401)

                st = requests.get(f"{base}api/state?{q}", timeout=3)
                self.assertEqual(st.status_code, 200)
                data = st.json()
                self.assertEqual(len(data["accounts"]), 1)
                self.assertEqual(data["accounts"][0]["best_elo"], 2006)

                save_r = requests.post(
                    f"{base}api/account/save?{q}",
                    json={"profile_id": "acc_1", "chess_email": "c@x.com", "chess_password": "p1"},
                    timeout=3,
                )
                self.assertEqual(save_r.status_code, 200)
                self.assertEqual(srv.vault.get_account("acc_1")["chess_email"], "c@x.com")

                # When pending Chrome publish redirects off /sell/offer/Account/547, status auto-promotes to listed
                srv._pending_publish_pid = "acc_1"
                with patch.object(srv.browser, "inspect_status", return_value={
                    "connected": True, "logged_in": True, "url": "https://www.eldorado.gg/dashboard/offers"
                }):
                    st2 = requests.get(f"{base}api/state?{q}", timeout=3).json()
                self.assertEqual(st2["accounts"][0]["status"], "listed")
                self.assertEqual(srv.vault.get_account("acc_1")["status"], "listed")
            finally:
                srv.stop()


class AppAndLobbyRegressionTests(unittest.TestCase):
    def test_time_control_meta_is_imported_in_app_and_play_priority_ordered(self) -> None:
        import app as app_mod

        self.assertIs(app_mod.TIME_CONTROL_META, TIME_CONTROL_META)
        js = build_inspect_lobby_js("3 min", ["3 min", "3"])
        self.assertIn("playSelectorGroups", js)
        self.assertEqual(_extract_verification_code("Your Proton verification code is 492817."), "492817")
        self.assertEqual(_extract_verification_code("Use OTP: 731045 to confirm."), "731045")

    def test_automator_lock_is_reentrant_so_nested_open_never_deadlocks(self) -> None:
        from eldorado_seller import EldoradoBrowserAutomator

        with tempfile.TemporaryDirectory() as tmp:
            vault = SellerVault(Path(tmp) / "seller_vault.json")
            auto = EldoradoBrowserAutomator(vault, base_dir=Path(tmp))
            acquired = auto._lock.acquire(timeout=0.5)
            self.assertTrue(acquired)
            try:
                nested = auto._lock.acquire(timeout=0.5)
                self.assertTrue(nested)
                auto._lock.release()
            finally:
                auto._lock.release()

    def test_remote_stream_verify_live_requires_status_json_payload(self) -> None:
        from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
        import threading
        from remote_stream import RemoteStreamServer

        srv_body = [b"<html>No tunnel here</html>"]

        class _H(BaseHTTPRequestHandler):
            def log_message(self, *_args):
                return

            def do_GET(self):
                self.send_response(200)
                self.end_headers()
                self.wfile.write(srv_body[0])

        httpd = ThreadingHTTPServer(("127.0.0.1", 0), _H)
        port = httpd.server_address[1]
        threading.Thread(target=httpd.serve_forever, daemon=True).start()
        try:
            rs = RemoteStreamServer(lambda: {"state": {}}, lambda: [])
            rs._running = True
            rs._token = "tok123"
            self.assertFalse(rs._verify_live(f"http://127.0.0.1:{port}", attempts=1, delay_sec=0.0))
            srv_body[0] = b'{"state": {"status": "ok"}}'
            self.assertTrue(rs._verify_live(f"http://127.0.0.1:{port}", attempts=1, delay_sec=0.0))
        finally:
            httpd.shutdown()
            httpd.server_close()

    def test_updater_version_parsing_and_protected_paths(self) -> None:
        import hashlib
        import updater
        from updater import _is_protected_relpath, is_access_unlocked, parse_version, unlock_access, verify_access_code

        self.assertGreater(parse_version("1.2.0"), parse_version("1.1.9"))
        self.assertEqual(parse_version("v1.0.0"), (1, 0, 0))
        self.assertTrue(_is_protected_relpath(("settings.json",)))
        self.assertTrue(_is_protected_relpath(("seller_vault.json",)))
        self.assertTrue(_is_protected_relpath((".access_unlocked",)))
        self.assertTrue(_is_protected_relpath(("browser_profiles", "acc_1", "Cookies")))
        self.assertTrue(_is_protected_relpath(("bin", "stockfish.exe")))
        self.assertFalse(_is_protected_relpath(("app.py",)))
        self.assertFalse(_is_protected_relpath(("ui", "index.html")))
        demo_hash = hashlib.sha256((updater._ACCESS_SALT + "TEST-CODE").encode("utf-8")).hexdigest()
        with patch.object(updater, "_ACCESS_HASH", demo_hash):
            self.assertFalse(verify_access_code("wrong-code"))
            self.assertTrue(verify_access_code("test-code"))
            with tempfile.TemporaryDirectory() as tmp:
                tpath = Path(tmp)
                self.assertFalse(is_access_unlocked(tpath))
                self.assertFalse(unlock_access(tpath, "nope"))
                self.assertTrue(unlock_access(tpath, "TEST-CODE"))
                self.assertTrue(is_access_unlocked(tpath))

    def test_remove_active_offer_matches_secret_details_and_skips_sold(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            vault = SellerVault(Path(tmp) / "v.json")
            vault.update_eldorado({
                "client_id": "cid",
                "client_secret": "sec",
                "access_token": "tok",
                "token_expires_at": 9999999999.0,
                "cached_offer_image": {"smallImage": "s.png", "largeImage": "l.png", "originalSizeImage": "o.png"},
            })
            api = EldoradoApiClient(vault)

            # Never touch sold accounts
            r_sold = api.remove_active_offer_for_account({"status": "sold", "chess_email": "buyer@example.com"})
            self.assertEqual(r_sold.get("skipped"), "sold")

            # Match exact secret-details login and DELETE
            def _fake_call(method, path, payload=None, params=None):
                if method == "GET" and path == "/api/v1/account-management/me/offers":
                    return {"ok": True, "data": {"results": [
                        {"id": "off-other", "offerState": "Active"},
                        {"id": "off-ban", "offerState": "Active"},
                    ]}}
                if method == "GET" and path == "/api/v1/account-management/me/offers/off-other/secret-details":
                    return {"ok": True, "data": [{"structuredDetails": {"accountDetails": {"accountLogin": "safe@example.com"}, "emailDetails": {"emailLogin": "safe@example.com"}}}]}
                if method == "GET" and path == "/api/v1/account-management/me/offers/off-ban/secret-details":
                    return {"ok": True, "data": [{"structuredDetails": {"accountDetails": {"accountLogin": "ban@example.com"}, "emailDetails": {"emailLogin": "ban@example.com"}}}]}
                if method == "DELETE" and path == "/api/v1/account-management/me/offers/off-ban":
                    return {"ok": True}
                raise AssertionError(f"Unexpected call: {method} {path}")

            with patch.object(api, "call_api", side_effect=_fake_call):
                res = api.remove_active_offer_for_account({"status": "listed", "chess_email": "ban@example.com"})
            self.assertTrue(res["ok"])
            self.assertTrue(res["removed"])
            self.assertEqual(res["action"], "deleted")
            self.assertEqual(res["offer_id"], "off-ban")

    def test_remove_active_offer_bundle_detail_already_reserved_or_sold_clears_loop(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            vault = SellerVault(Path(tmp) / "v.json")
            vault.update_eldorado({
                "client_id": "cid",
                "client_secret": "sec",
                "access_token": "tok",
                "token_expires_at": 9999999999.0,
            })
            vault.save_account(
                "acc_267",
                {
                    "username": "BraveTempo6123",
                    "chess_email": "bravetempo@fm.com",
                    "status": "listed",
                    "offer_id": "3097f57a-0352-4fb1-3360-08df602d3542",
                    "account_detail_id": "c67c298c-9ee9-4e4a-3d85-08df602d357f",
                    "fresh_bundle": True,
                },
            )
            api = EldoradoApiClient(vault)

            def _fake_bundle_reserved_api(method, path, payload=None, params=None):
                if method == "GET" and path == "/api/v1/account-management/me/offers":
                    return {
                        "ok": True,
                        "data": {"results": [{"id": "3097f57a-0352-4fb1-3360-08df602d3542", "offerState": "Active"}]},
                    }
                if method == "GET" and path == "/api/v1/account-management/me/offers/3097f57a-0352-4fb1-3360-08df602d3542/secret-details":
                    return {
                        "ok": True,
                        "data": [
                            {
                                "id": "c67c298c-9ee9-4e4a-3d85-08df602d357f",
                                "structuredDetails": {"accountDetails": {"accountLogin": "bravetempo@fm.com"}},
                            },
                            {
                                "id": "other-detail-2",
                                "structuredDetails": {"accountDetails": {"accountLogin": "other@fm.com"}},
                            },
                        ],
                    }
                if method == "DELETE" and path == "/api/v1/account-management/me/offers/3097f57a-0352-4fb1-3360-08df602d3542/secret-details/c67c298c-9ee9-4e4a-3d85-08df602d357f":
                    return {
                        "ok": False,
                        "status_code": 400,
                        "error": "Available account details c67c298c-9ee9-4e4a-3d85-08df602d357f were not found for offer with Id: 3097f57a-0352-4fb1-3360-08df602d3542. They may be already reserved or sold.",
                    }
                raise AssertionError(f"Unexpected call: {method} {path}")

            with patch.object(api, "call_api", side_effect=_fake_bundle_reserved_api):
                res = api.remove_active_offer_for_account(vault.get_account("acc_267"))

            self.assertTrue(res["ok"])
            self.assertFalse(res["removed"])
            self.assertEqual(res["action"], "deleted_detail")
            self.assertEqual(res["reason"], "detail_already_reserved_or_sold")

            # Verify app.py set_profile_banned clears offer_id/account_detail_id/status and syncs orders
            from app import ChessAssistantWindow
            from types import SimpleNamespace
            import threading

            logs = []
            sync_calls = []

            class _FakeReserve:
                def mark_banned(self, **kwargs):
                    return True

            class _FakeSaleServer:
                def __init__(self, v, a):
                    self.vault = v
                    self.api = a
                    self.reserve = _FakeReserve()

                def _add_log(self, text, level="info"):
                    logs.append((level, text))

            bridge = ChessAssistantWindow.__new__(ChessAssistantWindow)
            bridge._sale_server = _FakeSaleServer(vault, api)
            bridge._badges_lock = threading.Lock()
            bridge._account_badges = {}
            bridge._autopilot_workers = {}
            bridge._get_profile_entry = lambda pid: {"id": pid, "username": "BraveTempo6123"}
            bridge._safe_emit = lambda *a, **kw: None
            bridge._build_sale_statuses = lambda: {}
            bridge._build_sale_details = lambda: {}
            bridge._emit_js = lambda payload: None
            bridge._emit_pool_state = lambda: None
            bridge.emit_reserve_state = lambda: None
            bridge.refresh_account_badges_async = lambda **kwargs: None
            bridge.sync_eldorado_orders_async = lambda manual=False: sync_calls.append(manual)
            bridge.signals = SimpleNamespace(sale_statuses=object())

            class _SyncThread:
                def __init__(self, target=None, args=(), daemon=None):
                    self._target = target
                    self._args = args

                def start(self):
                    self._target(*self._args)

            with patch.object(api, "call_api", side_effect=_fake_bundle_reserved_api), patch("threading.Thread", _SyncThread):
                out = bridge.set_profile_banned("acc_267", banned=True, reason="closed:fair_play_violations")

            self.assertTrue(out["ok"])
            updated = vault.get_account("acc_267")
            self.assertEqual(updated["status"], "ready")
            self.assertEqual(updated["offer_id"], "")
            self.assertEqual(updated["account_detail_id"], "")
            self.assertEqual(sync_calls, [False])
            self.assertTrue(any(lvl == "warn" and "déjà réservé ou vendu" in msg for lvl, msg in logs))
            self.assertFalse(any(lvl == "error" for lvl, _ in logs))

    def test_suggest_price_for_elo_progressive_curve(self) -> None:
        from eldorado_api import suggest_price_for_elo

        self.assertEqual(suggest_price_for_elo(2000), 1.98)
        self.assertEqual(suggest_price_for_elo(2035), 1.98)
        self.assertEqual(suggest_price_for_elo(2099), 1.98)
        self.assertEqual(suggest_price_for_elo(2100), 2.48)
        self.assertEqual(suggest_price_for_elo(2160), 2.48)
        self.assertEqual(suggest_price_for_elo(2199), 2.48)
        self.assertEqual(suggest_price_for_elo(2200), 2.98)
        self.assertEqual(suggest_price_for_elo(2300), 3.98)
        self.assertEqual(suggest_price_for_elo(2400), 7.98)
        self.assertEqual(suggest_price_for_elo(2550), 7.98)
        self.assertLessEqual(suggest_price_for_elo(1800), 1.98)
        # Strictly non-decreasing across 2000..2500 and exact discrete bracket prices above 2000
        vals = [suggest_price_for_elo(e) for e in range(2000, 2501, 25)]
        self.assertTrue(all(a <= b for a, b in zip(vals, vals[1:])))
        self.assertTrue(set(vals).issubset({1.98, 2.48, 2.98, 3.98, 7.98}))
        # generate_offer_draft auto-prices when no manual vault price is saved
        draft = generate_offer_draft(
            {"id": "acc_x", "username": "HighElo"},
            {"modes": [{"code": "B", "label": "Blitz", "rating": 2400}]},
            {},
            {"default_price": 19.99, "currency": "USD"},
        )
        self.assertEqual(draft["price"], 7.98)
        self.assertEqual(draft["suggested_price"], 7.98)

    def test_create_chess_account_offer_omits_empty_mfa_details(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            vault = SellerVault(Path(tmp) / "v.json")
            vault.update_eldorado({
                "client_id": "cid",
                "client_secret": "sec",
                "access_token": "tok",
                "token_expires_at": 9999999999.0,
                "cached_offer_image": {"smallImage": "s.png", "largeImage": "l.png", "originalSizeImage": "o.png"},
            })
            api = EldoradoApiClient(vault)
            captured = {}

            def _fake_call(method, path, payload=None, params=None):
                captured["payload"] = payload
                return {"ok": True, "data": {"id": "new-oid"}}

            with patch.object(api, "call_api", side_effect=_fake_call):
                res = api.create_account_offer({
                    "title": "Test",
                    "description": "Desc",
                    "price": 2.0,
                    "currency": "USD",
                    "delivery_type": "instant",
                    "chess_login": "user@outlook.com",
                    "chess_email": "user@outlook.com",
                    "chess_password": "Pw1",
                    "mail_password": "Pw2",
                    "mail_provider_url": "https://outlook.live.com/",
                })
            self.assertTrue(res["ok"])
            det = captured["payload"]["accountDeliveryDetails"][0]
            self.assertNotIn("mfaDetails", det)


    def test_sync_orders_reconciles_active_offers_and_duplicate_titles_1to1(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            vault = SellerVault(Path(tmp) / "vault.json")
            vault.update_eldorado({"client_id": "cid", "client_secret": "sec", "access_token": "tok", "token_expires_at": 9999999999.0})
            shared_title = "Chess Account Blitz 2015"
            # Three accounts share the same Blitz 2015 title; acc_live is still Active, acc_a & acc_b are sold; acc_ban is banned
            vault.save_account("acc_a", {"username": "SoldA", "chess_email": "a@outlook.com", "status": "listed", "title": shared_title})
            vault.save_account("acc_b", {"username": "SoldB", "chess_email": "b@outlook.com", "status": "listed", "title": shared_title})
            vault.save_account("acc_live", {"username": "LiveC", "chess_email": "c@outlook.com", "status": "listed", "title": shared_title})
            vault.save_account("acc_ban", {"username": "BannedD", "chess_email": "d@outlook.com", "status": "listed", "banned": True, "title": "Chess Account Blitz 2013"})
            api = EldoradoApiClient(vault)

            def _fake_api(method, path, payload=None, params=None):
                if path == "/api/v1/orders/me/seller/orders":
                    return {
                        "ok": True,
                        "data": {
                            "results": [
                                {"id": "ord-1", "offerId": "off-a", "state": {"state": "Delivered"}, "orderOfferDetails": {"offerTitle": shared_title}},
                                {"id": "ord-2", "offerId": "off-b", "state": {"state": "Received"}, "orderOfferDetails": {"offerTitle": shared_title}},
                            ],
                            "nextPageCursor": None,
                        },
                    }
                if path == "/api/v1/account-management/me/offers":
                    return {
                        "ok": True,
                        "data": {"results": [{"id": "off-live", "offerState": "Active", "offerTitle": shared_title}]},
                    }
                if path == "/api/v1/account-management/me/offers/off-live/secret-details":
                    return {"ok": True, "data": [{"structuredDetails": {"emailLogin": "c@outlook.com"}}]}
                return {"ok": False, "status_code": 404}

            profiles = [
                {"id": "acc_a", "username": "SoldA"},
                {"id": "acc_b", "username": "SoldB"},
                {"id": "acc_live", "username": "LiveC"},
                {"id": "acc_ban", "username": "BannedD"},
            ]
            with patch.object(api, "call_api", side_effect=_fake_api):
                res = api.sync_orders_with_vault_and_reserve(profiles)

            self.assertTrue(res["ok"])
            self.assertEqual(res["updated_count"], 2)
            rec_a = vault.get_account("acc_a")
            rec_b = vault.get_account("acc_b")
            rec_live = vault.get_account("acc_live")
            rec_ban = vault.get_account("acc_ban")
            self.assertEqual(rec_a["status"], "sold")
            self.assertEqual(rec_b["status"], "sold")
            self.assertNotEqual(rec_a["eldorado_order_id"], rec_b["eldorado_order_id"])
            self.assertEqual(rec_live["status"], "listed")
            self.assertEqual(rec_live["offer_id"], "off-live")
            self.assertEqual(rec_ban["status"], "listed")

    def test_sync_orders_reverts_cancelled_order_back_to_ready_and_reserve(self) -> None:
        from email_reserve import EmailReserveStore, QUEUE_GOAL_REACHED, STATUS_CREATED

        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            vault = SellerVault(base / "vault.json")
            vault.update_eldorado({"client_id": "cid", "client_secret": "sec", "access_token": "tok", "token_expires_at": 9999999999.0})
            vault.save_account("acc_130", {
                "username": "SolidCheck3802",
                "chess_email": "solid@proton.me",
                "offer_id": "off-closed",
                "last_listing_url": "https://www.eldorado.gg/account-offers/off-closed",
                "status": "sold",
                "eldorado_order_id": "ord-cancel-1",
                "sold_at": "2026-12-24T18:39:41",
                "eldorado_sent_at": "2026-12-24T18:39:41",
            })
            reserve = EmailReserveStore(base / "reserve.db")
            reserve.import_text("solid@proton.me:MailPass1!")
            entry = reserve.reserve_next("acc_130")
            reserve.mark_created(entry["id"], chess_username="SolidCheck3802", chess_password="cpw", profile_id="acc_130")
            reserve.update_queue_progress(profile_id="acc_130", queue_state=QUEUE_GOAL_REACHED, current_elo=2319, target_elo=2300)
            reserve.mark_delivered_eldorado(entry["id"], order_id="ord-cancel-1")
            vault.save_account("acc_130", {"reserve_id": entry["id"]})

            api = EldoradoApiClient(vault)

            def _fake_api(method, path, params=None, payload=None):
                if path == "/api/v1/orders/me/seller/orders":
                    return {
                        "ok": True,
                        "data": {
                            "results": [{
                                "id": "ord-cancel-1",
                                "state": {"state": "Canceled"},
                                "offerId": "off-closed",
                            }]
                        },
                    }
                if path == "/api/v1/account-management/me/offers":
                    return {"ok": True, "data": {"results": []}}
                return {"ok": False, "error": f"unexpected {path}"}

            profiles = [{"id": "acc_130", "username": "SolidCheck3802"}]
            with patch.object(api, "call_api", side_effect=_fake_api):
                res = api.sync_orders_with_vault_and_reserve(profiles, reserve=reserve)

            self.assertTrue(res["ok"])
            self.assertIn("acc_130", res["updated_profiles"])
            rec = vault.get_account("acc_130")
            self.assertEqual(rec["status"], "ready")
            self.assertEqual(rec.get("eldorado_order_id", ""), "")
            self.assertEqual(rec.get("offer_id", ""), "")
            res_after = reserve.get_entry(entry["id"])
            self.assertEqual(res_after["status"], STATUS_CREATED)
            self.assertEqual(res_after["queue_state"], QUEUE_GOAL_REACHED)
            self.assertEqual(res_after.get("eldorado_order_id", ""), "")

    def test_market_quotas_snapshot_and_smart_target_picker(self) -> None:
        from eldorado_api import compute_market_quotas_snapshot, pick_smart_quota_target_elo

        vault_accs = {
            "p1": {"username": "u1", "status": "listed"},
            "p2": {"username": "u2", "status": "listed"},
            "p3": {"username": "u3", "status": "ready", "chess_email": "u3@outlook.com", "chess_password": "pw3"},
            "p4": {"username": "u4", "status": "listed", "banned": True},
            "p5": {"username": "CleverPawn371", "status": "listed", "price": 1.00},
            "p6": {"username": "NewAcc1500", "status": "ready", "chess_email": "u6@outlook.com", "chess_password": "pw6"},
        }
        badges = {
            "u1": {"modes": [{"code": "B", "label": "Blitz", "rating": 2040}]},
            "u2": {"modes": [{"code": "B", "label": "Blitz", "rating": 2055}]},
            "u3": {"modes": [{"code": "B", "label": "Blitz", "rating": 2210}]},
            "u4": {"modes": [{"code": "B", "label": "Blitz", "rating": 2350}]},
            "cleverpawn371": {"modes": [{"code": "B", "label": "Blitz", "rating": 1135}]},
            "newacc1500": {"modes": [{"code": "B", "label": "Blitz", "rating": 1500}]},
        }
        quotas = {"2000": 2, "2100": 2, "2200": 2, "2300": 2, "2400": 0}
        snap = compute_market_quotas_snapshot(vault_accs, badges, custom_quotas=quotas)
        self.assertEqual(snap["total_listed"], 2)
        self.assertEqual(snap["total_listed_all"], 3)
        self.assertEqual(snap["under_2000_listed"], 0)
        self.assertEqual(snap["under_2000_ready"], 0)
        self.assertEqual(len(snap["under_2000_accounts"]), 0)
        self.assertEqual(snap["total_quota"], 8)
        self.assertEqual(snap["total_ready"], 1)
        by_k = {b["key"]: b for b in snap["brackets"]}
        self.assertEqual(by_k["2000"]["listed"], 2)
        self.assertEqual(by_k["2000"]["deficit"], 0)
        self.assertEqual(by_k["2100"]["deficit"], 2)
        self.assertEqual(by_k["2200"]["ready"], 1)
        self.assertEqual(by_k["2300"]["listed"], 0)  # banned ignored
        by_stock = {b["key"]: b for b in snap["stock_brackets"]}
        self.assertEqual(by_stock["1200"]["listed"], 1)
        self.assertEqual(by_stock["1200"]["accounts"][0]["username"], "CleverPawn371")
        self.assertEqual(by_stock["1200"]["accounts"][0]["elo"], 1135)
        self.assertEqual(by_stock["1200"]["accounts"][0]["price"], 1.00)
        self.assertEqual(by_stock["1300"]["ready"], 1)

        # Picks highest deficit ratio bracket >= current ELO floor (2000 is full -> picks 2100)
        tgt, bk = pick_smart_quota_target_elo(1500, snap)
        self.assertEqual(bk, "2100")
        self.assertEqual(tgt, 2100)

        # Assigned targets shift next pick to 2200 / 2300
        tgt2, bk2 = pick_smart_quota_target_elo(1500, snap, assigned_targets={"p_x1": 2100, "p_x2": 2100})
        self.assertEqual(bk2, "2200")
        self.assertEqual(tgt2, 2200)

        # Account already at 2250 cannot drop below 2200 floor
        tgt3, bk3 = pick_smart_quota_target_elo(2250, snap)
        self.assertEqual(bk3, "2200")
        self.assertEqual(tgt3, 2200)

    def test_market_quotas_stock_brackets_count_fresh_and_opening_loss(self) -> None:
        from eldorado_api import classify_market_stock_bracket, compute_market_quotas_snapshot, pick_smart_quota_target_elo

        self.assertEqual(classify_market_stock_bracket({"fresh_account": True, "initial_elo": 800}, 800), "fresh_800")
        self.assertEqual(classify_market_stock_bracket({"fresh_bundle": True, "initial_elo": 1500}, 1500), "fresh_1500")
        self.assertEqual(classify_market_stock_bracket({"opening_loss_bundle": True, "allow_sub_2000_sell": True}, 1285), "1200")
        self.assertEqual(classify_market_stock_bracket({"opening_loss_bundle": True, "allow_sub_2000_sell": True}, 1343), "1300")
        self.assertEqual(classify_market_stock_bracket({"title": "Chess.com 1300+ Blitz Account"}, 1410), "1300")
        self.assertEqual(classify_market_stock_bracket({}, 1750), "")

        vault_accs = {
            "f8a": {"username": "FreshA", "status": "listed", "fresh_account": True, "fresh_bundle": True, "initial_elo": 800, "price": 0.05},
            "f8b": {"username": "FreshB", "status": "listed", "fresh_account": True, "fresh_bundle": True, "initial_elo": 800, "price": 0.05},
            "f15": {"username": "FreshC", "status": "ready", "fresh_account": True, "initial_elo": 1500, "chess_email": "c@fm.com", "chess_password": "pw"},
            "l12": {"username": "Loss12", "status": "listed", "opening_loss_bundle": True, "allow_sub_2000_sell": True, "price": 0.08},
            "l13": {"username": "Loss13", "status": "listed", "opening_loss_bundle": True, "allow_sub_2000_sell": True, "price": 0.08},
            "hi": {"username": "High18", "status": "listed", "price": 1.72},
            "ok2k": {"username": "Listed2k", "status": "listed"},
        }
        badges = {
            "fresha": {"modes": [{"code": "B", "label": "Blitz", "rating": 800}]},
            "freshb": {"modes": [{"code": "B", "label": "Blitz", "rating": 800}]},
            "freshc": {"modes": [{"code": "B", "label": "Blitz", "rating": 1500}]},
            "loss12": {"modes": [{"code": "B", "label": "Blitz", "rating": 1260}]},
            "loss13": {"modes": [{"code": "B", "label": "Blitz", "rating": 1338}]},
            "high18": {"modes": [{"code": "B", "label": "Blitz", "rating": 1750}]},
            "listed2k": {"modes": [{"code": "B", "label": "Blitz", "rating": 2044}]},
        }
        snap = compute_market_quotas_snapshot(vault_accs, badges, custom_quotas={"2000": 2, "2100": 2, "2200": 2, "2300": 2, "2400": 2})
        by_stock = {b["key"]: b for b in snap["stock_brackets"]}
        self.assertEqual(by_stock["fresh_800"]["listed"], 2)
        self.assertEqual(by_stock["fresh_1500"]["ready"], 1)
        self.assertEqual(by_stock["1200"]["listed"], 1)
        self.assertEqual(by_stock["1300"]["listed"], 1)
        self.assertEqual(snap["under_2000_listed"], 1)
        self.assertEqual(snap["under_2000_accounts"][0]["username"], "High18")
        self.assertEqual(snap["total_listed"], 1)
        self.assertEqual(snap["total_stock_listed"], 4)
        self.assertEqual(snap["total_listed_all"], 6)
        self.assertEqual(len(snap["brackets"]), 5)
        tgt, bk = pick_smart_quota_target_elo(1500, snap)
        self.assertIn(bk, {"2000", "2100", "2200", "2300", "2400"})
        self.assertGreaterEqual(tgt, 2000)

    def test_verify_account_mail_ready_modes(self) -> None:
        from eldorado_api import verify_account_mail_ready

        # Missing fields
        r0 = verify_account_mail_ready({"chess_email": "a@outlook.com"})
        self.assertFalse(r0["ok"])
        self.assertFalse(r0["blocked"])

        # Proton webmail (no IMAP) -> fields_only ok
        r_proton = verify_account_mail_ready({
            "chess_email": "u@proton.me",
            "chess_login": "u",
            "chess_password": "pw",
            "mail_password": "mpw",
            "mail_provider": "proton",
        })
        self.assertTrue(r_proton["ok"])
        self.assertEqual(r_proton["method"], "fields_only")

        # Outlook OAuth ok & web login ok vs blocked
        with (
            patch("eldorado_browser.verify_outlook_oauth_token", return_value={"ok": True, "blocked": False, "message": "OAuth2 OK"}),
            patch("eldorado_browser.verify_outlook_web_login", return_value={"ok": True, "blocked": False, "method": "outlook_web_login"}),
        ):
            r_ok = verify_account_mail_ready({
                "chess_email": "u@outlook.com",
                "chess_login": "u",
                "chess_password": "pw",
                "mail_password": "mpw",
                "auth_token": "rtok",
            })
            self.assertTrue(r_ok["ok"])
            self.assertTrue(r_ok["verified"])
            self.assertEqual(r_ok["method"], "oauth2+outlook_web_login")

        with (
            patch("eldorado_browser.verify_outlook_oauth_token", return_value={"ok": True, "blocked": False, "message": "OAuth2 OK"}),
            patch("eldorado_browser.verify_outlook_web_login", return_value={"ok": False, "blocked": True, "error": "Connexion web Outlook bloquée"}),
        ):
            r_wblk = verify_account_mail_ready({
                "chess_email": "u@outlook.com",
                "chess_login": "u",
                "chess_password": "pw",
                "mail_password": "mpw",
                "auth_token": "rtok",
            })
            self.assertFalse(r_wblk["ok"])
            self.assertTrue(r_wblk["blocked"])

        with patch("eldorado_browser.verify_outlook_oauth_token", return_value={"ok": False, "blocked": True, "message": "Refresh token expiré"}):
            r_blk = verify_account_mail_ready({
                "chess_email": "u@outlook.com",
                "chess_login": "u",
                "chess_password": "pw",
                "mail_password": "mpw",
                "auth_token": "bad",
            })
            self.assertFalse(r_blk["ok"])
            self.assertTrue(r_blk["blocked"])

        # Firstmail IMAP ok & blocked
        fake_imap = MagicMock()
        fake_imap.login.return_value = ("OK", [b"Logged in"])
        fake_imap.select.return_value = ("OK", [b"0"])
        with patch("imaplib.IMAP4_SSL", return_value=fake_imap) as mock_ssl:
            r_fm = verify_account_mail_ready({
                "chess_email": "user@fmze.net",
                "chess_login": "user@fmze.net",
                "chess_password": "pw",
                "mail_password": "mpw",
                "mail_provider": "firstmail",
                "mail_provider_url": "https://firstmail.ltd/webmail/",
            })
        self.assertTrue(r_fm["ok"])
        self.assertTrue(r_fm["verified"])
        self.assertEqual(r_fm["method"], "imap:firstmail")
        mock_ssl.assert_called_with("imap.firstmail.ltd", timeout=8)

    def test_server_quotas_verify_mail_and_publish_gate(self) -> None:
        import json
        import urllib.request
        from sale_server import LocalSaleServer

        with tempfile.TemporaryDirectory() as tmp:
            tpath = Path(tmp)
            profiles = [{"id": "acc_1", "label": "PawnOne", "username": "PawnOne"}]
            badges = {"pawnone": {"modes": [{"code": "B", "label": "Blitz", "rating": 2120}]}}
            srv = LocalSaleServer(
                lambda: profiles,
                lambda: badges,
                base_dir=tpath,
            )
            srv.vault.update_eldorado({
                "client_id": "cid",
                "client_secret": "sec",
                "access_token": "tok",
                "token_expires_at": 9999999999.0,
                "cached_offer_image": {"smallImage": "s.png", "largeImage": "l.png", "originalSizeImage": "o.png"},
            })
            srv.vault.save_account("acc_1", {
                "username": "PawnOne",
                "chess_login": "PawnOne",
                "chess_email": "pawn@outlook.com",
                "chess_password": "pw",
                "mail_password": "mpw",
                "auth_token": "rtok",
            })
            url = srv.start()
            base_url = url.split("?", 1)[0].rstrip("/")
            try:
                tok = srv._token
                # 1) Save quotas
                req = urllib.request.Request(
                    f"{base_url}/api/eldorado/quotas?token={tok}",
                    data=json.dumps({"market_quotas": {"2000": 5, "2100": 8, "2200": 10, "2300": 10, "2400": 4}}).encode(),
                    headers={"Content-Type": "application/json"},
                    method="POST",
                )
                with urllib.request.urlopen(req, timeout=5) as resp:
                    q_res = json.loads(resp.read().decode())
                self.assertTrue(q_res["ok"])
                self.assertEqual(q_res["market_quotas"]["quotas"]["2100"], 8)

                # 2) Verify mail blocked blocks publish_api
                with patch("eldorado_browser.verify_outlook_oauth_token", return_value={"ok": False, "blocked": True, "error": "Token mort", "message": "Token mort"}):
                    req2 = urllib.request.Request(
                        f"{base_url}/api/account/verify_mail?token={tok}",
                        data=json.dumps({"profile_id": "acc_1"}).encode(),
                        headers={"Content-Type": "application/json"},
                        method="POST",
                    )
                    with urllib.request.urlopen(req2, timeout=5) as resp2:
                        m_res = json.loads(resp2.read().decode())
                    self.assertFalse(m_res["ok"])

                    req3 = urllib.request.Request(
                        f"{base_url}/api/eldorado/publish_api?token={tok}",
                        data=json.dumps({"profile_id": "acc_1"}).encode(),
                        headers={"Content-Type": "application/json"},
                        method="POST",
                    )
                    with urllib.request.urlopen(req3, timeout=5) as resp3:
                        p_res = json.loads(resp3.read().decode())
                    self.assertFalse(p_res["ok"])
                    self.assertIn("Token mort", p_res["error"])

                # 3) Verify mail OK allows publish_api and second publish is blocked as duplicate
                with patch("eldorado_browser.verify_outlook_oauth_token", return_value={"ok": True, "blocked": False, "message": "OAuth2 OK"}), \
                     patch("eldorado_browser.verify_outlook_web_login", return_value={"ok": True, "blocked": False, "method": "outlook_web_login"}), \
                     patch("sale_server.fetch_chesscom_account_badge", return_value={"username": "pawnone", "banned": False, "ratings": {"blitz": 2120}}), \
                     patch.object(srv.api, "find_existing_offer_for_account", return_value={"ok": True, "found": False}), \
                     patch.object(srv.api, "create_account_offer", return_value={"ok": True, "data": {"id": "off-99"}}) as mock_pub:
                    req4 = urllib.request.Request(
                        f"{base_url}/api/eldorado/publish_api?token={tok}",
                        data=json.dumps({"profile_id": "acc_1"}).encode(),
                        headers={"Content-Type": "application/json"},
                        method="POST",
                    )
                    with urllib.request.urlopen(req4, timeout=5) as resp4:
                        p_res2 = json.loads(resp4.read().decode())
                    self.assertTrue(p_res2["ok"])
                    mock_pub.assert_called_once()

                    req5 = urllib.request.Request(
                        f"{base_url}/api/eldorado/publish_api?token={tok}",
                        data=json.dumps({"profile_id": "acc_1"}).encode(),
                        headers={"Content-Type": "application/json"},
                        method="POST",
                    )
                    with urllib.request.urlopen(req5, timeout=5) as resp5:
                        p_res3 = json.loads(resp5.read().decode())
                    self.assertFalse(p_res3["ok"])
                    self.assertTrue(p_res3.get("duplicate"))
                    mock_pub.assert_called_once()
            finally:
                srv.stop()

    def test_outlook_rest_v2_fallback_for_verify_and_code_fetch(self) -> None:
        from eldorado_browser import verify_outlook_oauth_token, fetch_outlook_oauth_verification_code

        tok_info = {
            "ok": True,
            "access_token": "at_rest_only",
            "scope": "https://outlook.office.com/Mail.ReadWrite https://outlook.office.com/IMAP.AccessAsUser.All",
        }
        fake_resp = MagicMock()
        fake_resp.ok = True
        fake_resp.status_code = 200
        fake_resp.json.return_value = {
            "value": [
                {
                    "Subject": "Chess.com Verification",
                    "BodyPreview": "Your verification code is 654321",
                    "Body": {"Content": "<p>Confirm at https://www.chess.com/confirm?code=654321</p>"},
                }
            ]
        }
        with patch("eldorado_browser._exchange_outlook_refresh_token", return_value=tok_info), \
             patch("eldorado_browser.requests.get", return_value=fake_resp), \
             patch("eldorado_browser.imaplib.IMAP4_SSL", side_effect=AssertionError("IMAP should not be needed when REST v2 succeeds")):
            v = verify_outlook_oauth_token("test@outlook.com", "rt", "cid")
            self.assertTrue(v["ok"])
            self.assertEqual(v["method"], "outlook_rest_v2")
            c = fetch_outlook_oauth_verification_code("test@outlook.com", "rt", "cid")
            self.assertTrue(c["ok"])
            self.assertEqual(c["code"], "654321")


class ChessComEmailVerificationTests(unittest.TestCase):
    def test_extract_chesscom_activation_links_and_ignore_password_reset(self) -> None:
        from eldorado_browser import _extract_code_or_link_from_text

        # Real French activation email with links.chess.com tracking URL
        fr_mail = (
            "Subject: [Rappel] Activez votre compte Chess.com\n"
            "Activez votre compte>>> https://links.chess.com/ls/click?upn=u001.AbC991234xyz"
        )
        hit = _extract_code_or_link_from_text(fr_mail)
        self.assertIsNotNone(hit)
        self.assertTrue(hit["ok"])
        self.assertEqual(hit["link"], "https://links.chess.com/ls/click?upn=u001.AbC991234xyz")
        self.assertEqual(hit["code"], "")

        # HTML-escaped link with logo + activation CTA + unsubscribe link
        html_mail = (
            "<p>Vérifiez votre e-mail</p>"
            '<a href="https://links.chess.com/ls/click?upn=u001.logo">Chess.com</a>'
            '<a href="https://links.chess.com/ls/click?upn=u001.ACTIVATE_ME&amp;src=mail">Activez votre compte</a>'
            '<a href="https://links.chess.com/ls/click?upn=u001.unsub">Se désabonner</a>'
        )
        hit_html = _extract_code_or_link_from_text(html_mail)
        self.assertIsNotNone(hit_html)
        self.assertEqual(hit_html["link"], "https://links.chess.com/ls/click?upn=u001.ACTIVATE_ME&src=mail")

        # Direct chess.com/activate URL
        direct_mail = "Please activate your Chess.com account: https://www.chess.com/activate?token=tok_77"
        hit_direct = _extract_code_or_link_from_text(direct_mail)
        self.assertIsNotNone(hit_direct)
        self.assertEqual(hit_direct["link"], "https://www.chess.com/activate?token=tok_77")

        # Password reset URLs / emails must NOT be treated as email verification links
        reset_fr = (
            "Subject: Réinitialiser votre mot de passe Chess.com\n"
            "Cliquez ici pour réinitialiser: https://links.chess.com/ls/click?upn=u001.reset999"
        )
        self.assertIsNone(_extract_code_or_link_from_text(reset_fr))

        reset_en = "Chess.com: Reset your password at https://www.chess.com/reset-password?t=abc"
        self.assertIsNone(_extract_code_or_link_from_text(reset_en))

        # read_webmail_code extracts links.chess.com from open webmail tab
        from eldorado_browser import EldoradoBrowserAutomator
        from eldorado_api import SellerVault
        with tempfile.TemporaryDirectory() as tmp:
            automator = EldoradoBrowserAutomator(SellerVault(Path(tmp) / "v.json"), base_dir=Path(tmp))
            fake_tabs = MagicMock()
            fake_tabs.json.return_value = [
                {"type": "page", "url": "https://mail.proton.me/u/0/inbox", "webSocketDebuggerUrl": "ws://127.0.0.1:9233/page/1"}
            ]
            fake_ws = MagicMock()
            fake_ws.recv.return_value = '{"id": 1, "result": {"result": {"value": {"txt": "[Rappel] Activez votre compte Chess.com", "links": [{"href": "https://links.chess.com/ls/click?upn=u001.webmail1", "text": "Activez votre compte"}]}}}}'
            with patch("eldorado_browser.requests.get", return_value=fake_tabs), \
                 patch("eldorado_browser.ws_connect", return_value=fake_ws):
                w_res = automator.read_webmail_code(email="user@proton.me", mail_provider="proton")
            self.assertTrue(w_res["ok"])
            self.assertEqual(w_res["link"], "https://links.chess.com/ls/click?upn=u001.webmail1")

    def test_verify_chesscom_email_already_verified_on_settings(self) -> None:
        from unittest.mock import create_autospec
        import account_creator as ac
        from account_creator import verify_chesscom_email_on_reader

        fake_reader = create_autospec(ac.ChessComReader, instance=True)
        fake_reader.evaluate_js.side_effect = [
            {"href": "https://www.chess.com/home", "needsVerify": False, "verifyButtonText": "", "explicitlyVerifiedText": False, "onSettings": False, "hasSettingsUi": False, "isLoginOrRegister": False},
            None,  # window.location.href = 'https://www.chess.com/settings'
            {"href": "https://www.chess.com/settings", "needsVerify": False, "verifyButtonText": "", "explicitlyVerifiedText": False, "onSettings": True, "hasSettingsUi": True, "isLoginOrRegister": False},
        ]
        with patch("account_creator.time.sleep", return_value=None):
            res = verify_chesscom_email_on_reader(fake_reader, lambda _: {"ok": False}, "ok@outlook.com", timeout_sec=10.0)
        self.assertTrue(res["ok"])
        self.assertTrue(res["verified"])
        self.assertTrue(res["already_verified"])
        fake_reader.persist_session_cookies.assert_called_once_with(allow_phpsessid_only=True)

    def test_verify_chesscom_email_on_reader_and_ensure_verified_flow(self) -> None:
        from unittest.mock import create_autospec
        import account_creator as ac
        from account_creator import ensure_chesscom_email_verified, verify_chesscom_email_on_reader
        from eldorado_api import SellerVault

        # 1) Direct verify_chesscom_email_on_reader: banner present -> clicks verify -> fetches link -> navigates -> verified
        fake_reader = create_autospec(ac.ChessComReader, instance=True)
        fake_reader.evaluate_js.side_effect = [
            {"href": "https://www.chess.com/home", "needsVerify": True, "verifyButtonText": "Vérifiez votre mail", "hasCodeInput": False, "onSettings": False, "isLoginOrRegister": False},
            {"clicked": True, "text": "Vérifiez votre mail"},
            None,  # window.location.href = link
            {"href": "https://www.chess.com/home", "needsVerify": False, "verifyButtonText": "", "explicitlyVerifiedText": True, "onSettings": False, "isLoginOrRegister": False},
        ]
        fetch_calls = []

        def fake_fetch(em: str) -> dict:
            fetch_calls.append(em)
            if len(fetch_calls) == 1:
                return {"ok": False}  # Not in inbox before clicking verify button
            return {"ok": True, "link": "https://links.chess.com/ls/click?upn=u001.verified99"}

        with patch("account_creator.time.sleep", return_value=None):
            res = verify_chesscom_email_on_reader(fake_reader, fake_fetch, "player1@outlook.com", timeout_sec=15.0)
        self.assertTrue(res["ok"])
        self.assertTrue(res["verified"])
        self.assertFalse(res["already_verified"])
        self.assertEqual(res["method"], "link")
        fake_reader.persist_session_cookies.assert_called_once_with(allow_phpsessid_only=True)
        eval_exprs = [str(c.args[0]) for c in fake_reader.evaluate_js.call_args_list if c.args]
        self.assertTrue(any("https://links.chess.com/ls/click?upn=u001.verified99" in s for s in eval_exprs))

        # 2) ensure_chesscom_email_verified: blocked mail API aborts BEFORE launching browser
        with tempfile.TemporaryDirectory() as tmp:
            tpath = Path(tmp)
            vault = SellerVault(tpath / "vault.json")
            vault.save_account("acc_blk", {
                "username": "BlockedUser",
                "chess_login": "BlockedUser",
                "chess_email": "blk@outlook.com",
                "chess_password": "pw1",
                "mail_password": "mpw",
                "auth_token": "bad_tok",
            })
            with patch("eldorado_browser.verify_outlook_oauth_token", return_value={"ok": False, "blocked": True, "error": "Token révoqué"}), \
                 patch.object(ac, "ChessComReader") as mock_reader_cls:
                blk_res = ensure_chesscom_email_verified(
                    profile_id="acc_blk",
                    vault=vault,
                    base_dir=tpath,
                    profile_rel_dir="browser_profiles/acc_blk",
                    launch_if_needed=True,
                )
            self.assertFalse(blk_res["ok"])
            self.assertTrue(blk_res["blocked"])
            mock_reader_cls.assert_not_called()

        # 3) ensure_chesscom_email_verified pre-sale: launches headless Chrome, verifies link, closes ONLY its Chrome, updates SellerVault
        with tempfile.TemporaryDirectory() as tmp:
            tpath = Path(tmp)
            (tpath / "browser_profiles" / "acc_pre").mkdir(parents=True)
            vault = SellerVault(tpath / "vault.json")
            vault.save_account("acc_pre", {
                "username": "PreSaleUser",
                "chess_login": "PreSaleUser",
                "chess_email": "presale@outlook.com",
                "chess_password": "pw1",
                "mail_password": "mpw",
                "auth_token": "rtok_ok",
                "uuid_or_client_id": "cid_ok",
            })
            pre_reader = create_autospec(ac.ChessComReader, instance=True)
            pre_reader.evaluate_js.side_effect = [
                {"href": "https://www.chess.com/home", "needsVerify": True, "verifyButtonText": "Verify your email", "hasCodeInput": False, "onSettings": False, "isLoginOrRegister": False},
                {"clicked": True, "text": "Verify your email"},
                None,
                {"href": "https://www.chess.com/home", "needsVerify": False, "verifyButtonText": "", "explicitlyVerifiedText": True, "onSettings": False, "isLoginOrRegister": False},
            ]
            with patch("eldorado_browser.verify_outlook_oauth_token", return_value={"ok": True, "blocked": False, "method": "graph"}), \
                 patch("eldorado_browser.fetch_outlook_oauth_verification_code", side_effect=[{"ok": False}, {"ok": True, "link": "https://links.chess.com/ls/click?upn=u001.presale"}]), \
                 patch.object(ac, "_find_cdp_port_owning_dir", return_value=None), \
                 patch.object(ac, "_pick_free_cdp_port", return_value=9238), \
                 patch.object(ac, "ChessComReader", return_value=pre_reader), \
                 patch.object(ac, "close_cdp_browser") as mock_close_cdp, \
                 patch("account_creator.time.sleep", return_value=None):
                pre_res = ensure_chesscom_email_verified(
                    profile_id="acc_pre",
                    vault=vault,
                    base_dir=tpath,
                    profile_rel_dir="browser_profiles/acc_pre",
                    launch_if_needed=True,
                    headless=True,
                )
            self.assertTrue(pre_res["ok"])
            self.assertTrue(pre_res["verified"])
            pre_reader.launch_stealth_browser.assert_called_once()
            pre_reader.close.assert_called_once()
            mock_close_cdp.assert_called_once_with("http://127.0.0.1:9238")

            reloaded = SellerVault(tpath / "vault.json").get_account("acc_pre")
            self.assertTrue(reloaded["chess_email_verified"])
            self.assertTrue(bool(reloaded.get("chess_email_verified_at")))

    def test_drive_registration_verifies_email_and_never_fails_on_verify_timeout(self) -> None:
        from unittest.mock import create_autospec
        import account_creator as ac
        from account_creator import AccountCreationConfig, AccountCreationManager
        from eldorado_api import SellerVault
        from email_reserve import EmailReserveStore, STATUS_CREATED

        # Case A: Creation succeeds -> automatic post-creation email verification succeeds -> vault marked verified
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            (base / "browser_profiles" / "acc_v1").mkdir(parents=True)
            store = EmailReserveStore(base / "reserve.db")
            vault = SellerVault(base / "vault.json")
            store.import_text("createok@outlook.com:MailPw1!:rtok1:cid1")
            mgr = AccountCreationManager(store, vault, config=AccountCreationConfig(cooldown_sec=0.0))
            prep = mgr.reserve_and_prepare(profile_id="acc_v1", open_browser=False, verify_token=False)
            eid = prep["entry"]["id"]

            fake_reader = create_autospec(ac.ChessComReader, instance=True)
            fake_reader.connect.return_value = True
            fake_reader.evaluate_js.side_effect = [
                {"stage": "logged_in", "username": "VerifiedWinner1"},
                {"href": "https://www.chess.com/home", "needsVerify": True, "verifyButtonText": "Vérifiez votre mail", "hasCodeInput": False, "onSettings": False, "isLoginOrRegister": False},
                {"clicked": True, "text": "Vérifiez votre mail"},
                None,
                {"href": "https://www.chess.com/home", "needsVerify": False, "verifyButtonText": "", "explicitlyVerifiedText": True, "onSettings": False, "isLoginOrRegister": False},
            ]
            steps = []
            with patch.object(ac, "_find_cdp_port_owning_dir", return_value=9229), \
                 patch.object(ac, "ChessComReader", return_value=fake_reader), \
                 patch("eldorado_browser.verify_outlook_oauth_token", return_value={"ok": True, "blocked": False, "method": "graph"}), \
                 patch("eldorado_browser.fetch_outlook_oauth_verification_code", side_effect=[{"ok": False}, {"ok": True, "link": "https://links.chess.com/ls/click?upn=u001.ok"}]), \
                 patch("account_creator.time.sleep", return_value=None):
                out = mgr.drive_registration_until_done(
                    base_dir=base,
                    entry_id=eid,
                    profile_id="acc_v1",
                    profile_rel_dir="browser_profiles/acc_v1",
                    email="createok@outlook.com",
                    chess_password=prep["chess_password"],
                    initial_username="VerifiedWinner1",
                    timeout_sec=30.0,
                    on_step_fn=lambda stg, pay: steps.append((stg, dict(pay))),
                )
            self.assertTrue(out["ok"])
            self.assertEqual(out["status"], "created")
            self.assertTrue(any(stg == "verifying_chess_email" for stg, _ in steps))
            self.assertTrue(any(stg == "chess_email_verified" for stg, _ in steps))
            self.assertTrue(vault.get_account("acc_v1")["chess_email_verified"])
            self.assertEqual(store.get_entry(eid)["status"], STATUS_CREATED)

        # Case B: Creation succeeds -> verification times out -> account STILL "created" (never failed!), chess_email_verified=False
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            (base / "browser_profiles" / "acc_v2").mkdir(parents=True)
            store = EmailReserveStore(base / "reserve.db")
            vault = SellerVault(base / "vault.json")
            store.import_text("createto@outlook.com:MailPw2!:rtok2:cid2")
            mgr = AccountCreationManager(store, vault, config=AccountCreationConfig(cooldown_sec=0.0))
            prep = mgr.reserve_and_prepare(profile_id="acc_v2", open_browser=False, verify_token=False)
            eid = prep["entry"]["id"]

            fake_reader = create_autospec(ac.ChessComReader, instance=True)
            fake_reader.connect.return_value = True
            fake_reader.evaluate_js.side_effect = [
                {"stage": "logged_in", "username": "SlowVerifyUser2"},
                {"href": "https://www.chess.com/home", "needsVerify": True, "verifyButtonText": "Vérifiez votre mail", "hasCodeInput": False, "onSettings": False, "isLoginOrRegister": False},
                {"clicked": True, "text": "Vérifiez votre mail"},
                {"clicked": True, "text": "Renvoyer"},
            ]
            ticks = iter([0.0, 0.5, 1.0, 1.0, 1.0, 100.0, 100.0, 105.0, 140.0])
            with patch.object(ac, "_find_cdp_port_owning_dir", return_value=9229), \
                 patch.object(ac, "ChessComReader", return_value=fake_reader), \
                 patch("eldorado_browser.verify_outlook_oauth_token", return_value={"ok": True, "blocked": False, "method": "graph"}), \
                 patch("eldorado_browser.fetch_outlook_oauth_verification_code", return_value={"ok": False}), \
                 patch("account_creator.time.sleep", return_value=None), \
                 patch("account_creator.time.monotonic", side_effect=lambda: next(ticks, 200.0)):
                out = mgr.drive_registration_until_done(
                    base_dir=base,
                    entry_id=eid,
                    profile_id="acc_v2",
                    profile_rel_dir="browser_profiles/acc_v2",
                    email="createto@outlook.com",
                    chess_password=prep["chess_password"],
                    initial_username="SlowVerifyUser2",
                    timeout_sec=30.0,
                )
            self.assertTrue(out["ok"])
            self.assertEqual(out["status"], "created")
            self.assertEqual(store.get_entry(eid)["status"], STATUS_CREATED)
            self.assertFalse(vault.get_account("acc_v2")["chess_email_verified"])


class EldoradoDedupAndTitleSyncTests(unittest.TestCase):
    def test_find_existing_offer_catches_paused_and_cleanup_deletes_only_verified_duplicates(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            vault = SellerVault(Path(tmp) / "vault.json")
            vault.update_eldorado({"client_id": "cid", "client_secret": "sec", "access_token": "tok", "token_expires_at": 9999999999.0})
            vault.save_account("acc_dup", {
                "username": "DupBlitz2201",
                "chess_email": "dup@outlook.com",
                "chess_password": "pw",
                "status": "ready",
            })
            api = EldoradoApiClient(vault)

            deleted_paths: list[str] = []

            def _fake_call(method, path, params=None, payload=None):
                if method == "GET" and path == "/api/v1/account-management/me/offers":
                    st = (params or {}).get("offerState")
                    if st == "Active":
                        return {
                            "ok": True,
                            "data": {
                                "results": [
                                    {"id": "off-dup-active", "offerState": "Active", "offerTitle": "Blitz 2201"},
                                    {"id": "off-unique-a", "offerState": "Active", "offerTitle": "Blitz 2201"},
                                ]
                            },
                        }
                    if st == "Paused":
                        return {
                            "ok": True,
                            "data": {
                                "results": [
                                    {"id": "off-dup-paused-1", "offerState": "Paused", "offerTitle": "Blitz 2201"},
                                    {"id": "off-dup-paused-2", "offerState": "Paused", "offerTitle": "Blitz 2201"},
                                    # Distinct account sharing IDENTICAL title ("Blitz 2201") - must NEVER be deleted
                                    {"id": "off-unique-b", "offerState": "Paused", "offerTitle": "Blitz 2201"},
                                    # Multi-account offer or secret fetch failure - must NEVER be deleted
                                    {"id": "off-multi", "offerState": "Paused", "offerTitle": "Blitz 2201"},
                                    {"id": "off-nosecret", "offerState": "Paused", "offerTitle": "Blitz 2201"},
                                ]
                            },
                        }
                if method == "GET" and path.endswith("/secret-details"):
                    if "off-dup-" in path:
                        return {"ok": True, "data": [{"structuredDetails": {"accountDetails": {"accountLogin": "dup@outlook.com"}, "emailDetails": {"emailLogin": "dup@outlook.com"}}}]}
                    if "off-unique-a" in path:
                        return {"ok": True, "data": [{"structuredDetails": {"accountDetails": {"accountLogin": "u1@outlook.com"}, "emailDetails": {"emailLogin": "u1@outlook.com"}}}]}
                    if "off-unique-b" in path:
                        return {"ok": True, "data": [{"structuredDetails": {"accountDetails": {"accountLogin": "u2@outlook.com"}, "emailDetails": {"emailLogin": "u2@outlook.com"}}}]}
                    if "off-multi" in path:
                        return {
                            "ok": True,
                            "data": [
                                {"structuredDetails": {"emailDetails": {"emailLogin": "dup@outlook.com"}}},
                                {"structuredDetails": {"emailDetails": {"emailLogin": "dup2@outlook.com"}}},
                            ],
                        }
                    if "off-nosecret" in path:
                        return {"ok": False, "status_code": 500, "error": "server err"}
                if method == "DELETE" and path.startswith("/api/v1/account-management/me/offers/"):
                    deleted_paths.append(path.rsplit("/", 1)[-1])
                    return {"ok": True}
                raise AssertionError(f"Unexpected call: {method} {path} {params}")

            with patch.object(api, "call_api", side_effect=_fake_call):
                dup_chk = api.find_existing_offer_for_account({"chess_email": "dup@outlook.com"})
                self.assertTrue(dup_chk["found"])
                self.assertEqual(dup_chk["offer_id"], "off-dup-active")

                preview = api.cleanup_duplicate_offers(dry_run=True)
                self.assertTrue(preview["ok"])
                self.assertEqual(preview["duplicates_count"], 2)
                self.assertEqual(set(preview["to_delete_ids"]), {"off-dup-paused-1", "off-dup-paused-2"})
                self.assertEqual(deleted_paths, [])

                res_clean = api.cleanup_duplicate_offers(dry_run=False, expected_offer_ids=preview["to_delete_ids"])
                self.assertTrue(res_clean["ok"])
                self.assertEqual(res_clean["deleted_count"], 2)
                self.assertEqual(set(deleted_paths), {"off-dup-paused-1", "off-dup-paused-2"})
                # Surviving offer backfilled in vault
                saved = vault.get_account("acc_dup")
                self.assertEqual(saved["status"], "listed")
                self.assertEqual(saved["offer_id"], "off-dup-active")

    def test_generate_offer_draft_refreshes_stale_auto_title_and_auto_price_on_elo_gain(self) -> None:
        # Vault stored stale auto-generated Blitz 2000 title and $1.98 price before climbing to 2105
        stale_vault = {
            "chess_email": "climb@outlook.com",
            "chess_password": "pw",
            "mail_password": "mpw",
            "title": "♟️✨Chess Account ✨Blitz 2000 • Bullet 2000 • Rapid 2000 - Instant Delivery⚡",
            "description": "♟️ Chess.com Account | 2000–2050 Blitz Elo\n\n🏆 Blitz rating: 2000 Elo\nThank you for your purchase!",
            "price": 1.98,
        }
        draft = generate_offer_draft(
            profile={"id": "acc_c", "username": "Climb2105"},
            badge={"modes": [{"code": "B", "label": "Blitz", "rating": 2105}]},
            vault_acc=stale_vault,
            el_defaults={"currency": "USD"},
        )
        self.assertTrue(draft["title"].startswith("Chess.com 2100+ Blitz · Rapid 2000+ · "))
        self.assertNotIn("Instant Delivery", draft["title"])
        self.assertIn("🏆 Blitz rating: 2105 Elo", draft["description"])
        self.assertIn("🏆 Rapid rating: Unrated", draft["description"])
        self.assertEqual(draft["price"], 2.48)

        played_draft = generate_offer_draft(
            profile={"id": "acc_c2", "username": "Climb2105Played"},
            badge={
                "modes": [
                    {"code": "B", "label": "Blitz", "rating": 2105},
                    {"code": "U", "label": "Bullet", "rating": 1714},
                    {"code": "R", "label": "Rapid", "rating": 1695},
                ]
            },
            vault_acc=stale_vault,
            el_defaults={"currency": "USD"},
        )
        self.assertIn("2100+ Blitz · Rapid 2000+", played_draft["title"])
        self.assertNotIn("Instant Delivery", played_draft["title"])
        self.assertIn("🏆 Rapid rating: 1695 Elo", played_draft["description"])
        self.assertEqual(played_draft["price"], 2.48)

        # Manual custom title & manual_price_lock=True remain preserved
        custom_vault = {
            "chess_email": "custom@outlook.com",
            "chess_password": "pw",
            "mail_password": "mpw",
            "title": "Special Collector Account",
            "manual_title_lock": True,
            "price": 14.50,
            "manual_price_lock": True,
        }
        draft_custom = generate_offer_draft(
            profile={"id": "acc_k", "username": "CustomK"},
            badge={"modes": [{"code": "B", "label": "Blitz", "rating": 2105}]},
            vault_acc=custom_vault,
            el_defaults={"currency": "USD"},
        )
        self.assertEqual(draft_custom["title"], "Special Collector Account")
        self.assertEqual(draft_custom["price"], 14.50)

    def test_live_profile_web_stats_and_verify_account_ranks_ready(self) -> None:
        from unittest.mock import patch
        from eldorado_api import verify_account_ranks_ready
        import game_tracker

        class _FakeResp:
            def __init__(self, status_code: int, payload=None, text: str = ""):
                self.status_code = status_code
                self.ok = 200 <= status_code < 300
                self._payload = payload
                self.text = text

            def json(self):
                return self._payload

        def _fake_get(url, headers=None, timeout=4.0, **kwargs):
            if url.endswith("/pub/player/calib85"):
                return _FakeResp(200, {"status": "basic", "last_online": 1700000100, "url": "https://www.chess.com/member/calib85"})
            if url.endswith("/pub/player/calib85/stats"):
                # Simulate /pub/stats lagging behind on bullet & rapid (0-game seed rating on rapid, stale blitz)
                return _FakeResp(
                    200,
                    {
                        "chess_blitz": {"last": {"rating": 2002, "date": 1700000000}, "record": {"win": 10, "loss": 0, "draw": 0}},
                        "chess_bullet": {"last": {"rating": 1500, "date": 1700000000}, "record": {"win": 0, "loss": 0, "draw": 0}},
                        "chess_rapid": {"last": {"rating": 1500, "date": 1700000000}, "record": {"win": 0, "loss": 0, "draw": 0}},
                    },
                )
            if "/callback/member/stats/calib85" in url:
                # Live /member/calib85 callback already reflects 11 blitz games, 1 bullet game, and 1 rapid game
                return _FakeResp(
                    200,
                    {
                        "stats": [
                            {"key": "lightning", "stats": {"rating": 2018, "total_game_count": 11}},
                            {"key": "bullet", "stats": {"rating": 1722, "total_game_count": 1}},
                            {"key": "rapid", "stats": {"rating": 1689, "total_game_count": 1}},
                        ]
                    },
                )
            if "/games/archives" in url:
                return _FakeResp(200, {"archives": []})
            if "chess.com/member/calib85" in url:
                return _FakeResp(200, text="<html><body>Member Profile</body></html>")
            return _FakeResp(404, {})

        with patch.object(game_tracker.requests, "get", side_effect=_fake_get):
            badge = game_tracker.fetch_chesscom_account_badge("Calib85", include_web_stats=True)

        self.assertTrue(badge.get("profile_verified"))
        self.assertFalse(badge.get("banned"))
        self.assertEqual(badge["ratings"]["blitz"], 2018)
        self.assertEqual(badge["ratings"]["bullet"], 1722)
        self.assertEqual(badge["ratings"]["rapid"], 1689)
        self.assertEqual(badge["game_counts"]["bullet"], 1)
        self.assertEqual(badge["game_counts"]["rapid"], 1)

        # Verify rank readiness checks:
        banned_res = verify_account_ranks_ready("Calib85", {"banned": True})
        self.assertFalse(banned_res["ok"])
        self.assertTrue(banned_res["banned"])

        below_goal = verify_account_ranks_ready(
            "Calib85",
            {"modes": [{"code": "B", "label": "Blitz", "rating": 1990}]},
            target_elo=2000,
            require_goal_elo=True,
        )
        self.assertFalse(below_goal["ok"])
        self.assertEqual(below_goal["error"], "below_target_elo")

        incomplete_cal = verify_account_ranks_ready(
            "Calib85",
            {"modes": [{"code": "B", "label": "Blitz", "rating": 2018}], "game_counts": {"blitz": 11, "bullet": 0, "rapid": 0}},
            target_elo=2000,
            require_goal_elo=True,
            require_calibrated_modes=True,
        )
        self.assertFalse(incomplete_cal["ok"])
        self.assertEqual(incomplete_cal["missing_modes"], ["Bullet", "Rapide"])

        ready_res = verify_account_ranks_ready(
            "Calib85",
            badge,
            target_elo=2000,
            require_goal_elo=True,
            require_calibrated_modes=True,
        )
        self.assertTrue(ready_res["ok"])
        self.assertTrue(ready_res["calibrated"])
        self.assertEqual(ready_res["blitz"], 2018)
        self.assertEqual(ready_res["bullet"], 1722)
        self.assertEqual(ready_res["rapid"], 1689)

    def test_verify_outlook_web_login_classifications(self) -> None:
        from types import SimpleNamespace
        from eldorado_browser import verify_outlook_web_login

        class _FakeSess:
            def __init__(self, responses):
                self._resps = list(responses)
                self.headers = {}

            def get(self, url, **kwargs):
                return self._resps.pop(0)

            def post(self, url, **kwargs):
                return self._resps.pop(0)

        login_page = SimpleNamespace(
            status_code=200,
            url="https://login.live.com/login.srf",
            text='<input name="PPFT" value="tok123"><script>var urlPost="https://login.live.com/ppsecure/post.srf";</script>',
        )

        # 1) Mandatory recovery email enroll interrupt (no skip) -> blocked=True
        interrupt_post = SimpleNamespace(
            status_code=200,
            url="https://login.live.com/ppsecure/post.srf",
            text='<form name="fmHF" action="https://account.live.com/interrupt/credentialaction"><input name="ipt" value="abc"></form>',
        )
        interrupt_page = SimpleNamespace(
            status_code=200,
            url="https://account.live.com/interrupt/credentialaction",
            text='var ServerData = {"acmaInitialResponse": {"state": "interactionRequired", "action": "enroll", "infoType": "email", "_links": {}}};',
        )
        with patch("eldorado_browser.requests.Session", return_value=_FakeSess([login_page, interrupt_post, interrupt_page])):
            res_int = verify_outlook_web_login("a@outlook.com", "pw")
        self.assertFalse(res_int["ok"])
        self.assertTrue(res_int["blocked"])

        # 2) Clean redirect to outlook.live.com/owa/ -> ok=True
        clean_post = SimpleNamespace(
            status_code=200,
            url="https://login.live.com/ppsecure/post.srf",
            text='<form name="fmHF" action="https://outlook.live.com/owa/"></form>',
        )
        with patch("eldorado_browser.requests.Session", return_value=_FakeSess([login_page, clean_post])):
            res_ok = verify_outlook_web_login("b@outlook.com", "pw")
        self.assertTrue(res_ok["ok"])
        self.assertFalse(res_ok["blocked"])

        # 3) HTTP 429 transient throttle -> blocked=False
        rl_post = SimpleNamespace(status_code=429, url="https://login.live.com/ppsecure/post.srf", text="")
        with patch("eldorado_browser.requests.Session", return_value=_FakeSess([login_page, rl_post])):
            res_rl = verify_outlook_web_login("c@outlook.com", "pw")
        self.assertFalse(res_rl["ok"])
        self.assertFalse(res_rl["blocked"])

    def test_verify_chesscom_email_rejects_unloaded_settings_false_positive(self) -> None:
        from unittest.mock import create_autospec
        import account_creator as ac
        from account_creator import verify_chesscom_email_on_reader

        fake_reader = create_autospec(ac.ChessComReader, instance=True)
        fake_reader.evaluate_js.side_effect = [
            {"href": "https://www.chess.com/home", "needsVerify": False, "explicitlyVerifiedText": False, "onSettings": False, "hasSettingsUi": False, "isLoginOrRegister": False},
            None,
            {"href": "https://www.chess.com/home", "needsVerify": False, "explicitlyVerifiedText": False, "onSettings": False, "hasSettingsUi": False, "isLoginOrRegister": False},
            {"href": "https://www.chess.com/settings", "needsVerify": False, "explicitlyVerifiedText": False, "onSettings": True, "hasSettingsUi": False, "isLoginOrRegister": False},
            {"href": "https://www.chess.com/settings", "needsVerify": False, "explicitlyVerifiedText": False, "onSettings": True, "hasSettingsUi": False, "isLoginOrRegister": False},
        ]
        with patch("account_creator.time.sleep", return_value=None):
            res = verify_chesscom_email_on_reader(fake_reader, lambda _: {"ok": False}, "ok@outlook.com", timeout_sec=10.0)
        self.assertFalse(res["ok"])
        self.assertFalse(res["verified"])
        self.assertEqual(res["error"], "verification_status_uncertain")
        fake_reader.persist_session_cookies.assert_not_called()

    def test_extract_ignores_css_970397_and_login_alerts_and_change_email_confirm_works(self) -> None:
        from unittest.mock import create_autospec
        import account_creator as ac
        from account_creator import verify_chesscom_email_on_reader
        from eldorado_browser import _extract_code_or_link_from_text

        alert_html = (
            "<html><head><style>.btn{color:#970397;}</style></head><body>"
            "QuickMove7104 - Nous avons détecté une nouvelle connexion à votre compte Chess.com "
            "Notification de connexion suspecte.</body></html>"
        )
        self.assertIsNone(_extract_code_or_link_from_text(alert_html))

        # Fresh signup: /home & /settings show no banner, /settings/change-email shows Confirm Your Email + Resend Email
        fake_reader = create_autospec(ac.ChessComReader, instance=True)
        fake_reader.evaluate_js.side_effect = [
            {"href": "https://www.chess.com/home", "needsVerify": False, "explicitlyVerifiedText": False, "onSettings": False, "hasSettingsUi": False, "isLoginOrRegister": False},
            None,  # window.location.href = '/settings'
            {"href": "https://www.chess.com/settings", "needsVerify": False, "explicitlyVerifiedText": False, "onSettings": True, "hasSettingsUi": True, "isLoginOrRegister": False},
            None,  # window.location.href = '/settings/change-email'
            {"href": "https://www.chess.com/settings/change-email", "needsVerify": True, "verifyButtonText": "Resend Email", "explicitlyVerifiedText": False, "onSettings": True, "hasSettingsUi": True, "isLoginOrRegister": False},
            {"clicked": True, "text": "Resend Email"},
            None,  # window.location.href = activation link
            {"href": "https://www.chess.com/home", "needsVerify": False, "explicitlyVerifiedText": True, "onSettings": False, "hasSettingsUi": False, "isLoginOrRegister": False},
        ]
        polls = iter([
            {"ok": False},
            {"ok": False},
            {"ok": False},
            {"ok": True, "link": "https://links.chess.com/ls/click?upn=u001.activate77"},
        ])
        with patch("account_creator.time.sleep", return_value=None):
            res = verify_chesscom_email_on_reader(
                fake_reader,
                lambda _: next(polls, {"ok": False}),
                "fresh@outlook.com",
                timeout_sec=10.0,
                require_active_confirmation=True,
            )
        self.assertTrue(res["ok"])
        self.assertTrue(res["verified"])
        self.assertEqual(res["proof"], "link")
        fake_reader.persist_session_cookies.assert_called_once_with(allow_phpsessid_only=True)

    def test_activate_account_clicks_green_button_handles_resend_error_and_background_finalize(self) -> None:
        from unittest.mock import create_autospec
        import account_creator as ac
        from account_creator import AccountCreationConfig, AccountCreationManager, verify_chesscom_email_on_reader
        from eldorado_api import SellerVault
        from email_reserve import EmailReserveStore, STATUS_CREATED

        # 1) /home/activate_account clicks "Activez votre compte" green button before verifying
        act_reader = create_autospec(ac.ChessComReader, instance=True)
        act_reader.evaluate_js.side_effect = [
            {"href": "https://www.chess.com/home", "needsVerify": True, "verifyButtonText": "Vérifiez votre mail", "onActivatePage": False, "isLoginOrRegister": False},
            None,  # window.location.href = link_val
            {"href": "https://www.chess.com/home/activate_account?user=NobleFork2192", "needsVerify": True, "verifyButtonText": "Activez votre compte", "onActivatePage": True, "hasCaptcha": False, "isLoginOrRegister": False},
            {"clicked": True, "text": "Activez votre compte"},
            {"href": "https://www.chess.com/home", "needsVerify": False, "explicitlyVerifiedText": True, "onActivatePage": False, "isLoginOrRegister": False},
        ]
        with patch("account_creator.time.sleep", return_value=None):
            act_res = verify_chesscom_email_on_reader(
                act_reader,
                lambda _: {"ok": True, "link": "https://links.chess.com/ls/click?upn=u001.act1"},
                "user@fmze.net",
                timeout_sec=10.0,
            )
        self.assertTrue(act_res["ok"])
        self.assertTrue(act_res["verified"])
        self.assertEqual(act_res["proof"], "link")

        # 2) Resend error ("Une erreur inconnue s'est produite") exits early without looping
        err_reader = create_autospec(ac.ChessComReader, instance=True)
        err_reader.evaluate_js.side_effect = [
            {"href": "https://www.chess.com/settings/change-email", "needsVerify": True, "verifyButtonText": "Renvoyer l'e-mail", "isLoginOrRegister": False},
            {"clicked": True, "text": "Renvoyer l'e-mail"},
            {"href": "https://www.chess.com/settings/change-email", "needsVerify": True, "hasResendError": True, "isLoginOrRegister": False},
        ]
        mono_vals = iter([0.0, 0.0, 3.0, 3.0])
        with patch("account_creator.time.sleep", return_value=None), \
             patch("account_creator.time.monotonic", side_effect=lambda: next(mono_vals, 5.0)):
            err_res = verify_chesscom_email_on_reader(err_reader, lambda _: {"ok": False}, "user@durovmail.com", timeout_sec=30.0)
        self.assertFalse(err_res["ok"])
        self.assertEqual(err_res["error"], "resend_rate_limited")

        # 3) background_finalize=True hands off immediately after creation without running email verify synchronously
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            (base / "browser_profiles" / "acc_bg").mkdir(parents=True)
            store = EmailReserveStore(base / "reserve.db")
            vault = SellerVault(base / "vault.json")
            store.import_text("bg1@fmze.net:MailPw9!")
            mgr = AccountCreationManager(store, vault, config=AccountCreationConfig(cooldown_sec=0.0))
            prep = mgr.reserve_and_prepare(profile_id="acc_bg", open_browser=False, verify_token=False)
            eid = prep["entry"]["id"]

            bg_reader = create_autospec(ac.ChessComReader, instance=True)
            bg_reader.connect.return_value = True
            bg_reader.evaluate_js.return_value = {"stage": "logged_in", "username": "FastChain1"}
            with patch.object(ac, "_find_cdp_port_owning_dir", return_value=9240), \
                 patch.object(ac, "ChessComReader", return_value=bg_reader), \
                 patch.object(mgr, "ensure_chesscom_email_verified") as mock_inline_v, \
                 patch("account_creator.time.sleep", return_value=None):
                out = mgr.drive_registration_until_done(
                    base_dir=base,
                    entry_id=eid,
                    profile_id="acc_bg",
                    profile_rel_dir="browser_profiles/acc_bg",
                    email="bg1@fmze.net",
                    chess_password=prep["chess_password"],
                    initial_username="FastChain1",
                    timeout_sec=20.0,
                    background_finalize=True,
                )
            self.assertTrue(out["ok"])
            self.assertTrue(out["deferred_verify"])
            mock_inline_v.assert_not_called()
            self.assertEqual(store.get_entry(eid)["status"], STATUS_CREATED)

    def test_fresh_800_1500_highest_elo_first_and_custom_logo_resolution(self) -> None:
        from eldorado_api import (
            DEFAULT_OFFER_LOGO,
            generate_offer_draft,
            resolve_offer_logo_path,
            suggest_price_for_elo,
            verify_account_ranks_ready,
        )
        from account_creator import build_register_step_js

        self.assertEqual(suggest_price_for_elo(800), 0.98)
        self.assertEqual(suggest_price_for_elo(1500), 1.28)
        self.assertEqual(suggest_price_for_elo(1338), 1.28)

        # Bullet highest displayed first, keeping Rapid 2000+ when Blitz >= 2000
        d_bu = generate_offer_draft(
            profile={"id": "acc_bu", "username": "BulletTop"},
            badge={
                "modes": [
                    {"code": "B", "label": "Blitz", "rating": 2040},
                    {"code": "Bu", "label": "Bullet", "rating": 2180},
                    {"code": "R", "label": "Rapid", "rating": 1950},
                ]
            },
            vault_acc={"chess_email": "bu@firstmail.ltd", "chess_password": "pw", "mail_password": "mpw"},
            el_defaults={"currency": "USD"},
        )
        self.assertEqual(
            d_bu["title"],
            "Chess.com 2100+ Bullet · 2000+ Blitz · Rapid 2000+",
        )
        self.assertNotIn("Instant Delivery", d_bu["title"])
        self.assertLess(d_bu["description"].index("🏆 Bullet rating: 2180"), d_bu["description"].index("🏆 Blitz rating: 2040"))

        # Fresh 800 ($0.05) and Fresh 1500 ($0.10) use concise Fresh SEO title (no Instant Delivery)
        self.assertEqual(suggest_price_for_elo(800, fresh=True), 0.05)
        self.assertEqual(suggest_price_for_elo(1500, fresh=True), 0.10)
        d_800 = generate_offer_draft(
            profile={"id": "acc_f800", "username": "Fresh800"},
            badge={},
            vault_acc={"chess_email": "f800@firstmail.ltd", "chess_password": "pw", "mail_password": "mpw", "fresh_account": True, "initial_elo": 800},
            el_defaults={"currency": "USD"},
        )
        self.assertEqual(d_800["price"], 0.05)
        self.assertTrue(d_800["title"].startswith("Chess.com Fresh 800 ELO Account · "))
        self.assertNotIn("Instant Delivery", d_800["title"])
        self.assertIn("🏆 Blitz rating: 800 Elo", d_800["description"])
        self.assertIn("🏆 Bullet rating: 800 Elo", d_800["description"])
        self.assertIn("🏆 Rapid rating: 800 Elo", d_800["description"])

        d_1500 = generate_offer_draft(
            profile={"id": "acc_f1500", "username": "Fresh1500"},
            badge={},
            vault_acc={"chess_email": "f1500@firstmail.ltd", "chess_password": "pw", "mail_password": "mpw", "fresh_account": True, "initial_elo": 1500},
            el_defaults={"currency": "USD"},
        )
        self.assertEqual(d_1500["price"], 0.10)
        self.assertTrue(d_1500["title"].startswith("Chess.com Fresh 1500 ELO Account · "))
        self.assertNotIn("Instant Delivery", d_1500["title"])

        # Sub-2000 account that lost game #1 (allow_sub_2000_sell=True, fresh_account=False)
        # MUST NOT fabricate unplayed 1500 Bullet/Rapid ratings!
        d_sub = generate_offer_draft(
            profile={"id": "acc_233", "username": "SolidTempo6420"},
            badge={"modes": [{"code": "B", "label": "Blitz", "rating": 1343}]},
            vault_acc={
                "chess_email": "yvakvxtv@fmze.net",
                "chess_password": "pw",
                "mail_password": "mpw",
                "fresh_account": False,
                "allow_sub_2000_sell": True,
                "initial_elo": 1500,
                "blitz_elo": 1343,
                "bullet_elo": 1500,
                "rapid_elo": 1500,
            },
            el_defaults={"currency": "USD"},
        )
        self.assertEqual(d_sub["blitz_elo"], 1343)
        self.assertEqual(d_sub["bullet_elo"], 0)
        self.assertEqual(d_sub["rapid_elo"], 0)
        self.assertEqual(d_sub["price"], 0.08)
        self.assertTrue(d_sub["title"].startswith("Chess.com 1300+ Blitz Account · "))
        self.assertNotIn("1500", d_sub["title"])
        self.assertIn("🏆 Blitz rating: 1343 Elo", d_sub["description"])
        self.assertIn("🏆 Bullet rating: Unrated", d_sub["description"])
        self.assertIn("🏆 Rapid rating: Unrated", d_sub["description"])

        from eldorado_api import _resolve_account_elo_for_quota
        self.assertEqual(_resolve_account_elo_for_quota("p1", {"title": "Chess.com 2200+ Blitz · Rapid 2000+ · Full Email Access"}, {}), 2200)
        self.assertEqual(_resolve_account_elo_for_quota("p2", {"title": "♟️✨Chess Account ✨Blitz 2209 • Bullet 2100"}, {}), 2209)

        rk_fresh = verify_account_ranks_ready("Fresh800", {}, {"fresh_account": True, "initial_elo": 800}, require_goal_elo=True)
        self.assertTrue(rk_fresh["ok"])
        self.assertEqual(rk_fresh["blitz"], 800)

        # Skill level intermediate selects 3rd choice / intermediate instead of Tournoi
        js_inter = build_register_step_js("a@b.com", "pw", "u1", skill_level="intermediate")
        self.assertIn('"skillLevel": "intermediate"', js_inter)

        # Custom collaborator offer logo resolution falls back to default when untouched
        with tempfile.TemporaryDirectory() as tmp:
            tpath = Path(tmp)
            (tpath / "assets").mkdir()
            def_res = resolve_offer_logo_path(tpath)
            self.assertEqual(def_res.name, "offer_logo.jpg")
            (tpath / "assets" / "custom_offer_logo.png").write_bytes(b"png")
            self.assertEqual(resolve_offer_logo_path(tpath).name, "custom_offer_logo.png")

            # Live SellerVault reload across independent instances: external write isn't clobbered
            v_app = SellerVault(tpath / "seller_vault.json")
            v_app.save_account("acc_201", {"username": "PureFile7513", "status": "listed", "offer_id": "off_201"})
            v_other = SellerVault(tpath / "seller_vault.json")
            v_other.save_account("acc_201", {"status": "sold", "offer_id": ""})
            self.assertTrue(v_app.sync_if_changed())
            self.assertEqual(v_app.get_account("acc_201")["status"], "sold")
            # Subsequent write to another account must NOT overwrite acc_201 back to listed
            v_app.save_account("acc_202", {"username": "OtherUser", "status": "ready"})
            v_verify = SellerVault(tpath / "seller_vault.json")
            self.assertEqual(v_verify.get_account("acc_201")["status"], "sold")

    def test_fresh_dual_mix_queue_bundle_stock_sync_and_removal(self) -> None:
        from app import ChessAssistantWindow

        # 1. Mixed 10x 800 + 10x 1500 queue interleaves cleanly to 20 total items
        q = ChessAssistantWindow._build_creator_skill_queue({"count_800": 10, "count_1500": 10})
        self.assertEqual(len(q), 20)
        self.assertEqual(q.count("tournament"), 10)
        self.assertEqual(q.count("intermediate"), 10)
        self.assertEqual(q[:4], ["tournament", "intermediate", "tournament", "intermediate"])

        # Legacy batch_count + skill_level still works
        q_leg = ChessAssistantWindow._build_creator_skill_queue({"batch_count": 3, "skill_level": "intermediate"})
        self.assertEqual(q_leg, ["intermediate", "intermediate", "intermediate"])

        # 2. Bundle 2-offer flow: 1st Fresh 800 creates offer, 2nd adds secret-detail + resumes if Paused
        with tempfile.TemporaryDirectory() as tmp:
            vault = SellerVault(Path(tmp) / "v.json")
            vault.update_eldorado({
                "client_id": "cid",
                "client_secret": "sec",
                "access_token": "tok",
                "token_expires_at": 9999999999.0,
                "cached_offer_image": {"smallImage": "s.png", "largeImage": "l.png", "originalSizeImage": "o.png"},
            })
            api = EldoradoApiClient(vault)

            # Consolidated bundle title stays fixed & deterministic
            d1 = generate_offer_draft(
                {"id": "p_f1", "username": "FreshOne800"},
                {},
                {"chess_email": "f1@fm.com", "chess_password": "pw1", "mail_password": "mp1", "fresh_account": True, "fresh_bundle": True, "initial_elo": 800},
                {"currency": "USD"},
            )
            self.assertEqual(d1["title"], "Chess.com 800 ELO Fresh Account · All Modes 800 · Full Access")
            self.assertEqual(d1["price"], 0.05)

            d2 = generate_offer_draft(
                {"id": "p_f2", "username": "FreshTwo800"},
                {},
                {"chess_email": "f2@fm.com", "chess_password": "pw2", "mail_password": "mp2", "fresh_account": True, "fresh_bundle": True, "initial_elo": 800},
                {"currency": "USD"},
            )
            self.assertEqual(d1["title"], d2["title"])

            calls = []
            sec_details_remote = []

            def _fake_api(method, path, payload=None, params=None):
                calls.append((method, path, payload))
                if method == "GET" and path == "/api/v1/account-management/me/offers":
                    st = (params or {}).get("offerState")
                    if sec_details_remote and st == "Paused":
                        return {"ok": True, "data": {"results": [{"id": "bundle-800-oid", "offerState": "Paused", "details": {"offerTitle": d1["title"]}}]}}
                    return {"ok": True, "data": {"results": []}}
                if method == "POST" and path == "/api/v1/account-management/me/offers":
                    sd = payload["accountDeliveryDetails"][0]
                    sec_details_remote.append({"id": "det-1", "structuredDetails": sd})
                    return {"ok": True, "data": {"id": "bundle-800-oid"}}
                if method == "GET" and path == "/api/v1/account-management/me/offers/bundle-800-oid/secret-details":
                    return {"ok": True, "data": list(sec_details_remote)}
                if method == "POST" and path == "/api/v1/account-management/me/offers/bundle-800-oid/secret-details":
                    sd = payload["structuredDetails"]
                    sec_details_remote.append({"id": "det-2", "structuredDetails": sd})
                    return {"ok": True, "data": {"id": "det-2"}}
                if method == "PUT" and path == "/api/v1/account-management/me/offers/bundle-800-oid/resume":
                    return {"ok": True, "data": {}}
                if method == "DELETE" and path == "/api/v1/account-management/me/offers/bundle-800-oid/secret-details/det-1":
                    sec_details_remote[:] = [x for x in sec_details_remote if x["id"] != "det-1"]
                    return {"ok": True, "data": {}}
                raise AssertionError(f"Unexpected call: {method} {path}")

            with patch.object(api, "call_api", side_effect=_fake_api):
                r1 = api.create_or_add_fresh_bundle_offer(d1, 800)
                self.assertTrue(r1["ok"])
                self.assertTrue(r1["created_new_bundle"])
                self.assertEqual(r1["offer_id"], "bundle-800-oid")
                self.assertEqual(r1["account_detail_id"], "det-1")

                r2 = api.create_or_add_fresh_bundle_offer(d2, 800)
                self.assertTrue(r2["ok"])
                self.assertTrue(r2["bundled"])
                self.assertEqual(r2["offer_id"], "bundle-800-oid")
                self.assertEqual(r2["account_detail_id"], "det-2")
                self.assertTrue(any(m == "PUT" and p.endswith("/resume") for m, p, _ in calls))

                vault.save_account("p_f1", {"username": "FreshOne800", "chess_email": "f1@fm.com", "status": "listed", "offer_id": "bundle-800-oid", "account_detail_id": "det-1", "fresh_bundle": True})
                vault.save_account("p_f2", {"username": "FreshTwo800", "chess_email": "f2@fm.com", "status": "listed", "offer_id": "bundle-800-oid", "account_detail_id": "det-2", "fresh_bundle": True})

                # Removing p_f1 deletes ONLY det-1, NOT the whole bundle offer!
                rem = api.remove_active_offer_for_account(vault.get_account("p_f1"))
                self.assertTrue(rem["ok"])
                self.assertEqual(rem["action"], "deleted_detail")
                self.assertFalse(any(m == "DELETE" and p == "/api/v1/account-management/me/offers/bundle-800-oid" for m, p, _ in calls))

            # 3. Order sync marks ONLY delivered credential in a 2-stock bundle sold; surviving slot stays listed
            sec_sync_items = [
                {"id": "det-2", "structuredDetails": {"accountDetails": {"accountLogin": "f2@fm.com"}, "emailDetails": {"emailLogin": "f2@fm.com"}}}
            ]
            def _fake_sync_api(method, path, payload=None, params=None):
                if path == "/api/v1/orders/me/seller/orders":
                    return {
                        "ok": True,
                        "data": {
                            "results": [
                                {
                                    "id": "ord-bundle-1",
                                    "offerId": "bundle-800-oid",
                                    "state": {"state": "Delivered"},
                                    "orderAccountDetails": [{"accountDetails": {"accountLogin": "f1@fm.com"}, "emailDetails": {"emailLogin": "f1@fm.com"}}],
                                }
                            ],
                            "nextPageCursor": None,
                        },
                    }
                if path == "/api/v1/account-management/me/offers":
                    return {
                        "ok": True,
                        "data": {"results": [{"id": "bundle-800-oid", "offerState": "Active", "offerTitle": d1["title"]}]},
                    }
                if path == "/api/v1/account-management/me/offers/bundle-800-oid/secret-details":
                    return {"ok": True, "data": sec_sync_items}
                return {"ok": True, "data": {}}

            with patch.object(api, "call_api", side_effect=_fake_sync_api):
                res_sync = api.sync_orders_with_vault_and_reserve([
                    {"id": "p_f1", "username": "FreshOne800"},
                    {"id": "p_f2", "username": "FreshTwo800"},
                ])
            self.assertTrue(res_sync["ok"])
            self.assertEqual(vault.get_account("p_f1")["status"], "sold")
            self.assertEqual(vault.get_account("p_f1")["eldorado_order_id"], "ord-bundle-1")
            self.assertEqual(vault.get_account("p_f2")["status"], "listed")

    def test_g2g_reserve_80_20_split_per_bracket_ignores_bans(self):
        from app import ChessAssistantWindow
        from config import AppConfig

        with tempfile.TemporaryDirectory() as tmp:
            vault = SellerVault(Path(tmp) / "vault.json")
            # Seed 2 banned accounts AND 10 historical Eldorado accounts (must NOT cause catch-up!)
            for i in range(2):
                vault.save_account(f"ban_{i}", {"username": f"Ban{i}", "blitz_elo": 2050, "banned": True, "status": "ready"})
            for i in range(10):
                vault.save_account(f"old_{i}", {"username": f"Old{i}", "blitz_elo": 2050, "status": "listed", "last_listed_at": "2026-12-20T10:00:00"})

            class _StubSale:
                def __init__(self, v):
                    self.vault = v

            class _StubWin:
                def __init__(self, v):
                    self.cfg = AppConfig(
                        autopilot_g2g_reserve_enabled=True,
                        autopilot_g2g_reserve_pct=20,
                        autopilot_g2g_split_since="2026-12-29T00:00:00",
                    )
                    self._sale_server = _StubSale(v)

                def _get_profile_entry(self, pid):
                    return {"id": pid, "username": f"User_{pid}"}

                def _build_sale_statuses(self):
                    return {}

            win = _StubWin(vault)
            routed = []
            for idx in range(1, 11):
                pid = f"p_{idx}"
                should_g2g, tier = ChessAssistantWindow._should_route_to_g2g_reserve(win, pid, 2040)
                self.assertEqual(tier, "2000")
                if should_g2g:
                    out = ChessAssistantWindow._lock_account_for_g2g_sale(
                        win, pid, canon_elo=2040, tier_key=tier, rank_res={"blitz": 2040}
                    )
                    self.assertTrue(out["g2g_reserved"])
                    self.assertTrue(vault.get_account(pid)["g2g_reserved"])
                    self.assertEqual(vault.get_account(pid)["g2g_status"], "ready")
                    self.assertNotEqual(vault.get_account(pid).get("status"), "listed")
                    routed.append("g2g")
                else:
                    vault.save_account(pid, {
                        "username": f"User_{pid}",
                        "blitz_elo": 2040,
                        "status": "listed",
                        "last_listed_at": "2026-12-29T08:00:00",
                    })
                    routed.append("eldorado")
            # Exact 80/20 cadence: #1..#4 -> Eldorado, #5 -> G2G, #6..#9 -> Eldorado, #10 -> G2G
            self.assertEqual(routed, ["eldorado"] * 4 + ["g2g"] + ["eldorado"] * 4 + ["g2g"])
            # Disabled -> False; 100% -> True
            win.cfg.autopilot_g2g_reserve_enabled = False
            self.assertFalse(ChessAssistantWindow._should_route_to_g2g_reserve(win, "p_11", 2040)[0])
            win.cfg.autopilot_g2g_reserve_enabled = True
            win.cfg.autopilot_g2g_reserve_pct = 0
            self.assertFalse(ChessAssistantWindow._should_route_to_g2g_reserve(win, "p_11", 2040)[0])
            win.cfg.autopilot_g2g_reserve_pct = 100
            self.assertTrue(ChessAssistantWindow._should_route_to_g2g_reserve(win, "p_11", 2040)[0])
            # Sub-2000 (1300+ opening loss, Fresh) ALWAYS go to Eldorado, even at 100% G2G
            self.assertFalse(ChessAssistantWindow._should_route_to_g2g_reserve(win, "p_1300", 1340)[0])
            vault.save_account("p_open_loss", {"username": "Loss1", "blitz_elo": 2010, "allow_sub_2000_sell": True})
            self.assertFalse(ChessAssistantWindow._should_route_to_g2g_reserve(win, "p_open_loss", 2010)[0])
            vault.save_account("p_fresh", {"username": "Fresh1", "blitz_elo": 1500, "fresh_account": True})
            self.assertFalse(ChessAssistantWindow._should_route_to_g2g_reserve(win, "p_fresh", 1500)[0])

    def test_fresh_bundle_never_creates_duplicate_offer_on_api_error(self):
        with tempfile.TemporaryDirectory() as tmp:
            vault = SellerVault(Path(tmp) / "vault.json")
            vault.update_eldorado({"fresh_bundle_offers": {"800": "existing-800-oid"}})
            api = EldoradoApiClient(vault)
            draft = {
                "username": "FreshDupTest",
                "chess_login": "fdup@fm.com",
                "chess_email": "fdup@fm.com",
                "chess_password": "pw",
                "mail_password": "mpw",
                "title": "Chess.com 800 ELO Fresh Account · All Modes 800 · Full Access",
                "price": 0.05,
                "blitz_elo": 800,
                "fresh_bundle": True,
            }
            # 1) When offers listing fails transiently, stored bundle ID must be reused, and failed secret-details must NOT call create_account_offer
            with patch.object(api, "fetch_seller_offers_map", return_value={"ok": False, "error": "429"}), \
                 patch.object(api, "_find_matching_secret_detail_id", return_value=("", [])), \
                 patch.object(api, "call_api", return_value={"ok": False, "status_code": 500, "error": "boom"}), \
                 patch.object(api, "create_account_offer") as mock_create, \
                 patch("eldorado_api.time.sleep", return_value=None):
                res = api.create_or_add_fresh_bundle_offer(draft, 800)
            self.assertFalse(res["ok"])
            self.assertTrue(res.get("duplicate_prevented"))
            self.assertEqual(res.get("offer_id"), "existing-800-oid")
            mock_create.assert_not_called()

    def test_switch_online_handles_200_and_already_online_400(self):
        with tempfile.TemporaryDirectory() as tmp:
            vault = SellerVault(Path(tmp) / "vault.json")
            api = EldoradoApiClient(vault)
            # No credentials -> skipped cleanly
            self.assertTrue(api.switch_online().get("skipped"))
            vault.update_eldorado({"client_id": "cid", "client_secret": "csec"})
            with patch.object(api, "call_api", return_value={"ok": True, "status_code": 200}):
                r1 = api.switch_online()
            self.assertTrue(r1["ok"])
            self.assertFalse(r1["already_online"])
            with patch.object(api, "call_api", return_value={
                "ok": False,
                "status_code": 400,
                "error": "Could not switch offline mode. The user is already Online",
                "data": {"messages": ["Could not switch offline mode. The user is already Online"]},
            }):
                r2 = api.switch_online()
            self.assertTrue(r2["ok"])
            self.assertTrue(r2["already_online"])

    def test_g2g_fresh_1500_vs_800_realistic_detection(self):
        from g2g_browser import resolve_g2g_tier_key

        # Unplayed 1500 account with fresh_account=False preserves 1500 in draft and resolves to fresh_1500 (never fresh_800 or 1300)
        p_1500 = {"id": "acc_338", "username": "PureTempo9622", "label": "PureTempo9622"}
        v_1500 = {"initial_elo": 1500, "fresh_account": False, "g2g_status": "ready"}
        draft_1500 = generate_offer_draft(p_1500, {}, v_1500, {})
        self.assertEqual(draft_1500["blitz_elo"], 1500)
        self.assertEqual(draft_1500["best_elo"], 1500)
        self.assertEqual(draft_1500["initial_elo"], 1500)
        self.assertTrue(draft_1500["unplayed_fresh"])
        self.assertEqual(resolve_g2g_tier_key({**draft_1500, **v_1500}, {}), "fresh_1500")
        # Stale explicit g2g_tier="fresh_800" is overridden when starting ELO is 1500 and blitz is unplayed
        self.assertEqual(resolve_g2g_tier_key({"initial_elo": 1500, "blitz_elo": 0, "g2g_tier": "fresh_800"}, {}), "fresh_1500")
        self.assertEqual(resolve_g2g_tier_key({"initial_elo": 1500, "blitz_elo": 1500, "g2g_tier": "fresh_800"}, {}), "fresh_1500")
        # Unplayed 800 account still resolves to fresh_800
        self.assertEqual(resolve_g2g_tier_key({"initial_elo": 800, "fresh_account": False, "blitz_elo": 0}, {}), "fresh_800")
        # Played account at 1500 (real badge games present) resolves to 1300, not fresh_1500
        played_badge = {"ratings": {"blitz": 1500}, "game_counts": {"blitz": 5}}
        self.assertEqual(resolve_g2g_tier_key({"initial_elo": 1500, "fresh_account": False, "blitz_elo": 1500}, played_badge), "1300")

    def test_opening_loss_two_tier_bundles_at_008_usd(self):
        from eldorado_api import (
            OPENING_LOSS_PRICE,
            generate_offer_draft,
            opening_loss_bundle_tier,
            suggest_price_for_elo,
        )

        self.assertEqual(opening_loss_bundle_tier(1285), 1200)
        self.assertEqual(opening_loss_bundle_tier(1299), 1200)
        self.assertEqual(opening_loss_bundle_tier(1300), 1300)
        self.assertEqual(opening_loss_bundle_tier(1344), 1300)
        self.assertEqual(suggest_price_for_elo(1285, opening_loss=True), 0.08)
        self.assertEqual(suggest_price_for_elo(1344, opening_loss=True), 0.08)
        self.assertEqual(suggest_price_for_elo(1344, opening_loss=False), 1.28)
        self.assertEqual(suggest_price_for_elo(2040, opening_loss=True), 1.98)

        with tempfile.TemporaryDirectory() as tmp:
            vault = SellerVault(Path(tmp) / "vault.json")
            vault.update_eldorado({
                "client_id": "cid",
                "client_secret": "csec",
                "cached_offer_image": {"smallImage": "s.jpg", "largeImage": "l.jpg", "originalSizeImage": "o.jpg"},
            })
            api = EldoradoApiClient(vault)

            d12_a = generate_offer_draft(
                {"id": "p_12a", "username": "Loss12A"},
                {"modes": [{"code": "B", "label": "Blitz", "rating": 1285}]},
                {"chess_email": "l12a@fm.com", "chess_password": "pw", "mail_password": "mpw", "allow_sub_2000_sell": True, "opening_loss_bundle": True, "price": 1.28},
                {"currency": "USD"},
            )
            d12_b = generate_offer_draft(
                {"id": "p_12b", "username": "Loss12B"},
                {"modes": [{"code": "B", "label": "Blitz", "rating": 1297}]},
                {"chess_email": "l12b@fm.com", "chess_password": "pw", "mail_password": "mpw", "allow_sub_2000_sell": True, "opening_loss_bundle": True, "price": 1.28},
                {"currency": "USD"},
            )
            d13_a = generate_offer_draft(
                {"id": "p_13a", "username": "Loss13A"},
                {"modes": [{"code": "B", "label": "Blitz", "rating": 1332}]},
                {"chess_email": "l13a@fm.com", "chess_password": "pw", "mail_password": "mpw", "allow_sub_2000_sell": True, "opening_loss_bundle": True, "price": 1.28},
                {"currency": "USD"},
            )
            self.assertEqual(d12_a["title"], "Chess.com 1200+ Blitz Account · Full Email Access")
            self.assertEqual(d12_a["title"], d12_b["title"])
            self.assertEqual(d12_a["price"], OPENING_LOSS_PRICE)
            self.assertIn("🏆 Blitz rating: 1200+ Elo", d12_a["description"])
            self.assertNotIn("1285", d12_a["description"])
            self.assertEqual(d13_a["title"], "Chess.com 1300+ Blitz Account · Full Email Access")
            self.assertEqual(d13_a["price"], OPENING_LOSS_PRICE)
            self.assertIn("🏆 Blitz rating: 1300+ Elo", d13_a["description"])

            remote = {"1200": [], "1300": []}
            calls = []

            def _fake_api(method, path, payload=None, params=None):
                calls.append((method, path))
                if method == "GET" and path == "/api/v1/account-management/me/offers":
                    st = (params or {}).get("offerState")
                    res = []
                    if st == "Active":
                        if remote["1200"]:
                            res.append({"id": "ol-1200", "offerState": "Active", "details": {"offerTitle": d12_a["title"]}})
                        if remote["1300"]:
                            res.append({"id": "ol-1300", "offerState": "Active", "details": {"offerTitle": d13_a["title"]}})
                    return {"ok": True, "data": {"results": res}}
                if method == "POST" and path == "/api/v1/account-management/me/offers":
                    title = payload["details"]["offerTitle"]
                    tier = "1200" if "1200+" in title else "1300"
                    oid = f"ol-{tier}"
                    did = f"det-{tier}-1"
                    remote[tier].append({"id": did, "structuredDetails": payload["accountDeliveryDetails"][0]})
                    return {"ok": True, "data": {"id": oid}}
                if method == "GET" and path.endswith("/secret-details"):
                    tier = "1200" if "ol-1200" in path else "1300"
                    return {"ok": True, "data": list(remote[tier])}
                if method == "POST" and path.endswith("/secret-details"):
                    tier = "1200" if "ol-1200" in path else "1300"
                    did = f"det-{tier}-{len(remote[tier]) + 1}"
                    remote[tier].append({"id": did, "structuredDetails": payload["structuredDetails"]})
                    return {"ok": True, "data": {"id": did}}
                if method == "DELETE" and "/secret-details/" in path:
                    tier = "1200" if "ol-1200" in path else "1300"
                    did = path.rsplit("/", 1)[-1]
                    remote[tier][:] = [x for x in remote[tier] if x["id"] != did]
                    return {"ok": True, "data": {}}
                raise AssertionError(f"Unexpected call: {method} {path}")

            with patch.object(api, "call_api", side_effect=_fake_api):
                r1 = api.create_or_add_opening_loss_bundle_offer(d12_a, 1285)
                r2 = api.create_or_add_opening_loss_bundle_offer(d12_b, 1297)
                r3 = api.create_or_add_opening_loss_bundle_offer(d13_a, 1332)
                self.assertEqual(r1["offer_id"], "ol-1200")
                self.assertEqual(r2["offer_id"], "ol-1200")
                self.assertEqual(r2["stock_count"], 2)
                self.assertEqual(r3["offer_id"], "ol-1300")
                self.assertEqual(vault.snapshot()["eldorado"]["opening_loss_bundle_offers"], {"1200": "ol-1200", "1300": "ol-1300"})

                vault.save_account("p_12a", {"username": "Loss12A", "chess_email": "l12a@fm.com", "status": "listed", "offer_id": "ol-1200", "account_detail_id": "det-1200-1", "opening_loss_bundle": True})
                vault.save_account("p_12b", {"username": "Loss12B", "chess_email": "l12b@fm.com", "status": "listed", "offer_id": "ol-1200", "account_detail_id": "det-1200-2", "opening_loss_bundle": True})
                rem = api.remove_active_offer_for_account(vault.get_account("p_12a"))
                self.assertTrue(rem["ok"])
                self.assertEqual(rem["action"], "deleted_detail")
                self.assertFalse(any(m == "DELETE" and p == "/api/v1/account-management/me/offers/ol-1200" for m, p in calls))


if __name__ == "__main__":
    unittest.main()
