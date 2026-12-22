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
        self.assertEqual(
            draft["title"],
            "♟️✨Chess Account ✨Blitz 2058 • Bullet 2058 • Rapid 2000 - Instant Delivery⚡",
        )
        self.assertIn("2050–2100 Blitz Elo", draft["description"])
        self.assertIn("🏆 Blitz rating: 2058 Elo", draft["description"])
        self.assertIn("🏆 Bullet rating: 2058 Elo", draft["description"])
        self.assertIn("🏆 Rapid rating: 2000 Elo", draft["description"])
        self.assertLess(draft["description"].index("🏆 Blitz rating:"), draft["description"].index("🏆 Bullet rating:"))
        self.assertLess(draft["description"].index("🏆 Bullet rating:"), draft["description"].index("🏆 Rapid rating:"))
        self.assertNotIn("SampleUser", draft["description"])

        # Blitz-only badge at 2040 still derives Bullet=2040 and Rapid=2000
        draft_2040 = generate_offer_draft(
            profile={"id": "acc_13", "label": "Compte #13", "username": "BlitzOnlyUser"},
            badge={"banned": False, "modes": [{"code": "B", "label": "Blitz", "rating": 2040}]},
            vault_acc={"chess_email": "b2040@outlook.com", "chess_password": "pw", "mail_password": "mpw"},
            el_defaults={},
        )
        self.assertEqual(
            draft_2040["title"],
            "♟️✨Chess Account ✨Blitz 2040 • Bullet 2040 • Rapid 2000 - Instant Delivery⚡",
        )
        self.assertIn("🏆 Bullet rating: 2040 Elo", draft_2040["description"])
        self.assertIn("🏆 Rapid rating: 2000 Elo", draft_2040["description"])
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

    def test_suggest_price_for_elo_progressive_curve(self) -> None:
        from eldorado_api import suggest_price_for_elo

        self.assertEqual(suggest_price_for_elo(2000), 2.00)
        self.assertEqual(suggest_price_for_elo(2035), 2.00)
        self.assertEqual(suggest_price_for_elo(2050), 2.00)
        self.assertEqual(suggest_price_for_elo(2400), 8.00)
        self.assertGreater(suggest_price_for_elo(2500), 8.00)
        self.assertLessEqual(suggest_price_for_elo(1800), 2.00)
        # Strictly non-decreasing across 2000..2500
        vals = [suggest_price_for_elo(e) for e in range(2000, 2501, 25)]
        self.assertTrue(all(a <= b for a, b in zip(vals, vals[1:])))
        # generate_offer_draft auto-prices when no manual vault price is saved
        draft = generate_offer_draft(
            {"id": "acc_x", "username": "HighElo"},
            {"modes": [{"code": "B", "label": "Blitz", "rating": 2400}]},
            {},
            {"default_price": 19.99, "currency": "USD"},
        )
        self.assertEqual(draft["price"], 8.00)
        self.assertEqual(draft["suggested_price"], 8.00)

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


if __name__ == "__main__":
    unittest.main()
