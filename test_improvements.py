# Chess Assistant Pro - test_improvements.py
from __future__ import annotations

import io
import json
import sqlite3
import ssl
import sys
import tempfile
import threading
import unittest
import zipfile
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import requests

from account_creator import classify_registration_page_issue
from eldorado_api import EldoradoApiClient, SellerVault, generate_offer_draft
from email_reserve import (
    QUEUE_BANNED,
    QUEUE_GOAL_REACHED,
    QUEUE_QUEUED,
    STATUS_CREATED,
    STATUS_DELIVERED,
    STATUS_FAILED,
    STATUS_IN_PROGRESS,
    EmailReserveStore,
)
from game_tracker import fetch_chesscom_account_badge
from mail_providers import register_mail_provider, resolve_mail_provider_info
from sale_server import LocalSaleServer
import updater


class DpapiAndReserveRecoveryTests(unittest.TestCase):
    def test_secrets_are_encrypted_on_disk_and_decrypted_in_memory(self) -> None:
        if sys.platform != "win32":
            self.skipTest("DPAPI disk encryption only applies on Windows")
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            vault_path = base / "seller_vault.json"
            vault = SellerVault(vault_path)
            vault.update_eldorado({"client_id": "cid_1", "client_secret": "SuperSecretEl99!", "imap_password": "ImapAppPw!"})
            vault.save_account("acc_1", {
                "username": "TestBuyerAcc",
                "chess_email": "dpapi@proton.me",
                "chess_password": "ChessPassword1!",
                "mail_password": "MailPassword2!",
            })

            raw_disk = vault_path.read_text(encoding="utf-8")
            self.assertNotIn("SuperSecretEl99!", raw_disk)
            self.assertNotIn("ChessPassword1!", raw_disk)
            self.assertNotIn("MailPassword2!", raw_disk)
            self.assertNotIn("ImapAppPw!", raw_disk)
            self.assertIn("dpapi:", raw_disk)

            reloaded = SellerVault(vault_path)
            self.assertEqual(reloaded.snapshot()["eldorado"]["client_secret"], "SuperSecretEl99!")
            acc = reloaded.get_account("acc_1")
            self.assertEqual(acc["chess_password"], "ChessPassword1!")
            self.assertEqual(acc["mail_password"], "MailPassword2!")

            db_path = base / "reserve.db"
            store = EmailReserveStore(db_path)
            store.import_text("enc1@proton.me:HiddenReservePw9$")
            raw_con = sqlite3.connect(str(db_path))
            raw_pw = raw_con.execute("SELECT email_password FROM email_accounts WHERE email_norm = 'enc1@proton.me'").fetchone()[0]
            raw_con.close()
            self.assertTrue(raw_pw.startswith("dpapi:"))
            self.assertNotIn("HiddenReservePw9$", raw_pw)

            entry = store.get_entry("enc1@proton.me")
            self.assertEqual(entry["email_password"], "HiddenReservePw9$")
            self.assertEqual(store.reserve_next()["email_password"], "HiddenReservePw9$")

    def test_stale_in_progress_recovers_to_failed_never_available(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "reserve.db"
            store = EmailReserveStore(db_path)
            store.import_text("crashed@proton.me:MailPw1!\nfresh@proton.me:MailPw2!")
            claimed = store.reserve_next("acc_10")
            self.assertEqual(claimed["status"], STATUS_IN_PROGRESS)

            old_ts = (datetime.now() - timedelta(minutes=60)).isoformat(timespec="seconds")
            con = sqlite3.connect(str(db_path))
            con.execute("UPDATE email_accounts SET reserved_at = ? WHERE id = ?", (old_ts, claimed["id"]))
            con.commit()
            con.close()

            reloaded = EmailReserveStore(db_path)
            after = reloaded.get_entry(claimed["id"])
            self.assertEqual(after["status"], STATUS_FAILED)
            self.assertEqual(after["failure_reason"], "stale_in_progress_timeout")

            nxt = reloaded.reserve_next("acc_11")
            self.assertEqual(nxt["email"], "fresh@proton.me")
            reloaded.unlink_profile("acc_11")
            after_unlink = reloaded.get_entry(nxt["id"])
            self.assertEqual(after_unlink["status"], STATUS_FAILED)
            self.assertEqual(after_unlink["failure_reason"], "profile_deleted")
            self.assertEqual(after_unlink["profile_id"], "")


class UpdaterAtomicTests(unittest.TestCase):
    def _build_zip(self, files: dict[str, bytes]) -> bytes:
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w") as zf:
            for k, v in files.items():
                zf.writestr(f"repo-main/{k}", v)
        return buf.getvalue()

    def test_atomic_zip_preserves_protected_and_rolls_back_on_error(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            (base / "VERSION").write_text("1.0.4\n", encoding="utf-8")
            (base / "app.py").write_text("# old app", encoding="utf-8")
            (base / "settings.json").write_text('{"keep": true}', encoding="utf-8")

            good_zip = self._build_zip({
                "VERSION": b"1.0.5\n",
                "app.py": b"# new app",
                "settings.json": b"OVERWRITE_ATTEMPT",
            })
            updater._apply_zip_bytes_atomically(base, good_zip)
            self.assertEqual((base / "VERSION").read_text(encoding="utf-8").strip(), "1.0.5")
            self.assertEqual((base / "app.py").read_text(encoding="utf-8"), "# new app")
            self.assertEqual((base / "settings.json").read_text(encoding="utf-8"), '{"keep": true}')
            self.assertFalse((base / ".update_staging").exists())
            self.assertFalse((base / ".update_backup").exists())

            bad_zip = self._build_zip({
                "VERSION": b"1.0.6\n",
                "app.py": b"# broken app",
            })
            real_copy2 = updater.shutil.copy2
            calls = {"n": 0}

            def failing_copy2(src, dst, *a, **kw):
                calls["n"] += 1
                # Let backup succeed, fail when writing destination app.py (last file)
                if Path(dst).parent == base and Path(dst).name == "app.py":
                    raise OSError("Simulated disk error")
                return real_copy2(src, dst, *a, **kw)

            with patch("updater.shutil.copy2", side_effect=failing_copy2):
                with self.assertRaises(OSError):
                    updater._apply_zip_bytes_atomically(base, bad_zip)

            self.assertEqual((base / "VERSION").read_text(encoding="utf-8").strip(), "1.0.5")
            self.assertEqual((base / "app.py").read_text(encoding="utf-8"), "# new app")


class EldoradoOrdersAndBadgeTests(unittest.TestCase):
    def test_first_account_offer_requires_cached_image_cleanly(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            vault = SellerVault(Path(tmp) / "vault.json")
            vault.update_eldorado({
                "client_id": "cid",
                "client_secret": "sec",
                "access_token": "tok",
                "token_expires_at": 9999999999.0,
            })
            api = EldoradoApiClient(vault)
            empty_offers = MagicMock(ok=True, status_code=200)
            empty_offers.json.return_value = {"results": []}
            with patch("eldorado_seller.requests.request", return_value=empty_offers):
                res = api.create_account_offer({"title": "t", "description": "d", "price": 20})
            self.assertFalse(res["ok"])
            self.assertTrue(res.get("needs_browser_image"))

    def test_orders_sync_and_delivered_route_sync_vault_and_reserve(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            srv = LocalSaleServer(
                get_profiles_fn=lambda: [
                    {"id": "acc_1", "label": "Compte #1", "username": "BuyerPlay1"},
                    {"id": "acc_2", "label": "Compte #2", "username": "ManualDeliver2"},
                ],
                get_badges_fn=lambda: {},
                base_dir=base,
            )
            srv.vault.update_eldorado({
                "client_id": "cid",
                "client_secret": "sec",
                "access_token": "tok",
                "token_expires_at": 9999999999.0,
            })
            srv.reserve.import_text("buyer1@proton.me:MailPw1!\nmanual2@proton.me:MailPw2!")
            e1 = srv.reserve.reserve_next("acc_1")
            e2 = srv.reserve.reserve_next("acc_2")
            srv.creator.confirm_created(e1["id"], "acc_1", "BuyerPlay1", "ChessPw1!")
            srv.creator.confirm_created(e2["id"], "acc_2", "ManualDeliver2", "ChessPw2!")
            srv.vault.save_account("acc_1", {"status": "listed", "offer_id": "offer-111"})

            mock_orders = MagicMock(ok=True, status_code=200)
            mock_orders.json.return_value = {
                "results": [
                    {
                        "id": "ORD-8801",
                        "offerId": "offer-111",
                        "orderState": "Completed",
                        "completedDate": "2026-12-17T01:00:00",
                    },
                    {
                        "id": "ORD-CANCEL",
                        "offerId": "offer-999",
                        "orderState": "Cancelled",
                        "deliveryDetails": {"emailLogin": "manual2@proton.me"},
                    },
                ]
            }
            with patch("eldorado_seller.requests.request", return_value=mock_orders):
                sync_res = srv.sync_eldorado_orders()
            self.assertTrue(sync_res["ok"])
            self.assertEqual(sync_res["updated_count"], 1)
            self.assertEqual(srv.vault.get_account("acc_1")["status"], "sold")
            self.assertEqual(srv.vault.get_account("acc_1")["eldorado_order_id"], "ORD-8801")
            self.assertEqual(srv.reserve.get_entry(e1["id"])["status"], STATUS_DELIVERED)
            # Cancelled order must not mark acc_2 sold
            self.assertEqual(srv.reserve.get_entry(e2["id"])["status"], STATUS_CREATED)

            # /api/reserve/delivered must also promote acc_2 in vault
            url = srv.start()
            try:
                base_url, tok = url.split("?token=")
                r = requests.post(
                    f"{base_url}api/reserve/delivered",
                    headers={"X-Sale-Token": tok},
                    json={"entry_id": e2["id"], "order_id": "ORD-MAN-2"},
                    timeout=3,
                ).json()
                self.assertTrue(r["ok"])
                self.assertEqual(srv.vault.get_account("acc_2")["status"], "sold")
                self.assertEqual(srv.vault.get_account("acc_2")["eldorado_order_id"], "ORD-MAN-2")
            finally:
                srv.stop()

    def test_badge_captures_last_online_and_verify_issue_classifier(self) -> None:
        self.assertEqual(classify_registration_page_issue("Please check your inbox and verify your email"), "email_verify_required")

        p_resp = MagicMock(ok=True, status_code=200)
        p_resp.json.return_value = {
            "status": "basic",
            "last_online": 1797441724,
            "url": "https://www.chess.com/member/buyercheck",
        }
        s_resp = MagicMock(ok=True, status_code=200)
        s_resp.json.return_value = {"chess_blitz": {"last": {"rating": 2042}}}
        with patch("game_tracker.requests.get", side_effect=[p_resp, s_resp]):
            badge = fetch_chesscom_account_badge("BuyerCheck")
        self.assertFalse(badge["banned"])
        self.assertEqual(badge["last_online"], 1797441724)
        self.assertEqual(badge["profile_url"], "https://www.chess.com/member/buyercheck")
        self.assertEqual(badge["ratings"]["blitz"], 2042)


class AppQueueAndDeleteTests(unittest.TestCase):
    def test_pick_next_autopilot_profile_skips_banned_sold_and_target_reached(self) -> None:
        import app as app_mod
        from config import AppConfig

        cfg = AppConfig(
            autopilot_time_control="10",
            autopilot_target_elo=2000,
            autopilot_smart_quota_allocation=False,
            browser_profiles=[
                {"id": "default", "label": "Main", "username": "MainUser", "dir": "browser_profile"},
                {"id": "acc_done", "label": "#1", "username": "DoneUser", "dir": "browser_profiles/acc_done"},
                {"id": "acc_ban", "label": "#2", "username": "BanUser", "dir": "browser_profiles/acc_ban"},
                {"id": "acc_sold", "label": "#3", "username": "SoldUser", "dir": "browser_profiles/acc_sold"},
                {"id": "acc_high", "label": "#4", "username": "HighUser", "dir": "browser_profiles/acc_high"},
                {"id": "acc_next", "label": "#5", "username": "NextUser", "dir": "browser_profiles/acc_next"},
            ],
        )
        fake_win = SimpleNamespace(
            cfg=cfg,
            _autopilot_workers={},
            _build_sale_statuses=lambda: {"acc_sold": "sold"},
            _get_badges_snapshot=lambda: {
                "doneuser": {"banned": False, "ratings": {"rapid": 1500}},
                "banuser": {"banned": True, "ratings": {}},
                "solduser": {"banned": False, "ratings": {"rapid": 1900}},
                "highuser": {"banned": False, "ratings": {"rapid": 2050}},
                "nextuser": {"banned": False, "ratings": {"rapid": 1650}},
            },
        )
        nxt = app_mod.ChessAssistantWindow._pick_next_autopilot_profile(fake_win, exclude_pid="acc_done")
        self.assertEqual(nxt, "acc_next")
        # If switching target time control to Blitz ("3"), HighUser has no blitz rating yet so becomes eligible
        cfg.autopilot_time_control = "3"
        self.assertEqual(app_mod.ChessAssistantWindow._pick_next_autopilot_profile(fake_win, exclude_pid="acc_done"), "acc_high")


class HeadlessReliabilityTests(unittest.TestCase):
    def test_headless_launch_applies_stealth_before_navigating_and_drains_mouse_acks(self) -> None:
        from board_reader import ChessComReader

        with tempfile.TemporaryDirectory() as tmp:
            reader = ChessComReader()
            calls: list[tuple] = []

            fake_ws = MagicMock()
            fake_ws.recv.side_effect = ['{"id": 1, "result": {}}', TimeoutError("empty")]

            reader._ws = fake_ws
            reader._connected = True
            reader._is_headless = True
            reader._cdp_dispatch_mouse("mouseMoved", 400.0, 500.0, wait_ack=False)
            self.assertGreaterEqual(fake_ws.recv.call_count, 1)

            reader2 = ChessComReader()
            with patch("board_reader._find_chrome_executable", return_value=("chrome.exe", "chrome")), \
                    patch("board_reader._detect_chrome_version", return_value="158.0.0.0"), \
                    patch("board_reader._find_cdp_port_owning_dir", return_value=None), \
                    patch("board_reader.subprocess.Popen") as popen_mock, \
                    patch.object(reader2, "attach_cdp", side_effect=lambda u: calls.append(("attach", u))), \
                    patch.object(reader2, "navigate", side_effect=lambda u: calls.append(("nav", u)) or True), \
                    patch("board_reader.requests.get", side_effect=ConnectionError("not running")):
                ch = reader2.launch_stealth_browser(
                    url="https://www.chess.com/play/online",
                    profile_dir=Path(tmp) / "p1",
                    headless=True,
                    cdp_port=9239,
                )
            self.assertEqual(ch, "chrome")
            popen_args = popen_mock.call_args.args[0]
            self.assertIn("about:blank", popen_args[-1])
            self.assertIn("--disable-ipc-flooding-protection", popen_args)
            self.assertIn("--mute-audio", popen_args)
            self.assertEqual(calls, [("attach", "http://127.0.0.1:9239"), ("nav", "https://www.chess.com/play/online")])

            # Visible Chrome launch also passes --mute-audio by default
            popen_mock.reset_mock()
            with (
                patch("board_reader.requests.get", side_effect=OSError("no cdp yet")),
                patch("board_reader._find_cdp_port_owning_dir", return_value=None),
                patch("board_reader._find_chrome_executable", return_value=("C:/Chrome/chrome.exe", "chrome")),
                patch("board_reader._detect_chrome_version", return_value="132.0.0.0"),
                patch("board_reader.subprocess.Popen", popen_mock),
                patch.object(reader2, "attach_cdp", return_value=None),
            ):
                reader2.launch_stealth_browser(
                    url="https://www.chess.com/play/online",
                    profile_dir=Path(tmp) / "p_vis",
                    headless=False,
                    cdp_port=9240,
                )
            vis_args = popen_mock.call_args.args[0]
            self.assertIn("--mute-audio", vis_args)

    def test_autopilot_relaunch_and_viewport_scroll_guard(self) -> None:
        from autopilot import AutopilotWorker
        from config import AppConfig

        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            with patch("autopilot.ChessComReader"), patch("autopilot.UnifiedEngineService"):
                worker = AutopilotWorker(
                    base,
                    AppConfig(autopilot_headless=True),
                    {"id": "acc_h", "username": "HeadlessUser", "dir": "browser_profiles/acc_h"},
                    lambda st: None,
                    lambda line, kind: None,
                    cdp_port=9238,
                )
            worker.reader.attach_cdp.side_effect = RuntimeError("connection lost")
            worker.reader.is_connected.return_value = True
            with patch("autopilot.close_cdp_browser") as close_mock:
                ok = worker._ensure_cdp_or_relaunch("https://www.chess.com/game/live/12345")
            self.assertTrue(ok)
            close_mock.assert_called_once()
            worker.reader.launch_stealth_browser.assert_called_once()
            kwargs = worker.reader.launch_stealth_browser.call_args.kwargs
            self.assertTrue(kwargs["headless"])
            self.assertEqual(kwargs["url"], "https://www.chess.com/game/live/12345")

            # Verify _click_dom_rect skips clicking while scrolling off-viewport buttons
            worker.reader.scroll_y_into_viewport.return_value = True
            self.assertFalse(worker._click_dom_rect({"x": 500, "y": 1150}))
            worker.reader.human_cdp_click.assert_not_called()
            worker.reader.scroll_y_into_viewport.return_value = False
            self.assertTrue(worker._click_dom_rect({"x": 500, "y": 600}))
            worker.reader.human_cdp_click.assert_called_once()

    def test_delete_browser_profile_stops_worker_and_cleans_reserve_and_vault(self) -> None:
        import app as app_mod
        from config import AppConfig

        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            pdir = base / "browser_profiles" / "acc_del"
            pdir.mkdir(parents=True)
            (pdir / "dummy.txt").write_text("locked-sim", encoding="utf-8")

            reserve = EmailReserveStore(base / "reserve.db")
            vault = SellerVault(base / "vault.json")
            reserve.import_text("del@proton.me:DelPw1!")
            claimed = reserve.reserve_next("acc_del")
            vault.save_account("acc_del", {"chess_email": "del@proton.me", "status": "ready"})

            stopped = {"called": False, "joined": False}

            class _FakeWorker:
                state = SimpleNamespace(running=True)
                _active_cdp_port = 0

                def stop(self):
                    stopped["called"] = True

                def join(self, timeout=2.5):
                    stopped["joined"] = True

            cfg = AppConfig(
                active_browser_profile="acc_del",
                browser_profiles=[
                    {"id": "default", "label": "Main", "username": "", "dir": "browser_profile"},
                    {"id": "acc_del", "label": "Del", "username": "DelUser", "dir": "browser_profiles/acc_del"},
                ],
            )
            fake_srv = SimpleNamespace(reserve=reserve, vault=vault)
            emitted: list[dict] = []
            fake_win = SimpleNamespace(
                cfg=cfg,
                _autopilot_workers={"acc_del": _FakeWorker()},
                _ap_states={"acc_del": {"running": True}},
                _ap_logs={"acc_del": [{"line": "x"}]},
                _queue_advanced_for={"acc_del"},
                _sale_server=fake_srv,
                _emit_js=lambda msg: emitted.append(msg),
                _emit_browser_profiles=lambda: None,
                _build_sale_statuses=lambda: {},
                _build_sale_details=lambda: {},
                emit_reserve_state=lambda: None,
                select_browser_profile=lambda pid: setattr(cfg, "active_browser_profile", pid),
            )
            with patch.object(app_mod, "BASE_DIR", base), patch.object(app_mod, "save_config"):
                app_mod.ChessAssistantWindow.delete_browser_profile(fake_win, "acc_del")

            self.assertTrue(stopped["called"])
            self.assertTrue(stopped["joined"])
            self.assertFalse(pdir.exists())
            self.assertNotIn("acc_del", fake_win._autopilot_workers)
            self.assertEqual(vault.get_account("acc_del"), {})
            after_res = reserve.get_entry(claimed["id"])
            self.assertEqual(after_res["status"], STATUS_FAILED)
            self.assertEqual(after_res["failure_reason"], "profile_deleted")
            self.assertEqual(after_res["profile_id"], "")


class PoolReloginBanSslProviderTests(unittest.TestCase):
    def test_multi_provider_registry_heals_stale_proton_url_on_outlook(self) -> None:
        info = resolve_mail_provider_info(
            email="player123@outlook.com",
            stored_provider="",
            stored_url="https://mail.proton.me/",
            default_provider="outlook",
        )
        self.assertEqual(info["provider"], "outlook")
        self.assertEqual(info["provider_url"], "https://outlook.live.com/")

        register_mail_provider(
            provider_id="custommail",
            label="Custom Mail",
            domains=("custommail.example",),
            webmail_url="https://webmail.custommail.example/",
        )
        custom_info = resolve_mail_provider_info(email="u@custommail.example")
        self.assertEqual(custom_info["provider"], "custommail")
        self.assertEqual(custom_info["provider_url"], "https://webmail.custommail.example/")

        draft = generate_offer_draft(
            profile={"id": "acc_o", "label": "Compte #O", "username": "OutlookChess"},
            badge={"banned": False, "modes": [{"code": "B", "label": "Blitz", "rating": 2010}]},
            vault_acc={
                "chess_email": "player123@outlook.com",
                "mail_provider_url": "https://mail.proton.me/",
                "additional_info": "https://mail.proton.me/",
                "auth_token": "tok_secret",
                "uuid_or_client_id": "11111111-2222-3333-4444-555555555555",
            },
            el_defaults={"default_mail_provider": "outlook"},
        )
        self.assertEqual(draft["mail_provider"], "outlook")
        self.assertEqual(draft["mail_provider_url"], "https://outlook.live.com/")
        self.assertEqual(draft["additional_info"], "https://outlook.live.com/")

    def test_updater_builds_verified_ssl_context_and_checks_version(self) -> None:
        ctx = updater._build_ssl_context()
        self.assertIsInstance(ctx, ssl.SSLContext)
        self.assertEqual(ctx.verify_mode, ssl.CERT_REQUIRED)
        self.assertTrue(ctx.check_hostname)

        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            (base / "VERSION").write_text("1.0.5\n", encoding="utf-8")
            with patch.object(updater, "_http_get_bytes", return_value=b"1.0.6\n"):
                upd = updater.check_for_update(base)
            self.assertEqual(upd, {"local": "1.0.5", "remote": "1.0.6"})

    def test_unlimited_concurrency_pool_skips_banned_and_goal_reached_accounts(self) -> None:
        import app as app_mod
        from config import AppConfig

        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            reserve = EmailReserveStore(base / "reserve.db")
            vault = SellerVault(base / "vault.json")
            vault.save_account("acc_ban", {"username": "BannedUser", "banned": True, "banned_reason": "manual_ban"})

            cfg = AppConfig(
                autopilot_max_concurrent=0,  # Unlimited
                autopilot_target_elo=2000,
                autopilot_time_control="10",
                autopilot_smart_quota_allocation=False,
                browser_profiles=[
                    {"id": "default", "label": "Main", "username": "", "dir": "browser_profile"},
                    {"id": "acc_1", "label": "#1", "username": "ClimbOne", "dir": "browser_profiles/acc_1"},
                    {"id": "acc_2", "label": "#2", "username": "ClimbTwo", "dir": "browser_profiles/acc_2"},
                    {"id": "acc_3", "label": "#3", "username": "ClimbThree", "dir": "browser_profiles/acc_3"},
                    {"id": "acc_done", "label": "#Done", "username": "Reached2050", "dir": "browser_profiles/acc_done"},
                    {"id": "acc_ban", "label": "#Ban", "username": "BannedUser", "dir": "browser_profiles/acc_ban"},
                ],
            )
            launched_pids: list[str] = []
            emitted: list[dict] = []
            fake_srv = SimpleNamespace(reserve=reserve, vault=vault)

            class _StubWin:
                def __init__(self) -> None:
                    self.cfg = cfg
                    self._sale_server = fake_srv
                    self._autopilot_workers = {}
                    self._ap_states = {}
                    self._ap_logs = {}
                    self._queue_advanced_for = set()
                    self._badges_lock = threading.Lock()
                    self._account_badges = {
                        "climbone": {"banned": False, "ratings": {"rapid": 1200}},
                        "climbtwo": {"banned": False, "ratings": {"rapid": 1400}},
                        "climbthree": {"banned": False, "ratings": {"rapid": 1600}},
                        "reached2050": {"banned": False, "ratings": {"rapid": 2050}},
                        "banneduser": {"banned": True, "ratings": {}},
                    }
                    self._pool_lock = threading.RLock()

                _get_profile_entry = app_mod.ChessAssistantWindow._get_profile_entry
                _build_sale_statuses = app_mod.ChessAssistantWindow._build_sale_statuses
                _get_badges_snapshot = app_mod.ChessAssistantWindow._get_badges_snapshot
                _lookup_profile_credentials = app_mod.ChessAssistantWindow._lookup_profile_credentials
                _is_profile_eligible_for_pool = app_mod.ChessAssistantWindow._is_profile_eligible_for_pool
                _get_eligible_queue_pids = app_mod.ChessAssistantWindow._get_eligible_queue_pids
                _build_pool_snapshot = app_mod.ChessAssistantWindow._build_pool_snapshot
                _emit_pool_state = app_mod.ChessAssistantWindow._emit_pool_state
                launch_autopilot_pool = app_mod.ChessAssistantWindow.launch_autopilot_pool

                def _emit_js(self, payload: dict) -> None:
                    emitted.append(payload)

                def _start_autopilot_worker_locked(self, pid: str) -> bool:
                    launched_pids.append(pid)
                    self._autopilot_workers[pid] = SimpleNamespace(
                        state=SimpleNamespace(running=True),
                        _active_cdp_port=9231 + len(launched_pids),
                    )
                    self._ap_states[pid] = {"running": True, "phase": "playing"}
                    return True

            win = _StubWin()
            snap = win._build_pool_snapshot()
            self.assertTrue(snap["unlimited"])
            self.assertEqual(snap["queued_pids"], ["acc_1", "acc_2", "acc_3"])
            self.assertEqual(snap["states_by_profile"]["acc_done"], QUEUE_GOAL_REACHED)
            self.assertEqual(snap["states_by_profile"]["acc_ban"], QUEUE_BANNED)

            with patch.object(app_mod, "BASE_DIR", base), patch.object(app_mod, "save_config"):
                cnt = win.launch_autopilot_pool()
            self.assertEqual(cnt, 3)
            self.assertEqual(launched_pids, ["acc_1", "acc_2", "acc_3"])

            # Verify finite concurrency limit > 0 stops strictly at limit
            launched_pids.clear()
            win._autopilot_workers.clear()
            win._ap_states.clear()
            win.cfg.autopilot_max_concurrent = 2
            with patch.object(app_mod, "BASE_DIR", base), patch.object(app_mod, "save_config"):
                cnt2 = win.launch_autopilot_pool()
            self.assertEqual(cnt2, 2)
            self.assertEqual(launched_pids, ["acc_1", "acc_2"])

    def test_auto_relogin_and_captcha_safety_and_manual_ban_api(self) -> None:
        from autopilot import AutopilotWorker
        from config import AppConfig

        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            cfg = AppConfig(autopilot_max_relogin_attempts=2)
            ban_reasons: list[str] = []
            with patch("autopilot.ChessComReader"), patch("autopilot.UnifiedEngineService"):
                worker = AutopilotWorker(
                    base,
                    cfg,
                    {"id": "acc_rel", "label": "Rel", "dir": "browser_profiles/acc_rel", "username": "RelUser"},
                    on_state=lambda st: None,
                    on_log=lambda l, k: None,
                    credentials_provider=lambda: {"chess_login": "rel@outlook.com", "chess_password": "ChessPw99!"},
                    on_ban_detected=lambda r: ban_reasons.append(r),
                )
            worker.reader.evaluate_js.side_effect = [
                {"hasCaptcha": False, "hasBanBanner": False, "username": "", "url": "https://www.chess.com/login"},
                {"ok": True, "state": "submitted"},
                {"hasCaptcha": False, "hasBanBanner": False, "username": "RelUser", "url": "https://www.chess.com/home"},
            ]
            with patch.object(worker, "_wait", return_value=False):
                out = worker._attempt_auto_relogin("inspect_stub")
            self.assertEqual(out, "logged_in")
            worker.reader.persist_session_cookies.assert_called_once()

            # Captcha must immediately halt without bypassing
            worker._relogin_attempts = 0
            worker.reader.evaluate_js.side_effect = [
                {"hasCaptcha": True, "hasBanBanner": False, "username": "", "url": "https://www.chess.com/login"},
            ]
            with patch.object(worker, "_wait", return_value=False):
                out_cap = worker._attempt_auto_relogin("inspect_stub")
            self.assertEqual(out_cap, "captcha")

            # Manual ban toggle API on LocalSaleServer updates Vault + Reserve
            srv = LocalSaleServer(
                get_profiles_fn=lambda: [{"id": "acc_rel", "label": "Rel", "username": "RelUser"}],
                get_badges_fn=lambda: {},
                base_dir=base,
            )
            srv.reserve.import_text("rel@outlook.com:MailPw1!")
            e1 = srv.reserve.reserve_next("acc_rel")
            srv.creator.confirm_created(e1["id"], "acc_rel", "RelUser", "ChessPw99!")
            url = srv.start()
            try:
                base_url, tok = url.split("?token=")
                r_ban = requests.post(
                    f"{base_url}api/account/ban",
                    headers={"X-Sale-Token": tok},
                    json={"profile_id": "acc_rel", "banned": True, "reason": "manual_test"},
                    timeout=3,
                ).json()
                self.assertTrue(r_ban["ok"])
                self.assertTrue(r_ban["banned"])
                self.assertTrue(srv.vault.get_account("acc_rel")["banned"])
                self.assertEqual(srv.reserve.get_entry(e1["id"])["queue_state"], QUEUE_BANNED)

                # Verify /api/state reflects mail_providers, outlook provider, and ban
                st_resp = requests.get(f"{base_url}api/state?token={tok}", timeout=3).json()
                self.assertTrue(st_resp["ok"])
                self.assertIn("mail_providers", st_resp)
                rel_acc = next(a for a in st_resp["accounts"] if a["profile_id"] == "acc_rel")
                self.assertEqual(rel_acc["mail_provider"], "outlook")
                self.assertEqual(rel_acc["mail_provider_url"], "https://outlook.live.com/")
                self.assertTrue(rel_acc["banned"])
            finally:
                srv.stop()

    def test_settings_roundtrip_and_queue_slot_deduplication(self) -> None:
        import app as app_mod
        from config import AppConfig
        from settings_store import load_config, save_config

        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            cfg = AppConfig(
                autopilot_max_concurrent=6,
                autopilot_max_relogin_attempts=5,
                autopilot_pool_excluded=["acc_9"],
                default_mail_provider="outlook",
                autopilot_proxy_pool=["http://1.2.3.4:8080"],
                autopilot_proxies_enabled=False,
            )
            save_config(cfg, base)
            reloaded = load_config(base)
            self.assertEqual(reloaded.autopilot_max_concurrent, 6)
            self.assertEqual(reloaded.autopilot_max_relogin_attempts, 5)
            self.assertEqual(reloaded.autopilot_pool_excluded, ["acc_9"])
            self.assertEqual(reloaded.default_mail_provider, "outlook")
            self.assertEqual(reloaded.autopilot_proxy_pool, ["http://1.2.3.4:8080"])
            self.assertFalse(reloaded.autopilot_proxies_enabled)

            # Verify _pending_queue_launches prevents two workers finishing together from picking same next profile
            fake_win = SimpleNamespace(
                cfg=AppConfig(
                    autopilot_max_concurrent=1,
                    autopilot_queue_enabled=True,
                    autopilot_time_control="10",
                    autopilot_target_elo=2000,
                    browser_profiles=[
                        {"id": "default", "label": "Main", "username": "", "dir": "browser_profile"},
                        {"id": "acc_1", "label": "#1", "username": "U1", "dir": "browser_profiles/acc_1"},
                        {"id": "acc_2", "label": "#2", "username": "U2", "dir": "browser_profiles/acc_2"},
                    ],
                ),
                _sale_server=SimpleNamespace(vault=SellerVault(base / "v.json")),
                _autopilot_workers={},
                _ap_states={},
                _pending_queue_launches={"acc_1"},
                _build_sale_statuses=lambda: {},
                _get_badges_snapshot=lambda: {
                    "u1": {"banned": False, "ratings": {"rapid": 1200}},
                    "u2": {"banned": False, "ratings": {"rapid": 1300}},
                },
            )
            picked = app_mod.ChessAssistantWindow._pick_next_autopilot_profile(fake_win)
            self.assertEqual(picked, "acc_2")

    def test_creator_snapshot_exposes_and_preserves_generated_credentials(self) -> None:
        import app as app_mod
        from account_creator import AccountCreationConfig, AccountCreationManager
        from eldorado_api import SellerVault
        from email_reserve import EmailReserveStore

        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            reserve = EmailReserveStore(base / "reserve.db")
            vault = SellerVault(base / "vault.json")
            reserve.import_text("UserCreds@outlook.com:MailPass77!")
            mgr = AccountCreationManager(reserve, vault, config=AccountCreationConfig(cooldown_sec=0.0))
            prep = mgr.reserve_and_prepare(profile_id="acc_2", username="ProposedChamp8", open_browser=False)
            self.assertTrue(prep["ok"])
            eid = int(prep["entry"]["id"])
            gen_pw = prep["chess_password"]
            self.assertGreaterEqual(len(gen_pw), 12)

            fake_win = SimpleNamespace(
                _sale_server=SimpleNamespace(reserve=reserve, vault=vault),
                _creator_busy=False,
                _creator_status={"stage": "idle", "message": ""},
            )
            entries = reserve.list_entries()
            enriched = app_mod.ChessAssistantWindow._enrich_creator_status(fake_win, fake_win._creator_status, entries)
            self.assertEqual(enriched["entry_id"], eid)
            self.assertEqual(enriched["email"], "UserCreds@outlook.com")
            self.assertEqual(enriched["email_password"], "MailPass77!")
            self.assertEqual(enriched["chess_password"], gen_pw)
            self.assertEqual(enriched["mail_provider"], "outlook")
            self.assertEqual(enriched["mail_provider_url"], "https://outlook.live.com/")

    def test_midrun_ban_switches_pool_immediately_without_stalling(self) -> None:
        import app as app_mod
        from autopilot import AutopilotWorker, build_inspect_lobby_js
        from config import AppConfig

        js_src = build_inspect_lobby_js("3 min", ["3 min"])
        self.assertIn("your account has been closed", js_src)
        self.assertIn("urlLow.includes('/closed')", js_src)

        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            ban_calls: list[str] = []
            with patch("autopilot.ChessComReader"), patch("autopilot.UnifiedEngineService"):
                worker = AutopilotWorker(
                    base,
                    AppConfig(autopilot_max_relogin_attempts=2),
                    {"id": "acc_1", "username": "BannedUser1", "dir": "browser_profiles/acc_1"},
                    lambda st: None,
                    lambda line, kind: None,
                    credentials_provider=lambda: {"chess_login": "u1@outlook.com", "chess_password": "pw1"},
                    on_ban_detected=lambda r: ban_calls.append(r),
                )
            fake_resp = MagicMock()
            fake_resp.ok = True
            fake_resp.json.return_value = {"status": "closed:fair_play_violations"}
            with patch("autopilot.requests.get", return_value=fake_resp):
                self.assertEqual(worker._attempt_auto_relogin("inspect_stub"), "banned")
            self.assertEqual(ban_calls, ["chesscom_closed"])

            # Verify _on_autopilot_state immediately schedules next eligible account when active one stops with phase='error'
            cfg = AppConfig(
                autopilot_max_concurrent=1,
                autopilot_queue_enabled=True,
                autopilot_time_control="3",
                autopilot_target_elo=2000,
                browser_profiles=[
                    {"id": "default", "label": "Main", "username": "", "dir": "browser_profile"},
                    {"id": "acc_1", "label": "#1", "username": "BannedUser1", "dir": "browser_profiles/acc_1"},
                    {"id": "acc_2", "label": "#2", "username": "NextUser2", "dir": "browser_profiles/acc_2"},
                ],
            )
            emitted: list[dict] = []
            fake_win = SimpleNamespace(
                cfg=cfg,
                _ap_states={},
                _last_ap_state={},
                _autopilot_workers={},
                _pool_lock=threading.Lock(),
                _pool_stopping=False,
                _pending_queue_launches=set(),
                _queue_advanced_for=set(),
                _sale_server=SimpleNamespace(vault=SellerVault(base / "v.json")),
                _build_sale_statuses=lambda: {},
                _get_badges_snapshot=lambda: {
                    "banneduser1": {"banned": True, "ratings": {"blitz": 1570}},
                    "nextuser2": {"banned": False, "ratings": {"blitz": 1520}},
                },
                _get_profile_entry=lambda pid: next((p for p in cfg.browser_profiles if p["id"] == pid), {"id": pid, "label": pid}),
                _update_live_account_badge=lambda *a, **k: None,
                _sync_reserve_progress_from_state=lambda *a, **k: None,
                _emit_js=lambda p: emitted.append(p),
                _emit_pool_state=lambda: None,
                _emit_browser_profiles=lambda: None,
                _any_autopilot_running=lambda: False,
                _pick_next_autopilot_profile=lambda exclude_pid="": app_mod.ChessAssistantWindow._pick_next_autopilot_profile(fake_win, exclude_pid=exclude_pid),
            )
            with patch("app.save_config"), patch("app.QTimer.singleShot") as timer_mock:
                app_mod.ChessAssistantWindow._on_autopilot_state(
                    fake_win,
                    "acc_1",
                    {"profile_id": "acc_1", "username": "BannedUser1", "running": False, "phase": "error", "status": "Compte banni"},
                )
            self.assertIn("acc_2", fake_win._pending_queue_launches)
            self.assertEqual(cfg.autopilot_profile_id, "acc_2")
            timer_mock.assert_called_once()

    def test_reserve_snapshot_keeps_active_beyond_80_and_timeout_preserves_open_profile(self) -> None:
        import app as app_mod
        from account_creator import AccountCreationConfig, AccountCreationManager
        from config import AppConfig
        from eldorado_api import SellerVault
        from email_reserve import EmailReserveStore, STATUS_CREATED

        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            reserve = EmailReserveStore(base / "reserve.db")
            vault = SellerVault(base / "vault.json")
            raw_batch = "\n".join(f"bulk{i}@outlook.com:pw{i}!" for i in range(1, 131))
            reserve.import_text(raw_batch)
            mgr = AccountCreationManager(reserve, vault, config=AccountCreationConfig(cooldown_sec=0.0))
            prep = mgr.reserve_and_prepare(profile_id="acc_15", open_browser=False)
            self.assertTrue(prep["ok"])
            eid = int(prep["entry"]["id"])  # #1 (oldest row in 130 rows)

            # With 130 entries, #1 MUST remain visible in snapshot despite [:80] available cap
            cfg = AppConfig(
                browser_profiles=[
                    {"id": "default", "label": "Main", "username": "", "dir": "browser_profile"},
                    {"id": "acc_15", "label": "Compte #15", "username": "", "dir": "browser_profiles/acc_15"},
                ],
                active_browser_profile="acc_15",
                autopilot_profile_id="acc_15",
            )
            (base / "browser_profiles" / "acc_15" / "Default").mkdir(parents=True)

            deleted_pids: list[str] = []
            emitted_msgs: list[dict] = []
            fake_win = SimpleNamespace(
                cfg=cfg,
                _sale_server=SimpleNamespace(reserve=reserve, vault=vault, creator=mgr),
                _creator_busy=True,
                _creator_status={"stage": "opening", "entry_id": eid, "profile_id": "acc_15", "email": "bulk1@outlook.com"},
                _creator_batch_remaining=0,
                _creator_batch_opts={},
                _creator_auto_ap=False,
                _auto_fetched_chesscom=False,
                delete_browser_profile=lambda pid: deleted_pids.append(pid),
                _emit_js=lambda p: emitted_msgs.append(p),
                _emit_browser_profiles=lambda: None,
                _build_sale_statuses=lambda: {},
                _build_sale_details=lambda: {},
                emit_reserve_state=lambda: None,
                fetch_chesscom_stats_async=lambda u: None,
                refresh_account_badges_async=lambda **k: None,
                _enrich_creator_status=lambda st, ent: app_mod.ChessAssistantWindow._enrich_creator_status(fake_win, st, ent),
                _build_reserve_snapshot=lambda **_k: app_mod.ChessAssistantWindow._build_reserve_snapshot(fake_win),
            )
            snap = app_mod.ChessAssistantWindow._build_reserve_snapshot(fake_win)
            ids_in_snap = [int(r["id"]) for r in snap["entries"]]
            self.assertIn(eid, ids_in_snap)
            self.assertEqual(ids_in_snap[0], eid)

            # Timeout while profile Default/ exists must NOT delete acc_15 or its SellerVault credentials
            with patch.object(app_mod, "BASE_DIR", base), patch.object(app_mod, "_find_cdp_port_owning_dir", return_value=None):
                app_mod.ChessAssistantWindow._on_creator_progress(
                    fake_win,
                    {"stage": "timeout", "entry_id": eid, "profile_id": "acc_15", "email": "bulk1@outlook.com", "reason": "registration_timeout"},
                )
            self.assertEqual(deleted_pids, [])
            self.assertEqual(vault.get_account("acc_15")["chess_email"], "bulk1@outlook.com")

            # Later, if user finishes signup/login on acc_15, _on_username_detected recovers BOTH Vault and Reserve!
            # Generic UI placeholders like "Opponent" / "Player" must be rejected everywhere.
            with patch.object(app_mod, "BASE_DIR", base), patch.object(app_mod, "save_config"):
                app_mod.ChessAssistantWindow._on_username_detected(fake_win, "Opponent", profile_id_hint="acc_15")
            self.assertEqual(cfg.browser_profiles[1]["username"], "")
            self.assertIsNone(mgr.confirm_created(eid, "acc_15", "Opponent"))

            with patch.object(app_mod, "BASE_DIR", base), patch.object(app_mod, "save_config"):
                app_mod.ChessAssistantWindow._on_username_detected(fake_win, "LateWinner77", profile_id_hint="acc_15")
            self.assertEqual(cfg.browser_profiles[1]["username"], "LateWinner77")
            self.assertEqual(vault.get_account("acc_15")["username"], "LateWinner77")
            self.assertEqual(reserve.get_entry(eid)["status"], STATUS_CREATED)
            self.assertEqual(reserve.get_entry(eid)["chess_username"], "LateWinner77")

            # Verify ALL failed (3) and created (8) rows appear in snapshot even across 130+ entries
            for f_idx in (2, 15, 95):
                reserve.mark_failed(f_idx, f"err_{f_idx}")
            for c_idx in (3, 4, 20, 40, 80, 110, 129):
                reserve.mark_created(c_idx, f"User{c_idx}", f"pw{c_idx}", f"acc_{c_idx}")
            snap_all = app_mod.ChessAssistantWindow._build_reserve_snapshot(fake_win)
            snap_failed = [r for r in snap_all["entries"] if r["status"] == "failed"]
            snap_created = [r for r in snap_all["entries"] if r["status"] == "created"]
            self.assertEqual(len(snap_failed), 3)
            self.assertEqual(len(snap_created), 8)


class BanWebFallbackAndClimbTests(unittest.TestCase):
    def test_web_fallback_detects_closed_account_when_api_lags_on_basic(self) -> None:
        from autopilot import AutopilotWorker, build_chesscom_login_js, build_inspect_lobby_js
        from config import AppConfig
        from game_tracker import is_chesscom_member_closed_html

        closed_html = '<div><img data-src="/staff_mod_account/blocked.lottie" data-tooltip="Closed: Fair Play"></div>'
        active_html = '<a class="footer-page-link">Cheating &amp; Fair Play</a>'
        self.assertEqual(is_chesscom_member_closed_html("https://www.chess.com/member/x", closed_html)[0], True)
        self.assertEqual(is_chesscom_member_closed_html("https://www.chess.com/member/y", active_html)[0], False)

        # fetch_chesscom_account_badge catches closure from /member/ HTML even when /pub/player returns 'basic'
        api_basic = MagicMock(ok=True, status_code=200)
        api_basic.json.return_value = {"status": "basic", "last_online": 1797514205, "url": "https://www.chess.com/member/cleverknight510"}
        stats_ok = MagicMock(ok=True, status_code=200)
        stats_ok.json.return_value = {"chess_blitz": {"last": {"rating": 1952}}}
        web_closed = MagicMock(ok=True, status_code=200, url="https://www.chess.com/member/cleverknight510", text=closed_html)
        with patch("game_tracker.requests.get", side_effect=[api_basic, stats_ok, web_closed]):
            badge = fetch_chesscom_account_badge("CleverKnight510")
        self.assertTrue(badge["banned"])
        self.assertIn("closed", badge["status"])

        # Contrast: active account footer link must NOT false-positive
        web_open = MagicMock(ok=True, status_code=200, url="https://www.chess.com/member/activeuser", text=active_html)
        with patch("game_tracker.requests.get", side_effect=[api_basic, stats_ok, web_open]):
            badge_ok = fetch_chesscom_account_badge("ActiveUser")
        self.assertFalse(badge_ok["banned"])

        # AutopilotWorker._check_chesscom_account_closed & relogin handle web closure + /login ban state
        with tempfile.TemporaryDirectory() as tmp:
            bans: list[str] = []
            with patch("autopilot.ChessComReader") as MockReader, patch("autopilot.UnifiedEngineService"):
                reader = MockReader.return_value
                worker = AutopilotWorker(
                    Path(tmp),
                    AppConfig(autopilot_max_relogin_attempts=2),
                    {"id": "acc_16", "username": "CleverKnight510", "dir": "browser_profiles/acc_16"},
                    lambda st: None,
                    lambda line, kind: None,
                    credentials_provider=lambda: {"chess_login": "c@outlook.com", "chess_password": "pw"},
                    on_ban_detected=lambda r: bans.append(r),
                )
            with patch("autopilot.requests.get", side_effect=[api_basic, web_closed]):
                self.assertTrue(worker._check_chesscom_account_closed())

            # Simulated relogin where public checks miss first, then /login DOM reports banned
            with patch.object(worker, "_check_chesscom_account_closed", return_value=False):
                worker._wait = lambda _s: False
                reader.evaluate_js.side_effect = [{"username": "", "inGame": False}, {"ok": False, "state": "banned"}]
                self.assertEqual(worker._attempt_auto_relogin(build_inspect_lobby_js("3 min", ["3 min"])), "banned")
            self.assertIn("chesscom_login_banned", bans)

            # Post-game early defeat immediately checks closure and halts worker cleanly
            with patch.object(worker, "_check_chesscom_account_closed", return_value=True):
                self.assertTrue(worker._check_post_game_ban("Défaite"))
            self.assertEqual(worker.state.phase, "error")

            login_js = build_chesscom_login_js("u", "p")
            self.assertIn("state: 'banned'", login_js)

    def test_opening_integrity_variety_and_human_blitz_timing_spread(self) -> None:
        import statistics
        import chess
        import chess.engine
        from autopilot import AutopilotWorker
        from config import AppConfig
        from engines import StockfishManager
        from stealth import compute_human_delay

        # 1. Opening integrity rejects noisy 2...h6 blunder when top-3 sound moves exist
        b = chess.Board()
        for m in ("e4", "e6", "d4"):
            b.push_san(m)
        eng = MagicMock()
        eng.analyse.return_value = [
            {"pv": [chess.Move.from_uci("d7d5")], "score": chess.engine.PovScore(chess.engine.Cp(-10), chess.BLACK)},
            {"pv": [chess.Move.from_uci("c7c5")], "score": chess.engine.PovScore(chess.engine.Cp(-20), chess.BLACK)},
            {"pv": [chess.Move.from_uci("h7h6")], "score": chess.engine.PovScore(chess.engine.Cp(-115), chess.BLACK)},
        ]
        eng.play.return_value = chess.engine.PlayResult(chess.Move.from_uci("h7h6"), None)
        mgr = StockfishManager()
        with patch.object(mgr, "_ensure_started", return_value=eng):
            res = mgr.analyze(b, AppConfig(result_based_strength=True), target_elo=2150, clock_sec=175)
        self.assertEqual(res.selected_move, "d7d5")

        # 2. Avoid stalemate when clearly winning
        sb = chess.Board("k7/8/1K6/2Q5/8/8/8/8 w - - 0 1")
        eng.analyse.return_value = [
            {"pv": [chess.Move.from_uci("c5c8")], "score": chess.engine.PovScore(chess.engine.Cp(9900), chess.WHITE)},
            {"pv": [chess.Move.from_uci("c5c7")], "score": chess.engine.PovScore(chess.engine.Cp(0), chess.WHITE)},
        ]
        eng.play.return_value = chess.engine.PlayResult(chess.Move.from_uci("c5c7"), None)
        with patch.object(mgr, "_ensure_started", return_value=eng):
            res2 = mgr.analyze(sb, AppConfig(result_based_strength=True), target_elo=2150, clock_sec=90)
        self.assertEqual(res2.selected_move, "c5c8")

        # 3. Bimodal Blitz delay distribution includes both fast moves (<0.8s) and deeper thinks (>=3.4s)
        delays: list[float] = []
        b_open = chess.Board()
        for m in ("e4", "e5"):
            b_open.push_san(m)
        b_mid = chess.Board("r2q1rk1/pp2bppp/2n1pn2/2bp4/3P4/2N1PN2/PP2BPPP/R1BQ1RK1 w - - 0 9")
        for i in range(120):
            brd = b_open if i < 25 else b_mid
            rec = compute_human_delay(brd, eval_gap_cp=15 if i >= 25 else 30, remaining_sec=165.0, time_control_cat="blitz", opponent_surprise=(i % 7 == 0))
            delays.append(rec.delay_sec)
        self.assertTrue(any(d <= 0.8 for d in delays), f"Expected fast moves in {delays[:20]}")
        self.assertTrue(any(d >= 3.4 for d in delays), f"Expected deeper thinks in {delays}")
        self.assertGreaterEqual(statistics.stdev(delays), 0.9)

        # 4. Varied white opening rotation never emits same move twice consecutively
        with tempfile.TemporaryDirectory() as tmp:
            with patch("autopilot.ChessComReader"), patch("autopilot.UnifiedEngineService"):
                w = AutopilotWorker(Path(tmp), AppConfig(), {"id": "acc_1", "username": "U"}, lambda s: None, lambda l, k: None)
            seq = [w._pick_varied_white_opening() for _ in range(12)]
            self.assertGreater(len(set(seq)), 1)
            self.assertTrue(all(a != b for a, b in zip(seq, seq[1:])))

    def test_stockfish_manager_close_only_terminates_own_pid(self) -> None:
        import chess
        from engines import StockfishManager, _is_pid_alive
        from config import AppConfig, DEFAULT_STOCKFISH_PATH

        if not DEFAULT_STOCKFISH_PATH.is_file():
            self.skipTest("stockfish binary not present")

        sf1 = StockfishManager(DEFAULT_STOCKFISH_PATH)
        sf2 = StockfishManager(DEFAULT_STOCKFISH_PATH)
        cfg = AppConfig(threads=1, hash_mb=16, stockfish_depth=6, stockfish_movetime_ms=50)
        try:
            sf1._ensure_started(cfg, 1800)
            sf2._ensure_started(cfg, 1800)
            pid1 = sf1._pid
            pid2 = sf2._pid
            self.assertIsNotNone(pid1)
            self.assertIsNotNone(pid2)
            self.assertNotEqual(pid1, pid2)
            self.assertTrue(_is_pid_alive(pid1))
            self.assertTrue(_is_pid_alive(pid2))

            # Simulate quit() failing on sf1 -> must still terminate pid1 without affecting pid2
            with patch.object(sf1._engine, "quit", side_effect=RuntimeError("simulated hang")), \
                 patch.object(sf1._engine, "close", side_effect=RuntimeError("simulated close fail")):
                sf1.close()

            self.assertFalse(_is_pid_alive(pid1))
            self.assertTrue(_is_pid_alive(pid2))

            # sf2 must still work normally
            res = sf2.analyze(chess.Board(), cfg, target_elo=1800)
            self.assertTrue(bool(res.selected_move))
        finally:
            sf1.close()
            sf2.close()
            if sf2._pid:
                self.assertFalse(_is_pid_alive(sf2._pid))

    def test_result_based_strength_skips_ref_sf_and_caps_multipv_at_3(self) -> None:
        import chess
        from config import AppConfig, DEFAULT_STOCKFISH_PATH, EngineMode
        from engines import StockfishManager, UnifiedEngineService

        _, mpv = StockfishManager._build_limit(
            AppConfig(stockfish_depth=14, stockfish_movetime_ms=300, multipv=8, result_based_strength=True),
            target_elo=1800,
            legal_count=20,
            clock_sec=120.0,
        )
        self.assertLessEqual(mpv, 3)

        if not DEFAULT_STOCKFISH_PATH.is_file():
            return

        svc = UnifiedEngineService()
        try:
            cfg = AppConfig(
                mode=EngineMode.ELO_CUSTOM,
                custom_elo=2250,
                stockfish_depth=10,
                stockfish_movetime_ms=120,
                threads=1,
                hash_mb=16,
                multipv=6,
                humanize_moves=True,
                result_based_strength=True,
                target_winrate=100,
                show_threats=False,
            )
            svc.warm_up(cfg)
            self.assertIsNone(svc.ref_sf._engine)
            self.assertIsNone(svc.ref_sf._pid)

            res = svc.analyze(chess.Board(), cfg, clock_sec=150.0, our_turn=True)
            self.assertTrue(bool(res.selected_move))
            self.assertIsNotNone(res.true_best_uci)
            self.assertIsNone(svc.ref_sf._engine)
            self.assertIsNone(svc.ref_sf._pid)
        finally:
            svc.close()

    def test_reserve_sync_and_pool_emit_dedup_on_repeated_ticks(self) -> None:
        import app as app_mod
        from types import SimpleNamespace
        from config import AppConfig
        from eldorado_api import SellerVault

        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            cfg = AppConfig(
                autopilot_profile_id="acc_1",
                autopilot_max_concurrent=4,
                autopilot_queue_enabled=True,
                autopilot_time_control="3",
                autopilot_target_elo=2000,
                browser_profiles=[
                    {"id": "default", "label": "Main", "username": "", "dir": "browser_profile"},
                    {"id": "acc_1", "label": "#1", "username": "BotOne", "dir": "browser_profiles/acc_1"},
                    {"id": "acc_2", "label": "#2", "username": "BotTwo", "dir": "browser_profiles/acc_2"},
                ],
            )
            db_updates: list[dict] = []
            pool_emits: list[int] = []
            js_emits: list[dict] = []
            fake_reserve = SimpleNamespace(
                update_queue_progress=lambda **kw: db_updates.append(kw),
            )
            fake_win = SimpleNamespace(
                cfg=cfg,
                _ap_states={},
                _last_ap_state={},
                _autopilot_workers={},
                _pool_lock=threading.Lock(),
                _pool_stopping=False,
                _pending_queue_launches=set(),
                _queue_advanced_for=set(),
                _sale_server=SimpleNamespace(vault=SellerVault(base / "v.json"), reserve=fake_reserve),
                _build_sale_statuses=lambda: {},
                _get_badges_snapshot=lambda: {},
                _get_profile_entry=lambda pid: next((p for p in cfg.browser_profiles if p["id"] == pid), {"id": pid, "label": pid}),
                _update_live_account_badge=lambda *a, **k: None,
                _sync_reserve_progress_from_state=lambda pid, st: app_mod.ChessAssistantWindow._sync_reserve_progress_from_state(fake_win, pid, st),
                _emit_js=lambda p: js_emits.append(p),
                _emit_pool_state=lambda: pool_emits.append(1),
                _emit_browser_profiles=lambda: None,
                _any_autopilot_running=lambda: True,
                _pick_next_autopilot_profile=lambda exclude_pid="": "",
            )

            base_st = {
                "profile_id": "acc_1",
                "username": "BotOne",
                "running": True,
                "phase": "playing",
                "current_rating": 1550,
                "target_elo": 2000,
                "games_played": 1,
                "max_games": 10,
                "stop_after_game": False,
                "status": "Analyse #1...",
            }
            app_mod.ChessAssistantWindow._on_autopilot_state(fake_win, "acc_1", base_st)
            self.assertEqual(len(db_updates), 1)
            self.assertEqual(len(pool_emits), 1)
            self.assertEqual(len(js_emits), 1)

            # Second tick with only status text changed -> no SQLite write, no pool rebuild!
            tick2 = dict(base_st, status="Tour de l'adversaire (#2)")
            app_mod.ChessAssistantWindow._on_autopilot_state(fake_win, "acc_1", tick2)
            self.assertEqual(len(db_updates), 1)
            self.assertEqual(len(pool_emits), 1)

            # Tick with stop_after_game toggled -> immediate pool & UI emit
            tick3 = dict(base_st, stop_after_game=True)
            app_mod.ChessAssistantWindow._on_autopilot_state(fake_win, "acc_1", tick3)
            self.assertEqual(len(pool_emits), 2)
            self.assertEqual(len(js_emits), 2)

            # Tick with games_played incremented -> SQLite reserve sync fires again
            tick4 = dict(tick3, games_played=2)
            app_mod.ChessAssistantWindow._on_autopilot_state(fake_win, "acc_1", tick4)
            self.assertEqual(len(db_updates), 2)

    def test_login_check_detection_halts_relogin_on_first_attempt(self) -> None:
        from autopilot import AutopilotWorker, build_chesscom_login_js, build_inspect_lobby_js
        from config import AppConfig

        login_js = build_chesscom_login_js("u@outlook.com", "pw")
        inspect_js = build_inspect_lobby_js("3 min", ["3 min"])
        self.assertIn("/login_check", login_js)
        self.assertIn("vérifiez que vous êtes humain", login_js)
        self.assertIn("/login_check", inspect_js)
        self.assertIn("vérification de sécurité en cours", inspect_js)

        with tempfile.TemporaryDirectory() as tmp:
            with patch("autopilot.ChessComReader"), patch("autopilot.UnifiedEngineService"):
                worker = AutopilotWorker(
                    Path(tmp),
                    AppConfig(autopilot_headless=True, autopilot_time_control="3"),
                    {"id": "acc_79", "username": "SharpCastle598", "dir": "browser_profiles/acc_79"},
                    lambda s: None,
                    lambda l, k: None,
                    credentials_provider=lambda: {"chess_login": "u@outlook.com", "chess_password": "pw"},
                    max_relogin_attempts=3,
                )
            worker.reader.evaluate_js.return_value = {
                "hasCaptcha": True,
                "hasBanBanner": False,
                "username": "",
                "url": "https://www.chess.com/login_check",
            }
            with patch.object(worker, "_wait", return_value=False), \
                 patch.object(worker, "_check_chesscom_account_closed", return_value=False):
                out = worker._attempt_auto_relogin(inspect_js)
            self.assertEqual(out, "captcha")
            self.assertEqual(worker._relogin_attempts, 1)

    def test_manual_login_verified_clears_error_and_requeues_or_relaunches(self) -> None:
        import app as app_mod
        from types import SimpleNamespace
        from config import AppConfig
        from email_reserve import QUEUE_IDLE

        cfg = AppConfig(
            autopilot_max_concurrent=4,
            autopilot_queue_enabled=True,
            browser_profiles=[{"id": "acc_85", "label": "Compte #85", "username": "CleverMove784", "dir": "browser_profiles/acc_85"}],
        )
        reserve_calls: list[dict] = []
        started: list[str] = []
        js_msgs: list[dict] = []
        fake_win = SimpleNamespace(
            cfg=cfg,
            _ap_states={"acc_85": {"profile_id": "acc_85", "running": False, "phase": "error", "status": "CAPTCHA"}},
            _queue_advanced_for={"acc_85"},
            _pool_lock=threading.Lock(),
            _pool_stopping=False,
            _pool_manual_stopped={"acc_85"},
            _pending_queue_launches=set(),
            _autopilot_workers={"acc_1": SimpleNamespace(state=SimpleNamespace(running=True))},
            _sale_server=SimpleNamespace(reserve=SimpleNamespace(update_queue_progress=lambda **kw: reserve_calls.append(kw))),
            _on_username_detected=lambda u, profile_id_hint="": None,
            _emit_js=lambda m: js_msgs.append(m),
            _emit_pool_state=lambda: None,
            _get_profile_entry=lambda pid: cfg.browser_profiles[0],
            _start_autopilot_worker_locked=lambda pid: (started.append(pid) or True),
        )
        app_mod.ChessAssistantWindow._on_manual_login_verified(fake_win, "acc_85", "CleverMove784")
        self.assertEqual(fake_win._ap_states["acc_85"]["phase"], "idle")
        self.assertNotIn("acc_85", fake_win._queue_advanced_for)
        self.assertNotIn("acc_85", fake_win._pool_manual_stopped)
        self.assertEqual(reserve_calls[-1]["queue_state"], QUEUE_IDLE)
        self.assertEqual(started, ["acc_85"])

        # Top-bar manual "Ouvrir [Compte]" must NEVER set _pending_manual_login_pid or auto_close_on_login
        import queue as q_mod
        fake_q = q_mod.Queue()
        manual_win = SimpleNamespace(
            cfg=AppConfig(active_browser_profile="acc_85", autopilot_headless=True),
            _ap_states={"acc_85": {"phase": "error"}},
            _pending_manual_login_pid="",
            _cmd_queue=fake_q,
            _ensure_worker_alive=lambda: None,
            select_browser_profile=lambda pid: None,
            _get_profile_entry=lambda pid: {"id": pid, "label": "Compte #85", "username": "QuickBishop806", "dir": "browser_profiles/acc_85"},
            _resolve_profile_dir=lambda pid: Path("browser_profiles") / pid,
            _lookup_profile_credentials=lambda pid, u: {},
            _emit_status=lambda *a: None,
            launch_browser_profile=lambda pid, url_override="", manual_only=False: app_mod.ChessAssistantWindow.launch_browser_profile(manual_win, pid, url_override=url_override, manual_only=manual_only),
        )
        app_mod.ChessAssistantWindow.launch_browser(manual_win)
        self.assertEqual(manual_win._pending_manual_login_pid, "")
        _, payload_raw = fake_q.get_nowait()
        self.assertFalse(json.loads(payload_raw)["auto_close_on_login"])

    def test_refresh_official_rating_ignores_stale_api_cache_over_live_board_rating(self) -> None:
        import autopilot as ap_mod
        from autopilot import AutopilotWorker, TIME_CONTROL_META
        from config import AppConfig

        with tempfile.TemporaryDirectory() as tmp:
            with patch("autopilot.ChessComReader"), patch("autopilot.UnifiedEngineService"):
                worker = AutopilotWorker(
                    Path(tmp),
                    AppConfig(autopilot_time_control="3", autopilot_target_elo=2000),
                    {"id": "acc_1", "username": "QuickFork720", "dir": "browser_profiles/acc_1"},
                    lambda s: None,
                    lambda l, k: None,
                )
            tc_meta = TIME_CONTROL_META["3"]
            # 1) Initial API fetch returns 1950
            with patch.object(ap_mod, "fetch_chesscom_category_rating", return_value=1950):
                self.assertEqual(worker._refresh_official_rating(tc_meta), 1950)
            # 2) Game finishes with live board rating 2016, while public API still caches 1950
            with patch.object(ap_mod, "fetch_chesscom_category_rating", return_value=1950):
                r = worker._refresh_official_rating(tc_meta, fallback_rating=2016)
                self.assertEqual(r, 2016)
                self.assertEqual(worker.state.current_rating, 2016)
            # 3) Pre-play refresh without fallback still must NOT revert to stale 1950
            with patch.object(ap_mod, "fetch_chesscom_category_rating", return_value=1950):
                self.assertEqual(worker._refresh_official_rating(tc_meta), 2016)
            # 4) Once Chess.com API actually updates to a new value (2016), accept it
            with patch.object(ap_mod, "fetch_chesscom_category_rating", return_value=2016):
                self.assertEqual(worker._refresh_official_rating(tc_meta), 2016)


    def test_v2_lazy_engine_warmup_and_debounced_config_save(self) -> None:
        import app as app_mod
        import queue as q_mod
        from config import AppConfig

        fake_q = q_mod.Queue()
        cancelled = []
        win = SimpleNamespace(
            cfg=AppConfig(),
            _running=False,
            _panic_hidden=False,
            _last_fen_key="",
            _last_placement="",
            _last_board_polled=None,
            _last_ply=0,
            _last_turn_polled=None,
            _desync_retries=0,
            _snap_miss_streak=0,
            _prev_eval_cp_for_surprise=None,
            _last_result=None,
            _last_timing=None,
            _last_emitted_sig=None,
            _last_auto_moved_fen="",
            _cancel_delay_event=SimpleNamespace(clear=lambda: None),
            _worker_thread=SimpleNamespace(is_alive=lambda: True),
            _stop_worker=False,
            _engines_warmed_up=False,
            _cmd_queue=fake_q,
            _emit_js=lambda *a: None,
            _emit_status=lambda *a: None,
            _config_dirty=False,
            _save_io_lock=None,
        )
        # toggle_scan queues lazy warm_up exactly once on first manual scan start
        app_mod.ChessAssistantWindow.toggle_scan(win)
        cmds = []
        while not fake_q.empty():
            cmds.append(fake_q.get_nowait()[0])
        self.assertIn("warm_up", cmds)
        self.assertTrue(win._engines_warmed_up)

        # Second toggle_scan (pause -> resume) does not queue warm_up again
        win._running = False
        app_mod.ChessAssistantWindow.toggle_scan(win)
        cmds2 = []
        while not fake_q.empty():
            cmds2.append(fake_q.get_nowait()[0])
        self.assertNotIn("warm_up", cmds2)

        # _flush_save_config(sync=True) persists dirty config and clears _config_dirty
        win._flush_save_config = lambda sync=False: app_mod.ChessAssistantWindow._flush_save_config(win, sync=sync)
        win._config_dirty = True
        with patch("app.save_config") as save_mock:
            app_mod.ChessAssistantWindow._flush_save_config(win, sync=True)
            save_mock.assert_called_once()
            self.assertFalse(win._config_dirty)
            # Calling again when clean is a no-op
            app_mod.ChessAssistantWindow._flush_save_config(win, sync=True)
            save_mock.assert_called_once()

    def test_smart_quota_pool_eligibility_and_allocation(self) -> None:
        import app as app_mod
        from config import AppConfig

        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            vault = SellerVault(base / "vault.json")
            vault.update_eldorado({"market_quotas": {"2000": 2, "2100": 2, "2200": 2, "2300": 2, "2400": 2}})
            vault.save_account("acc_2050", {"username": "User2050", "status": "ready", "chess_email": "a@b.com", "chess_password": "pw"})
            vault.save_account("acc_1500", {"username": "User1500", "status": "ready", "chess_email": "c@d.com", "chess_password": "pw"})
            badges = {
                "user2050": {"username": "User2050", "ratings": {"blitz": 2050}, "banned": False},
                "user1500": {"username": "User1500", "ratings": {"blitz": 1500}, "banned": False},
            }
            cfg = AppConfig(
                autopilot_time_control="3",
                autopilot_target_elo=2000,
                autopilot_smart_quota_allocation=True,
                browser_profiles=[
                    {"id": "default", "label": "Main", "username": "", "dir": "browser_profile"},
                    {"id": "acc_2050", "label": "A1", "username": "User2050", "dir": "browser_profiles/acc_2050"},
                    {"id": "acc_1500", "label": "A2", "username": "User1500", "dir": "browser_profiles/acc_1500"},
                ],
            )
            win = SimpleNamespace(
                cfg=cfg,
                _sale_server=SimpleNamespace(vault=vault),
                _ap_states={},
                _autopilot_workers={},
                _pending_queue_launches=set(),
                _pool_assigned_targets={},
                _auto_publish_timers={},
                _auto_publish_inflight=set(),
                _queue_advanced_for=set(),
                _build_sale_statuses=lambda: {"acc_2050": "ready", "acc_1500": "ready"},
                _get_badges_snapshot=lambda: badges,
                _get_profile_entry=lambda pid: next((p for p in cfg.browser_profiles if p["id"] == pid), {"id": pid}),
            )
            win._build_market_quotas_snapshot = lambda: app_mod.ChessAssistantWindow._build_market_quotas_snapshot(win)

            with patch.object(app_mod, "BASE_DIR", base), patch.object(app_mod, "normalize_browser_profiles"):
                eligible = app_mod.ChessAssistantWindow._get_eligible_queue_pids(win)
            self.assertIn("acc_2050", eligible)
            self.assertIn("acc_1500", eligible)

            tgt1, br1 = app_mod.ChessAssistantWindow._assign_smart_target_for_profile(win, "acc_2050", "User2050")
            self.assertGreaterEqual(tgt1, 2100)
            win._pool_assigned_targets["acc_2050"] = tgt1
            tgt2, br2 = app_mod.ChessAssistantWindow._assign_smart_target_for_profile(win, "acc_1500", "User1500")
            self.assertGreaterEqual(tgt2, 2000)
            self.assertNotEqual((tgt1, br1), (tgt2, br2))

            # If all upper brackets are full (quota 0 above 2000), 2050 is GOAL_REACHED
            vault.update_eldorado({"market_quotas": {"2000": 2, "2100": 0, "2200": 0, "2300": 0, "2400": 0}})
            with patch.object(app_mod, "BASE_DIR", base), patch.object(app_mod, "normalize_browser_profiles"):
                eligible_after = app_mod.ChessAssistantWindow._get_eligible_queue_pids(win)
            self.assertNotIn("acc_2050", eligible_after)
            self.assertIn("acc_1500", eligible_after)

    def test_save_market_quotas_persists_and_emits(self) -> None:
        import app as app_mod
        from config import AppConfig

        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            vault = SellerVault(base / "vault.json")
            emitted: list[dict] = []
            win = SimpleNamespace(
                cfg=AppConfig(),
                _sale_server=SimpleNamespace(vault=vault),
                _autopilot_workers={},
                _pool_assigned_targets={},
                _pending_queue_launches=set(),
                _get_badges_snapshot=lambda: {},
                _emit_js=lambda msg: emitted.append(msg),
            )
            win._build_market_quotas_snapshot = lambda: app_mod.ChessAssistantWindow._build_market_quotas_snapshot(win)
            win._emit_pool_state = lambda: emitted.append({"type": "pool_state", "pool": {"ok": True}})

            snap = app_mod.ChessAssistantWindow.save_market_quotas(win, json.dumps({"2000": 20, "2400": 10}))
            self.assertEqual(snap["quotas"]["2000"], 20)
            self.assertEqual(snap["quotas"]["2400"], 10)
            saved_q = (vault.snapshot().get("eldorado") or {}).get("market_quotas") or {}
            self.assertEqual(saved_q.get("2000"), 20)
            self.assertTrue(any(m.get("type") == "market_quotas" for m in emitted))
            self.assertTrue(any(m.get("type") == "pool_state" for m in emitted))

    def test_auto_publish_after_goal_success_and_price(self) -> None:
        import app as app_mod
        from config import AppConfig

        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            vault = SellerVault(base / "vault.json")
            vault.update_eldorado({"cached_offer_image": "img_123"})
            vault.save_account("acc_auto", {
                "username": "AutoUser2215",
                "status": "ready",
                "chess_email": "auto@outlook.com",
                "chess_login": "AutoUser2215",
                "chess_password": "pw!",
                "mail_password": "mpw!",
            })
            api_mock = SimpleNamespace(
                token_status=lambda: {"has_credentials": True},
                create_account_offer=MagicMock(return_value={"ok": True, "offer_id": "off_999", "listing_url": "https://eldorado.gg/off_999"}),
            )
            logs: list[tuple] = []
            emitted: list[dict] = []
            cfg = AppConfig(autopilot_auto_publish_on_goal=True, autopilot_auto_publish_delay_sec=0)
            win = SimpleNamespace(
                cfg=cfg,
                _shutting_down=False,
                _auto_publish_timers={},
                _auto_publish_inflight=set(),
                _sale_server=SimpleNamespace(vault=vault, reserve=None, api=api_mock),
                _ap_states={"acc_auto": {"current_rating": 2215, "target_elo": 2200}},
                _get_profile_entry=lambda pid: {"id": pid, "username": "AutoUser2215", "label": "Auto"},
                _get_badges_snapshot=lambda: {},
                _on_autopilot_log=lambda pid, line, kind: logs.append((pid, line, kind)),
                _emit_js=lambda msg: emitted.append(msg),
                _emit_pool_state=lambda: None,
                _build_sale_statuses=lambda: {"acc_auto": "listed"},
                signals=SimpleNamespace(sale_statuses=None),
            )
            with (
                patch.object(app_mod, "fetch_chesscom_account_badge", return_value={"username": "AutoUser2215", "banned": False, "ratings": {"blitz": 2215}}),
                patch.object(app_mod, "verify_account_mail_ready", return_value={"ok": True, "verified": True, "method": "oauth2", "message": "OK"}),
            ):
                res = app_mod.ChessAssistantWindow._run_auto_publish_after_goal(win, "acc_auto", target_elo=2200)

            self.assertTrue(res.get("ok"))
            api_mock.create_account_offer.assert_called_once()
            draft_sent = api_mock.create_account_offer.call_args.args[0]
            self.assertAlmostEqual(float(draft_sent.get("price")), 2.98, places=2)
            saved = vault.get_account("acc_auto")
            self.assertEqual(saved.get("status"), "listed")
            self.assertEqual(saved.get("offer_id"), "off_999")
            self.assertTrue(any("Mail OK" in line for _, line, _ in logs))

    def test_auto_publish_after_goal_skips_when_mail_blocked_or_banned(self) -> None:
        import app as app_mod
        from config import AppConfig

        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            vault = SellerVault(base / "vault.json")
            vault.update_eldorado({"cached_offer_image": "img_123"})
            vault.save_account("acc_fail", {
                "username": "FailMail2050",
                "status": "ready",
                "chess_email": "fail@outlook.com",
                "chess_password": "pw!",
                "mail_password": "mpw!",
            })
            api_mock = SimpleNamespace(
                token_status=lambda: {"has_credentials": True},
                create_account_offer=MagicMock(return_value={"ok": True, "offer_id": "nope"}),
            )
            banned_calls: list[tuple] = []
            logs: list[tuple] = []
            win = SimpleNamespace(
                cfg=AppConfig(autopilot_auto_publish_on_goal=True, autopilot_auto_publish_delay_sec=0),
                _shutting_down=False,
                _auto_publish_timers={},
                _auto_publish_inflight=set(),
                _sale_server=SimpleNamespace(vault=vault, reserve=None, api=api_mock),
                _ap_states={"acc_fail": {"current_rating": 2050, "target_elo": 2000}},
                _get_profile_entry=lambda pid: {"id": pid, "username": "FailMail2050", "label": "Fail"},
                _get_badges_snapshot=lambda: {},
                _on_autopilot_log=lambda pid, line, kind: logs.append((pid, line, kind)),
                _emit_js=lambda msg: None,
                _emit_pool_state=lambda: None,
                set_profile_banned=lambda pid, b, r: banned_calls.append((pid, b, r)),
            )

            # Case A: mail verification fails -> must NOT publish
            with (
                patch.object(app_mod, "fetch_chesscom_account_badge", return_value={"username": "FailMail2050", "banned": False, "ratings": {"blitz": 2050}}),
                patch.object(app_mod, "verify_account_mail_ready", return_value={"ok": False, "verified": False, "blocked": True, "method": "oauth2", "message": "IMAP auth error"}),
            ):
                res_mail = app_mod.ChessAssistantWindow._run_auto_publish_after_goal(win, "acc_fail", target_elo=2000)
            self.assertFalse(res_mail.get("ok"))
            self.assertIn("IMAP auth error", res_mail.get("mail_error", ""))
            api_mock.create_account_offer.assert_not_called()
            self.assertEqual(vault.get_account("acc_fail").get("status"), "ready")

            # Case B: account banned on Chess.com -> mark banned and do NOT publish
            with patch.object(app_mod, "fetch_chesscom_account_badge", return_value={"username": "FailMail2050", "banned": True, "ratings": {"blitz": 2050}}):
                res_ban = app_mod.ChessAssistantWindow._run_auto_publish_after_goal(win, "acc_fail", target_elo=2000)
            self.assertFalse(res_ban.get("ok"))
            self.assertTrue(res_ban.get("banned"))
            self.assertEqual(banned_calls, [("acc_fail", True, "chesscom_closed")])
            api_mock.create_account_offer.assert_not_called()

    def test_auto_publish_verifies_chesscom_email_when_profile_exists(self) -> None:
        import app as app_mod
        from config import AppConfig

        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            prof_default = base / "browser_profiles" / "acc_v" / "Default"
            prof_default.mkdir(parents=True, exist_ok=True)
            vault = SellerVault(base / "vault.json")
            vault.update_eldorado({"cached_offer_image": "img_123"})
            vault.save_account("acc_v", {
                "username": "VerifPawn2100",
                "status": "ready",
                "chess_email": "verif@outlook.com",
                "chess_password": "pw!",
                "mail_password": "mpw!",
                "chess_email_verified": False,
            })
            api_mock = SimpleNamespace(
                token_status=lambda: {"has_credentials": True},
                create_account_offer=MagicMock(return_value={"ok": True, "offer_id": "off_v"}),
            )
            logs: list[tuple] = []
            win = SimpleNamespace(
                cfg=AppConfig(autopilot_auto_publish_on_goal=True, autopilot_auto_publish_delay_sec=0),
                _shutting_down=False,
                _auto_publish_timers={},
                _auto_publish_inflight=set(),
                _sale_server=SimpleNamespace(vault=vault, reserve=None, api=api_mock),
                _ap_states={"acc_v": {"current_rating": 2120, "target_elo": 2100}},
                _get_profile_entry=lambda pid: {"id": pid, "username": "VerifPawn2100", "dir": f"browser_profiles/{pid}"},
                _get_badges_snapshot=lambda: {},
                _on_autopilot_log=lambda pid, line, kind: logs.append((pid, line, kind)),
                _emit_js=lambda msg: None,
                _emit_pool_state=lambda: None,
                _build_sale_statuses=lambda: {"acc_v": "listed"},
                signals=SimpleNamespace(sale_statuses=None),
            )
            with (
                patch.object(app_mod, "BASE_DIR", base),
                patch.object(app_mod, "fetch_chesscom_account_badge", return_value={"username": "VerifPawn2100", "banned": False, "ratings": {"blitz": 2120}}),
                patch.object(app_mod, "verify_account_mail_ready", return_value={"ok": True, "verified": True, "method": "outlook_rest_v2", "message": "OK"}),
                patch.object(app_mod, "ensure_chesscom_email_verified", return_value={"ok": False, "verified": False, "error": "Lien Chess.com introuvable"}) as mock_v,
            ):
                res_best_effort = app_mod.ChessAssistantWindow._run_auto_publish_after_goal(win, "acc_v", target_elo=2100)
            self.assertTrue(res_best_effort.get("ok"))
            mock_v.assert_called_once()
            api_mock.create_account_offer.assert_called_once()
            api_mock.create_account_offer.reset_mock()
            vault.save_account("acc_v", {"status": "ready", "offer_id": ""})

            with (
                patch.object(app_mod, "BASE_DIR", base),
                patch.object(app_mod, "fetch_chesscom_account_badge", return_value={"username": "VerifPawn2100", "banned": False, "ratings": {"blitz": 2120}}),
                patch.object(app_mod, "verify_account_mail_ready", return_value={"ok": True, "verified": True, "method": "outlook_rest_v2", "message": "OK"}),
                patch.object(app_mod, "ensure_chesscom_email_verified", return_value={"ok": True, "verified": True, "chess_email_verified": True}),
            ):
                res_ok = app_mod.ChessAssistantWindow._run_auto_publish_after_goal(win, "acc_v", target_elo=2100)
            self.assertTrue(res_ok.get("ok"))
            api_mock.create_account_offer.assert_called_once()

    def test_realtime_pool_exclusion_elo_max_games_concurrency_and_autopublish_cancel(self) -> None:
        import app as app_mod
        from config import AppConfig

        def _make_worker(pid: str, uname: str, phase: str, target_elo: int, max_games: int):
            st = SimpleNamespace(
                running=True,
                phase=phase,
                username=uname,
                target_elo=target_elo,
                max_games=max_games,
                target_winrate=100,
                to_dict=lambda: {
                    "profile_id": pid,
                    "running": st.running,
                    "phase": st.phase,
                    "username": st.username,
                    "target_elo": st.target_elo,
                    "max_games": st.max_games,
                },
            )
            w = SimpleNamespace(
                state=st,
                cfg=AppConfig(autopilot_target_elo=target_elo, autopilot_max_games=max_games),
                request_stop_after_game=MagicMock(),
                stop=MagicMock(),
                _emit_state=MagicMock(),
            )
            return w

        w1 = _make_worker("acc_1", "BotOne", "playing", 2100, 15)
        w2 = _make_worker("acc_2", "BotTwo", "launching", 2200, 15)
        w3 = _make_worker("acc_3", "BotThree", "playing", 2300, 15)
        w4 = _make_worker("acc_4", "BotFour", "playing", 2400, 15)

        fake_timer = MagicMock()
        started_pids: list[str] = []
        win = SimpleNamespace(
            cfg=AppConfig(
                autopilot_queue_enabled=True,
                autopilot_max_concurrent=4,
                autopilot_target_elo=2000,
                autopilot_max_games=15,
                autopilot_smart_quota_allocation=True,
                autopilot_auto_publish_on_goal=True,
                autopilot_pool_excluded=[],
                browser_profiles=[
                    {"id": "acc_1", "username": "BotOne"},
                    {"id": "acc_2", "username": "BotTwo"},
                    {"id": "acc_3", "username": "BotThree"},
                    {"id": "acc_4", "username": "BotFour"},
                    {"id": "acc_5", "username": "BotFive"},
                ],
            ),
            _pool_lock=threading.RLock(),
            _pool_active=True,
            _pool_stopping=False,
            _pool_manual_stopped=set(),
            _queue_advanced_for=set(),
            _pending_queue_launches={"acc_2"},
            _autopilot_workers={"acc_1": w1, "acc_2": w2, "acc_3": w3, "acc_4": w4},
            _ap_states={},
            _pool_assigned_targets={"acc_1": 2100, "acc_2": 2200, "acc_3": 2300, "acc_4": 2400},
            _auto_publish_timers={"acc_1": fake_timer},
            _sale_server=SimpleNamespace(vault=SimpleNamespace(snapshot=lambda: {"eldorado": {}, "accounts": {}})),
            _build_sale_statuses=lambda: {},
            _get_badges_snapshot=lambda: {},
            _on_autopilot_log=lambda pid, line, kind: None,
            _emit_js=lambda msg: None,
            _emit_pool_state=lambda: None,
            _start_autopilot_worker_locked=lambda pid: started_pids.append(pid) or True,
            _any_autopilot_running=lambda: True,
        )

        with patch.object(app_mod, "_persist_win_config", lambda w: None):
            # 1) Live pool deselection + live manual ELO + live max_games + cancel pending auto-publish timer
            app_mod.ChessAssistantWindow.apply_config_json(win, json.dumps({
                "autopilot_pool_excluded": ["acc_1", "acc_2"],
                "autopilot_smart_quota_allocation": False,
                "autopilot_target_elo": 2350,
                "autopilot_max_games": 22,
                "autopilot_auto_publish_on_goal": False,
            }))
            w1.request_stop_after_game.assert_called_once()  # playing -> finish current game cleanly
            w2.stop.assert_called_once()                     # launching -> stop immediately
            self.assertNotIn("acc_2", win._pending_queue_launches)
            self.assertIn("acc_1", win._pool_manual_stopped)
            self.assertEqual(w3.state.target_elo, 2350)
            self.assertEqual(w3.cfg.autopilot_target_elo, 2350)
            self.assertEqual(w4.state.max_games, 22)
            self.assertEqual(w4.cfg.autopilot_max_games, 22)
            fake_timer.cancel.assert_called_once()
            self.assertEqual(win._auto_publish_timers, {})
            # Switching back to smart quota allocation updates active workers immediately
            app_mod.ChessAssistantWindow.apply_config_json(win, json.dumps({
                "autopilot_smart_quota_allocation": True,
            }))
            self.assertIn("acc_3", win._pool_assigned_targets)
            self.assertEqual(w3.state.target_elo, win._pool_assigned_targets["acc_3"])

            # 2) Concurrency drop 4 -> 3 doesn't kill running games, and stops renewal on completion;
            # raising concurrency 3 -> 5 fills available slot with acc_5 immediately!
            w1.state.running = False
            w2.state.running = False
            app_mod.ChessAssistantWindow.apply_config_json(win, json.dumps({
                "autopilot_max_concurrent": 2,  # currently w3 + w4 = 2 running -> no replacement
            }))
            self.assertEqual(started_pids, [])
            app_mod.ChessAssistantWindow.apply_config_json(win, json.dumps({
                "autopilot_max_concurrent": 3,  # opens 1 free slot -> acc_5 starts immediately!
            }))
            self.assertEqual(started_pids, ["acc_5"])

            # 3) _run_auto_publish_after_goal respects live disable toggle
            res_pub = app_mod.ChessAssistantWindow._run_auto_publish_after_goal(win, "acc_3", target_elo=2300)
            self.assertFalse(res_pub.get("ok"))
            self.assertEqual(res_pub.get("reason"), "auto_publish_disabled")

    def test_market_quotas_ready_accounts_and_near_bracket_smart_target(self) -> None:
        import eldorado_api
        import app as app_mod
        from config import AppConfig

        profiles = [
            {"id": "default", "username": "MainUser"},
            {"id": "acc_75", "username": "CoolFile601"},
            {"id": "acc_76", "username": "SilentPawn833"},
            {"id": "acc_77", "username": "BraveEndgame917"},
            {"id": "acc_78", "username": "RapidPawn370"},
            {"id": "acc_listed", "username": "Listed2250"},
            {"id": "acc_banned", "username": "Banned2220"},
        ]
        badges = {
            "coolfile601": {"banned": False, "ratings": {"blitz": 2225}},
            "silentpawn833": {"banned": False, "ratings": {"blitz": 2199}},
            "braveendgame917": {"banned": False, "ratings": {"blitz": 2168}},
            "rapidpawn370": {"banned": False, "ratings": {"blitz": 2218}},
            "listed2250": {"banned": False, "ratings": {"blitz": 2250}},
            "banned2220": {"banned": True, "ratings": {"blitz": 2220}},
        }
        vault_snap = {
            "accounts": {
                "acc_75": {"status": "ready", "blitz_elo": 2225, "chess_email": "a75@outlook.com", "chess_password": "Pw75!"},
                "acc_76": {"status": "ready", "blitz_elo": 2199, "chess_email": "a76@outlook.com", "chess_password": "Pw76!"},
                "acc_77": {"status": "ready", "blitz_elo": 2168, "chess_email": "a77@outlook.com", "chess_password": "Pw77!"},
                "acc_78": {"status": "ready", "blitz_elo": 2218, "chess_email": "a78@outlook.com", "chess_password": "Pw78!"},
                "acc_listed": {"status": "listed", "blitz_elo": 2250, "offer_id": "off-1"},
                "acc_banned": {"status": "ready", "banned": True, "blitz_elo": 2220},
            }
        }
        quotas_cfg = {"2000": 10, "2100": 10, "2200": 10, "2300": 10, "2400": 10}
        snap = eldorado_api.compute_market_quotas_snapshot(
            vault_snap["accounts"],
            badges,
            quotas_cfg,
            running_targets=None,
            profiles=profiles,
        )
        ready_acc = snap.get("ready_accounts", [])
        self.assertEqual([r["profile_id"] for r in ready_acc], ["acc_75", "acc_78", "acc_76", "acc_77"])
        self.assertEqual(ready_acc[0]["price"], 2.98)
        self.assertEqual(ready_acc[2]["price"], 2.48)
        by_b = {b["key"]: b for b in snap["brackets"]}
        self.assertEqual(by_b["2200"]["listed"], 1)
        self.assertEqual(by_b["2200"]["ready"], 2)
        self.assertEqual(by_b["2100"]["ready"], 2)

        quotas_2200 = {"2000": 0, "2100": 0, "2200": 10, "2300": 10, "2400": 10}
        snap_for_2200 = eldorado_api.compute_market_quotas_snapshot(
            vault_snap["accounts"],
            badges,
            quotas_2200,
            running_targets=None,
            profiles=profiles,
        )
        win = SimpleNamespace(
            cfg=AppConfig(
                autopilot_target_elo=2000,
                autopilot_smart_quota_allocation=True,
                browser_profiles=profiles,
            ),
            _sale_server=SimpleNamespace(vault=SimpleNamespace(snapshot=lambda: {
                "accounts": vault_snap["accounts"],
                "eldorado": {"market_quotas": quotas_2200},
            })),
            _build_market_quotas_snapshot=lambda: snap_for_2200,
            _get_badges_snapshot=lambda: badges,
            _autopilot_workers={},
            _pool_assigned_targets={},
        )
        tgt_near, br_near = app_mod.ChessAssistantWindow._assign_smart_target_for_profile(win, "acc_76")
        self.assertEqual((tgt_near, br_near), (2200, "2200"))

    def test_publish_profile_extracts_nested_offer_id_and_launch_target(self) -> None:
        import eldorado_api
        import app as app_mod
        from config import AppConfig

        self.assertEqual(
            eldorado_api.extract_offer_id_from_response({"ok": True, "data": {"id": "offer-nested-123"}}),
            "offer-nested-123",
        )
        self.assertEqual(
            eldorado_api.extract_offer_id_from_response({"offerId": "offer-direct-456"}),
            "offer-direct-456",
        )

        with tempfile.TemporaryDirectory() as tmpdir:
            base = Path(tmpdir)
            (base / "assets").mkdir()
            logo_file = base / "assets" / "offer_logo.jpg"
            logo_file.write_bytes(b"fakejpg")

            vault = eldorado_api.SellerVault(base / "vault.json")
            vault.update_eldorado({"cached_offer_image": str(logo_file), "auto_click_publish": True})
            vault.save_account("acc_75", {
                "status": "ready",
                "username": "CoolFile601",
                "blitz_elo": 2225,
                "chess_email": "cool75@outlook.com",
                "chess_password": "Pw75!",
                "mail_password": "Mp75!",
                "email_verified": True,
                "chess_email_verified": True,
            })
            api_mock = MagicMock()
            api_mock.token_status.return_value = {"has_credentials": True}
            api_mock.create_account_offer.return_value = {"ok": True, "data": {"id": "offer-75-ok"}}
            reserve_mock = MagicMock()

            win = SimpleNamespace(
                cfg=AppConfig(autopilot_target_elo=2000, autopilot_pool_excluded=["acc_76"]),
                _sale_server=SimpleNamespace(
                    vault=vault,
                    api=api_mock,
                    reserve=reserve_mock,
                ),
                _shutting_down=False,
                _pool_lock=threading.RLock(),
                _pool_stopping=False,
                _autopilot_workers={},
                _pool_manual_stopped={"acc_76"},
                _queue_advanced_for={"acc_76"},
                _get_profile_entry=lambda pid: {"id": pid, "username": "CoolFile601" if pid == "acc_75" else "SilentPawn833", "dir": f"browser_profiles/{pid}"},
                _get_badges_snapshot=lambda: {
                    "coolfile601": {"banned": False, "ratings": {"blitz": 2225}},
                    "silentpawn833": {"banned": False, "ratings": {"blitz": 2199}},
                },
                _on_autopilot_log=lambda pid, line, kind: None,
                _emit_js=lambda msg: None,
                _emit_pool_state=lambda: None,
                _build_sale_statuses=lambda: {"acc_75": "listed"},
                signals=SimpleNamespace(sale_statuses=None),
                _start_autopilot_worker_locked=MagicMock(return_value=True),
            )
            with (
                patch.object(app_mod, "BASE_DIR", base),
                patch.object(app_mod, "fetch_chesscom_account_badge", return_value={"username": "CoolFile601", "banned": False, "ratings": {"blitz": 2225}}),
                patch.object(app_mod, "verify_account_mail_ready", return_value={"ok": True, "verified": True, "method": "outlook_rest_v2", "message": "OK"}),
                patch.object(app_mod, "_persist_win_config", lambda w: None),
            ):
                res_pub = app_mod.ChessAssistantWindow._publish_profile_to_eldorado(win, "acc_75", require_goal_elo=False)
                self.assertTrue(res_pub.get("ok"))
                self.assertEqual(res_pub.get("offer_id"), "offer-75-ok")
                self.assertEqual(res_pub.get("price"), 2.98)
                saved = vault.get_account("acc_75")
                self.assertEqual(saved.get("status"), "listed")
                self.assertEqual(saved.get("offer_id"), "offer-75-ok")

                launched = app_mod.ChessAssistantWindow.launch_accounts_to_target(win, json.dumps(["acc_76"]), 2200)
                self.assertEqual(launched, 1)
                self.assertNotIn("acc_76", win.cfg.autopilot_pool_excluded)
                win._start_autopilot_worker_locked.assert_called_once_with("acc_76", target_elo_override=2200)

                # When cached_offer_image is initially None, _publish_profile_to_eldorado auto-learns via API
                vault.update_eldorado({"cached_offer_image": None})
                vault.save_account("acc_78", {
                    "status": "ready",
                    "username": "RapidPawn370",
                    "blitz_elo": 2218,
                    "chess_email": "rapid78@outlook.com",
                    "chess_password": "Pw78!",
                    "mail_password": "Mp78!",
                    "email_verified": True,
                    "chess_email_verified": True,
                })
                api_mock.fetch_my_offers_and_learn_image.return_value = {
                    "ok": True,
                    "learned_image": {"smallImage": "s.jpg", "largeImage": "l.jpg", "originalSizeImage": "o.jpg"},
                }
                win._get_profile_entry = lambda pid: {"id": pid, "username": "RapidPawn370", "dir": f"browser_profiles/{pid}"}
                with patch.object(app_mod, "fetch_chesscom_account_badge", return_value={"username": "RapidPawn370", "banned": False, "ratings": {"blitz": 2218}}):
                    res_learned = app_mod.ChessAssistantWindow._publish_profile_to_eldorado(win, "acc_78", require_goal_elo=False)
                self.assertTrue(res_learned.get("ok"))
                api_mock.fetch_my_offers_and_learn_image.assert_called_once_with("547")

                # Verify call_api surfaces API messages, create_account_offer forces USD even if EUR is configured,
                # and generate_offer_draft formats rating title from ratings-only badges
                draft_ratings_only = eldorado_api.generate_offer_draft(
                    {"id": "acc_78", "username": "RapidPawn370"},
                    {"username": "RapidPawn370", "ratings": {"blitz": 2218}},
                    vault.get_account("acc_78"),
                    {"currency": "EUR", "cached_offer_image": {"smallImage": "s.jpg"}},
                )
                self.assertTrue(draft_ratings_only["title"].startswith("Chess.com 2200+ Blitz · Rapid 2000+ · "))
                self.assertIn("🏆 Blitz rating: 2218 Elo", draft_ratings_only["description"])
                self.assertNotIn("Instant Delivery", draft_ratings_only["title"])
                draft_all_modes = eldorado_api.generate_offer_draft(
                    {"id": "acc_78", "username": "RapidPawn370"},
                    {"username": "RapidPawn370", "ratings": {"blitz": 2218, "bullet": 1735, "rapid": 1702}},
                    vault.get_account("acc_78"),
                    {"currency": "EUR", "cached_offer_image": {"smallImage": "s.jpg"}},
                )
                self.assertTrue(draft_all_modes["title"].startswith("Chess.com 2200+ Blitz · Rapid 2000+ · "))
                self.assertIn("🏆 Blitz rating: 2218 Elo", draft_all_modes["description"])
                self.assertIn("🏆 Bullet rating: 1735 Elo", draft_all_modes["description"])
                self.assertIn("🏆 Rapid rating: 1702 Elo", draft_all_modes["description"])
                self.assertNotIn("Unrated", draft_all_modes["title"])

                import time
                real_api = eldorado_api.EldoradoApiClient(vault)
                fake_400 = SimpleNamespace(
                    ok=False,
                    status_code=400,
                    json=lambda: {"code": 400, "messages": ["Invalid offer unit price currency. It must be in USD."]},
                    text="bad",
                )
                fake_req = MagicMock()
                fake_req.request.return_value = fake_400
                vault.update_eldorado({"access_token": "tok", "token_expires_at": time.time() + 300})
                with patch.object(eldorado_api, "_requests_lib", return_value=fake_req):
                    err_res = real_api.call_api("POST", "/api/v1/account-management/me/offers", payload={})
                self.assertFalse(err_res["ok"])
                self.assertIn("must be in USD", err_res["error"])

                vault.update_eldorado({"cached_offer_image": {"smallImage": "s.jpg", "largeImage": "l.jpg", "originalSizeImage": "o.jpg"}})
                fake_req.request.reset_mock()
                fake_req.request.return_value = SimpleNamespace(ok=True, status_code=200, json=lambda: {"id": "usd-ok"}, text="{}")
                with patch.object(eldorado_api, "_requests_lib", return_value=fake_req):
                    real_api.create_account_offer(draft_ratings_only)
                sent_payload = fake_req.request.call_args.kwargs["json"]
                self.assertEqual(sent_payload["details"]["pricing"]["pricePerUnit"]["currency"], "USD")

    def test_auto_publish_trusts_live_done_rating_when_stats_api_lags_and_retries_below_goal(self) -> None:
        import app as app_mod
        from config import AppConfig
        from eldorado_api import SellerVault

        with tempfile.TemporaryDirectory() as tmpdir:
            base = Path(tmpdir)
            vault = SellerVault(base / "vault.json")
            vault.update_eldorado({"cached_offer_image": {"smallImage": "s.jpg", "largeImage": "l.jpg", "originalSizeImage": "o.jpg"}})
            vault.save_account("acc_76", {
                "status": "ready",
                "username": "SilentPawn833",
                "chess_email": "s76@outlook.com",
                "chess_password": "Pw76!",
                "mail_password": "Mp76!",
                "email_verified": True,
                "chess_email_verified": True,
            })
            api_mock = MagicMock()
            api_mock.token_status.return_value = {"has_credentials": True}
            api_mock.create_account_offer.return_value = {"ok": True, "data": {"id": "offer-76-ok"}}
            logs: list[tuple[str, str, str]] = []
            badge_updates: list[tuple[str, str, int]] = []
            win = SimpleNamespace(
                cfg=AppConfig(autopilot_target_elo=2200, autopilot_time_control="3", autopilot_auto_publish_on_goal=True),
                _shutting_down=False,
                _auto_publish_timers={},
                _auto_publish_inflight=set(),
                _ap_states={"acc_76": {"phase": "done", "running": False, "current_rating": 2211, "target_elo": 2200}},
                _sale_server=SimpleNamespace(vault=vault, api=api_mock, reserve=None),
                _get_profile_entry=lambda pid: {"id": pid, "username": "SilentPawn833", "dir": f"browser_profiles/{pid}"},
                _get_badges_snapshot=lambda: {"silentpawn833": {"banned": False, "ratings": {"blitz": 2199}}},
                _update_live_account_badge=lambda u, tc, r: badge_updates.append((u, tc, r)),
                _on_autopilot_log=lambda pid, line, kind: logs.append((pid, line, kind)),
                _emit_js=lambda msg: None,
                _emit_pool_state=lambda: None,
                _build_sale_statuses=lambda: {"acc_76": "listed"},
                signals=SimpleNamespace(sale_statuses=None),
            )
            # Chess.com /stats still caches 2199, while Autopilot reached phase="done" with 2211 -> must publish NOW!
            with (
                patch.object(app_mod, "BASE_DIR", base),
                patch.object(app_mod, "fetch_chesscom_account_badge", return_value={"username": "SilentPawn833", "banned": False, "ratings": {"blitz": 2199}}),
                patch.object(app_mod, "verify_account_mail_ready", return_value={"ok": True, "verified": True, "method": "outlook_rest_v2", "message": "OK"}),
            ):
                res = app_mod.ChessAssistantWindow._run_auto_publish_after_goal(win, "acc_76", target_elo=2200)
            self.assertTrue(res.get("ok"))
            self.assertEqual(res.get("elo"), 2211)
            self.assertEqual(vault.get_account("acc_76").get("status"), "listed")
            self.assertEqual(badge_updates[-1], ("SilentPawn833", "3", 2211))
            sent_draft = api_mock.create_account_offer.call_args.args[0]
            self.assertTrue(sent_draft["title"].startswith("Chess.com 2200+ Blitz · Rapid 2000+ · "))
            self.assertIn("2211", sent_draft["description"])

            # Case B: neither API nor ap_states >= goal yet -> schedules retry timer cleanly
            vault.save_account("acc_77", {"status": "ready", "username": "BraveEndgame917", "chess_email": "b77@outlook.com", "chess_password": "Pw77!", "mail_password": "Mp77!"})
            win._ap_states["acc_77"] = {"phase": "idle", "running": False, "current_rating": 2193, "target_elo": 2200}
            win._get_profile_entry = lambda pid: {"id": pid, "username": "BraveEndgame917", "dir": f"browser_profiles/{pid}"}
            with (
                patch.object(app_mod, "BASE_DIR", base),
                patch.object(app_mod, "fetch_chesscom_account_badge", return_value={"username": "BraveEndgame917", "banned": False, "ratings": {"blitz": 2193}}),
                patch("app.threading.Timer") as mock_timer,
            ):
                mock_timer.return_value = MagicMock()
                res_retry = app_mod.ChessAssistantWindow._run_auto_publish_after_goal(win, "acc_77", target_elo=2200)
            self.assertFalse(res_retry.get("ok"))
            self.assertEqual(res_retry.get("error"), "below_target_elo")
            mock_timer.assert_called_once()
            self.assertIn("acc_77", win._auto_publish_timers)

    def test_headless_stealth_does_not_recurse_on_frozen_cdp_and_relaunch_probes_js(self) -> None:
        from board_reader import ChessComReader
        from autopilot import AutopilotWorker, has_search_collision
        from config import AppConfig

        # 1) Frozen CDP renderer timing out on Page.enable must NOT trigger recursive _apply_headless_stealth
        reader = ChessComReader()
        reader._is_headless = True
        reader._cdp_url = "http://127.0.0.1:9239"
        stealth_calls = 0
        orig_stealth = reader._apply_headless_stealth

        def _counting_stealth():
            nonlocal stealth_calls
            stealth_calls += 1
            return orig_stealth()

        fake_ws = MagicMock()
        fake_ws.recv.side_effect = TimeoutError("renderer hung")
        with (
            patch.object(reader, "_apply_headless_stealth", side_effect=_counting_stealth),
            patch.object(reader, "_find_chess_ws_url", return_value="ws://offline"),
            patch("board_reader.connect", return_value=fake_ws),
        ):
            res = reader.send_cdp("Page.enable", timeout=0.2)
        self.assertIsNone(res)
        self.assertEqual(stealth_calls, 1)
        self.assertFalse(reader._in_stealth)

        # 2) _ensure_cdp_or_relaunch must kill & relaunch when attach succeeds but JS evaluate returns None
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            with patch("autopilot.ChessComReader"), patch("autopilot.UnifiedEngineService"):
                worker = AutopilotWorker(
                    base,
                    AppConfig(autopilot_headless=True),
                    {"id": "acc_95", "username": "SwiftFile145", "dir": "browser_profiles/acc_95"},
                    lambda st: None,
                    lambda line, kind: None,
                    cdp_port=9240,
                )
            worker.reader.attach_cdp.return_value = None
            worker.reader.evaluate_js.return_value = None  # browser HTTP alive, renderer frozen
            worker.reader.is_connected.return_value = True
            with patch("autopilot.close_cdp_browser") as close_mock:
                ok = worker._ensure_cdp_or_relaunch("https://www.chess.com/play/online")
            self.assertTrue(ok)
            close_mock.assert_called_once_with("http://127.0.0.1:9240", timeout=3.0)
            worker.reader.launch_stealth_browser.assert_called_once()

            # 3) Stale or reconnecting worker must NOT freeze other pool bots in anti-self-match guard
            worker.state.running = True
            worker.state.phase = "searching"
            worker._last_dom_ok_at = 100.0
            worker._is_reconnecting = True
            hit_reconn, _ = has_search_collision("3", worker.get_guard_snapshot(), now_mono=102.0)
            self.assertFalse(hit_reconn)

            worker._is_reconnecting = False
            hit_stale, _ = has_search_collision("3", worker.get_guard_snapshot(), now_mono=115.0)
            self.assertFalse(hit_stale)

    def test_headless_ban_error_closes_browser_in_finally(self) -> None:
        from autopilot import AutopilotWorker
        from config import AppConfig

        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            with patch("autopilot.ChessComReader") as MockReader, \
                 patch("autopilot.UnifiedEngineService"), \
                 patch("autopilot._find_cdp_port_owning_dir", return_value=None), \
                 patch("autopilot.close_cdp_browser") as close_mock:
                r = MockReader.return_value
                r.evaluate_js.return_value = {"username": "CalmFork557", "hasBanBanner": True, "gameOver": {"visible": False}}
                worker = AutopilotWorker(
                    base,
                    AppConfig(autopilot_headless=True),
                    {"id": "acc_86", "username": "CalmFork557", "dir": "browser_profiles/acc_86"},
                    lambda st: None,
                    lambda line, kind: None,
                    cdp_port=9234,
                )
                worker._wait = lambda _sec: False
                worker._run_loop()
            self.assertEqual(worker.state.phase, "error")
            close_mock.assert_called_once_with("http://127.0.0.1:9234")

    def test_publish_dedup_guard_archive_elo_sync_and_queue_priority(self) -> None:
        import app as app_mod
        from config import AppConfig
        from eldorado_api import SellerVault
        from game_tracker import enrich_badge_with_latest_game

        # 1) Archive latest game catches /stats CDN lag when end_time > stats last.date
        stale_badge = {
            "username": "laguser2105",
            "banned": False,
            "ratings": {"blitz": 2000, "bullet": None, "rapid": None},
            "modes": [{"code": "B", "label": "Blitz", "rating": 2000}],
            "stats_dates": {"blitz": 1000},
        }
        arch_resp = MagicMock(ok=True)
        arch_resp.json.return_value = {"archives": ["https://api.chess.com/pub/player/laguser2105/games/2026/12"]}
        games_resp = MagicMock(ok=True)
        games_resp.json.return_value = {
            "games": [
                {"rules": "chess", "rated": True, "time_class": "blitz", "end_time": 1200, "white": {"username": "LagUser2105", "rating": 2105}, "black": {"username": "Opp", "rating": 2090}},
            ]
        }
        with patch("game_tracker.requests.get", side_effect=[arch_resp, games_resp]):
            fresh_badge = enrich_badge_with_latest_game("LagUser2105", stale_badge)
        self.assertEqual(fresh_badge["ratings"]["blitz"], 2105)

        with tempfile.TemporaryDirectory() as tmpdir:
            base = Path(tmpdir)
            vault = SellerVault(base / "vault.json")
            vault.update_eldorado({"cached_offer_image": {"smallImage": "s.jpg", "largeImage": "l.jpg", "originalSizeImage": "o.jpg"}})
            vault.save_account("acc_2105", {
                "status": "ready",
                "username": "LagUser2105",
                "chess_email": "lag2105@outlook.com",
                "chess_password": "Pw!",
                "mail_password": "Mp!",
                "title": "♟️✨Chess Account ✨Blitz 2000 • Bullet 2000 • Rapid 2000 - Instant Delivery⚡",
                "price": 1.98,
                "email_verified": True,
                "chess_email_verified": True,
            })

            # 2) Duplicate Paused offer already on Eldorado blocks new creation & backfills vault
            api_mock = MagicMock()
            api_mock.token_status.return_value = {"has_credentials": True}
            api_mock.find_existing_offer_for_account.return_value = {"ok": True, "found": True, "offer_id": "off-paused-1", "state": "Paused"}
            win = SimpleNamespace(
                cfg=AppConfig(autopilot_target_elo=2100, autopilot_time_control="3", autopilot_smart_quota_allocation=True, browser_profiles=[
                    {"id": "default", "label": "Main", "username": "", "dir": "browser_profile"},
                    {"id": "acc_1500", "label": "A1500", "username": "User1500", "dir": "browser_profiles/acc_1500"},
                    {"id": "acc_2160", "label": "A2160", "username": "User2160", "dir": "browser_profiles/acc_2160"},
                ]),
                _sale_server=SimpleNamespace(vault=vault, api=api_mock, reserve=None),
                _shutting_down=False,
                _ap_states={},
                _autopilot_workers={},
                _pending_queue_launches=set(),
                _pool_assigned_targets={},
                _auto_publish_timers={},
                _auto_publish_inflight=set(),
                _queue_advanced_for=set(),
                _get_profile_entry=lambda pid: {"id": pid, "username": "LagUser2105", "dir": f"browser_profiles/{pid}"},
                _get_badges_snapshot=lambda: {"laguser2105": fresh_badge, "user1500": {"ratings": {"blitz": 1500}}, "user2160": {"ratings": {"blitz": 2160}}},
                _on_autopilot_log=lambda pid, line, kind: None,
                _emit_js=lambda msg: None,
                _emit_pool_state=lambda: None,
                _build_sale_statuses=lambda: {"acc_1500": "ready", "acc_2160": "ready"},
                signals=None,
            )
            with (
                patch.object(app_mod, "BASE_DIR", base),
                patch.object(app_mod, "fetch_chesscom_account_badge", return_value=fresh_badge),
                patch.object(app_mod, "verify_account_mail_ready", return_value={"ok": True, "verified": True, "message": "OK"}),
            ):
                dup_res = app_mod.ChessAssistantWindow._publish_profile_to_eldorado(win, "acc_2105", require_goal_elo=False)
            self.assertFalse(dup_res.get("ok"))
            self.assertTrue(dup_res.get("duplicate"))
            api_mock.create_account_offer.assert_not_called()
            self.assertEqual(vault.get_account("acc_2105").get("status"), "listed")
            self.assertEqual(vault.get_account("acc_2105").get("offer_id"), "off-paused-1")

            # 3) Reset vault to ready and ensure fresh ELO 2105 overwrites stale "Blitz 2000" title & $1.98 price -> Blitz 2105 + $2.48
            vault.save_account("acc_2105", {"status": "ready", "offer_id": ""})
            api_mock.find_existing_offer_for_account.return_value = {"ok": True, "found": False}
            api_mock.create_account_offer.return_value = {"ok": True, "data": {"id": "off-new-2105"}}
            with (
                patch.object(app_mod, "BASE_DIR", base),
                patch.object(app_mod, "fetch_chesscom_account_badge", return_value=fresh_badge),
                patch.object(app_mod, "verify_account_mail_ready", return_value={"ok": True, "verified": True, "message": "OK"}),
            ):
                ok_res = app_mod.ChessAssistantWindow._publish_profile_to_eldorado(win, "acc_2105", require_goal_elo=False)
            self.assertTrue(ok_res.get("ok"))
            sent_draft = api_mock.create_account_offer.call_args.args[0]
            self.assertTrue(sent_draft["title"].startswith("Chess.com 2100+ Blitz · Rapid 2000+ · "))
            self.assertIn("🏆 Blitz rating: 2105 Elo", sent_draft["description"])
            self.assertIn("🏆 Rapid rating: Unrated", sent_draft["description"])
            self.assertEqual(sent_draft["price"], 2.48)

            # 4) Near-promotion account (2160 ELO -> 2200 bracket deficit) is prioritized first in Pool queue ahead of 1500
            vault.update_eldorado({"market_quotas": {"2000": 2, "2100": 2, "2200": 2, "2300": 2, "2400": 2}})
            vault.save_account("acc_1500", {"status": "ready", "username": "User1500", "chess_email": "u15@outlook.com", "chess_password": "pw"})
            vault.save_account("acc_2160", {"status": "ready", "username": "User2160", "chess_email": "u2160@outlook.com", "chess_password": "pw"})
            win._build_market_quotas_snapshot = lambda: app_mod.ChessAssistantWindow._build_market_quotas_snapshot(win)
            with patch.object(app_mod, "BASE_DIR", base), patch.object(app_mod, "normalize_browser_profiles"):
                q_pids = app_mod.ChessAssistantWindow._get_eligible_queue_pids(win)
            self.assertEqual(q_pids[0], "acc_2160")

    def test_post_blitz_calibration_bullet_2plus1_then_rapid_at_blitz_speed_and_profile_verify(self) -> None:
        from autopilot import AutopilotWorker, TIME_CONTROL_META, normalize_time_control
        from config import AppConfig
        from game_tracker import build_inspect_member_profile_js
        from stealth import compute_human_delay
        import chess

        # 1) Normalize 2|1 bullet formats cleanly
        self.assertEqual(normalize_time_control("2 | 1"), "2|1")
        self.assertEqual(normalize_time_control("2 min | 1"), "2|1")
        self.assertEqual(normalize_time_control("2 + 1s"), "2|1")
        self.assertEqual(normalize_time_control("1 | 1"), "1|1")
        self.assertEqual(normalize_time_control("1 min | 1"), "1|1")
        self.assertIn("2 min | 1", TIME_CONTROL_META["2|1"]["matches"])
        self.assertIn("1 min | 1", TIME_CONTROL_META["1|1"]["matches"])
        profile_js = build_inspect_member_profile_js("TestUser")
        self.assertIn('"testuser"', profile_js)
        self.assertIn("/stats/live/blitz", profile_js)

        # 2) Post-Blitz stage transitions: Blitz goal -> Bullet (2|1) -> Rapid (10 min at Blitz speed) -> verify profile -> done
        with tempfile.TemporaryDirectory() as tmpdir:
            base = Path(tmpdir)
            logs: list[str] = []
            cfg = AppConfig(
                autopilot_time_control="3",
                autopilot_target_elo=2000,
                autopilot_target_winrate=90,
                autopilot_max_games=10,
                autopilot_calibrate_bullet_rapid=True,
            )
            with patch("autopilot.ChessComReader") as MockReader, patch("autopilot.UnifiedEngineService"):
                r = MockReader.return_value
                r.is_connected.return_value = True
                r.evaluate_js.return_value = {"ok": True, "wrong_profile": False, "ratings": {"blitz": 2015, "bullet": 1712, "rapid": 1698}}
                worker = AutopilotWorker(
                    base,
                    cfg,
                    {"id": "acc_cal", "username": "CalibUser2015", "dir": "browser_profiles/acc_cal"},
                    lambda st: None,
                    lambda line, kind: logs.append(line),
                    cdp_port=9235,
                )
                worker._wait = lambda _sec: False

                # Even after 10 Blitz games, reaching >=2000 triggers Bullet 2|1 placement instead of stopping
                worker.state.games_played = 10
                with patch.object(worker, "_check_remaining_calibration_stages", return_value=["bullet", "rapid"]):
                    act1 = worker._advance_after_goal_or_stage_end(2015)
                self.assertEqual(act1, "switched")
                self.assertEqual(worker.state.time_control, "2|1")
                self.assertEqual(worker.state.category, "bullet")
                self.assertEqual(worker.state.calibration_stage, "bullet")
                self.assertNotEqual(worker.state.phase, "done")
                # During calibration stages against ~1500 placement opponents, stay in safe 2050..2200 ELO band
                cal_plan = worker._get_winrate_plan(1500)
                self.assertEqual(cal_plan["target_winrate"], 100)
                self.assertGreaterEqual(cal_plan["winrate_baseline_elo"], 2050)
                self.assertLessEqual(cal_plan["winrate_baseline_elo"], 2200)

                # Even if Bullet fallback retries finish without pairing (_stage_attempts=4), Rapid stage STILL runs next
                worker._stage_games_played = 0
                worker._stage_attempts = 4
                act_bullet_skip = worker._advance_after_goal_or_stage_end(None)
                self.assertEqual(act_bullet_skip, "switched")
                self.assertEqual(worker.state.time_control, "10")
                self.assertEqual(worker.state.calibration_stage, "rapid")

                # Reset back to Bullet to verify normal 1-game Bullet -> Rapid transition too
                worker._calibration_queue.appendleft("rapid")
                worker._enter_next_calibration_stage("bullet")
                worker._stage_games_played = 1
                worker._stage_ratings["bullet"] = 1712
                act2 = worker._advance_after_goal_or_stage_end(1712)
                self.assertEqual(act2, "switched")
                self.assertEqual(worker.state.time_control, "10")
                self.assertEqual(worker.state.category, "rapid")
                self.assertEqual(worker.state.calibration_stage, "rapid")

                # Rapid calibration plays at Blitz speed (not slow Rapid delays)
                board = chess.Board()
                with patch("stealth.random.lognormvariate", return_value=2.0), patch("stealth.random.uniform", return_value=0.5):
                    rec_rapid_blitz_speed = compute_human_delay(board, 50, adaptive=True, remaining_sec=590.0, time_control_cat="blitz")
                    rec_slow_rapid = compute_human_delay(board, 50, adaptive=True, remaining_sec=590.0, time_control_cat="rapid")
                self.assertLessEqual(rec_rapid_blitz_speed.delay_sec, rec_slow_rapid.delay_sec)

                # Simulate 1 Rapid game completed -> navigates /member/<username>, verifies all 3 real ranks, restores Blitz TC, phase=done
                worker._stage_games_played = 1
                worker._stage_ratings["rapid"] = 1698
                with patch("autopilot.fetch_chesscom_account_badge", return_value={
                    "username": "calibuser2015",
                    "banned": False,
                    "ratings": {"blitz": 2015, "bullet": 1712, "rapid": 1698},
                    "game_counts": {"blitz": 10, "bullet": 1, "rapid": 1},
                    "profile_verified": True,
                }):
                    act3 = worker._advance_after_goal_or_stage_end(1698)
                self.assertEqual(act3, "done")
                self.assertEqual(worker.state.phase, "done")
                self.assertEqual(worker.state.time_control, "3")
                self.assertEqual(worker.state.current_rating, 2015)
                self.assertEqual(worker.state.verified_ratings, {"blitz": 2015, "bullet": 1712, "rapid": 1698})
                r.navigate.assert_any_call("https://www.chess.com/member/CalibUser2015")

    def test_fetch_category_rating_uses_live_callback_and_post_game_retry_catches_goal(self) -> None:
        import autopilot as ap_mod
        from autopilot import AutopilotWorker, TIME_CONTROL_META, fetch_chesscom_category_rating
        from config import AppConfig

        # 1) Live /callback/member/stats overrides lagging /pub/stats
        with patch.object(
            ap_mod,
            "fetch_chesscom_web_member_stats",
            return_value={"ok": True, "ratings": {"blitz": 2219, "bullet": None, "rapid": None}, "game_counts": {"blitz": 17, "bullet": 0, "rapid": 0}},
        ):
            self.assertEqual(fetch_chesscom_category_rating("CoolFork323", "chess_blitz"), 2219)
            # Zero-game Bullet mode must NOT fall back to a fake 1500 seed rating
            with patch.object(ap_mod.requests, "get", return_value=SimpleNamespace(ok=True, json=lambda: {"chess_bullet": {"last": {"rating": 1500}}})):
                self.assertIsNone(fetch_chesscom_category_rating("CoolFork323", "chess_bullet"))

        # 2) Post-game finalization waits and retries once if ELO equals pre-game ELO after a win
        with tempfile.TemporaryDirectory() as tmp:
            logs: list[str] = []
            with patch("autopilot.ChessComReader"), patch("autopilot.UnifiedEngineService"):
                worker = AutopilotWorker(
                    Path(tmp),
                    AppConfig(autopilot_time_control="3", autopilot_target_elo=2200),
                    {"id": "acc_cf", "username": "CoolFork323", "dir": "browser_profiles/acc_cf"},
                    lambda _s: None,
                    lambda line, _kind: logs.append(line),
                )
            worker.state.username = "CoolFork323"
            worker.state.current_rating = 2192
            worker.state.games_played = 3
            worker.state.wins = 2
            worker.state.draws = 1
            waits: list[float] = []
            worker._wait = lambda sec: (waits.append(float(sec)) and False)
            tc_meta = TIME_CONTROL_META["3"]
            with patch.object(worker, "_refresh_official_rating", side_effect=[2192, 2219]) as m_ref, \
                 patch.object(worker, "_check_post_game_ban", return_value=False):
                stopped = worker._finalize_completed_game_rating(
                    tc_meta,
                    wdl_fr="Victoire",
                    fallback_rating=2192,
                    wait_for_sync=True,
                )
            self.assertFalse(stopped)
            self.assertEqual(m_ref.call_count, 2)
            self.assertEqual(len(waits), 2)
            self.assertTrue(any("ELO : 2219" in l for l in logs))

    def test_check_listed_bans_async_triggers_auto_removal_and_clears_offer_id(self) -> None:
        import threading
        import time
        import app as app_mod
        from config import AppConfig
        from eldorado_api import SellerVault

        with tempfile.TemporaryDirectory() as tmp:
            tpath = Path(tmp)
            vault = SellerVault(tpath / "seller_vault.json")
            vault.save_account("acc_ban", {
                "username": "ListedBanned",
                "status": "listed",
                "offer_id": "off-ban-1",
                "last_listing_url": "https://www.eldorado.gg/account-offers/off-ban-1",
                "chess_email": "ban@outlook.com",
            })
            vault.save_account("acc_ok", {
                "username": "ListedHealthy",
                "status": "listed",
                "offer_id": "off-ok-1",
                "chess_email": "ok@outlook.com",
            })
            vault.save_account("acc_sold", {
                "username": "SoldBanned",
                "status": "sold",
                "offer_id": "off-sold-1",
                "chess_email": "sold@outlook.com",
            })

            api_mock = MagicMock()
            api_mock.remove_active_offer_for_account.return_value = {"ok": True, "removed": True, "action": "deleted", "offer_id": "off-ban-1"}
            reserve_mock = MagicMock()
            win = app_mod.ChessAssistantWindow.__new__(app_mod.ChessAssistantWindow)
            win.cfg = AppConfig(browser_profiles=[
                {"id": "acc_ban", "username": "ListedBanned", "label": "Ban"},
                {"id": "acc_ok", "username": "ListedHealthy", "label": "Healthy"},
                {"id": "acc_sold", "username": "SoldBanned", "label": "Sold"},
            ])
            win._stop_worker = False
            win._listed_ban_busy = False
            win._badges_lock = threading.Lock()
            win._account_badges = {}
            win._badges_fetched_at = {}
            win._autopilot_workers = {}
            win._pool_assigned_targets = {}
            win._emit_js = MagicMock()
            win._emit_pool_state = MagicMock()
            win.emit_reserve_state = MagicMock()
            win._safe_emit = MagicMock()
            win.refresh_account_badges_async = MagicMock()
            win._sale_server = SimpleNamespace(
                vault=vault,
                api=api_mock,
                reserve=reserve_mock,
                _add_log=MagicMock(),
            )
            win._get_profile_entry = lambda pid: next((p for p in win.cfg.browser_profiles if p["id"] == pid), {"id": pid})
            win._get_badges_snapshot = lambda: dict(win._account_badges)
            win._build_sale_statuses = lambda: {}
            win._build_sale_details = lambda: {}

            emitted_bans: list[tuple[str, str]] = []
            win.signals = SimpleNamespace(
                ban_detected=SimpleNamespace(emit=lambda pid, reason: emitted_bans.append((pid, reason))),
                sale_statuses=object(),
            )

            def _fake_badge(uname: str, timeout: float = 3.5):
                if uname.lower() == "listedbanned":
                    return {"username": "listedbanned", "banned": True, "status": "closed"}
                if uname.lower() == "listedhealthy":
                    return {"username": "listedhealthy", "banned": False, "status": "basic", "ratings": {"blitz": 2150}}
                raise AssertionError(f"Sold account must never be queried: {uname}")

            with patch.object(app_mod, "fetch_chesscom_account_badge", side_effect=_fake_badge):
                app_mod.ChessAssistantWindow.check_listed_bans_async(win)
                deadline = time.monotonic() + 3.0
                while win._listed_ban_busy and time.monotonic() < deadline:
                    time.sleep(0.02)

            self.assertEqual(emitted_bans, [("acc_ban", "closed")])

            # Dispatching the emitted ban runs set_profile_banned -> deletes offer & clears offer_id/last_listing_url
            app_mod.ChessAssistantWindow.set_profile_banned(win, "acc_ban", True, "closed")
            deadline2 = time.monotonic() + 3.0
            while api_mock.remove_active_offer_for_account.call_count == 0 and time.monotonic() < deadline2:
                time.sleep(0.02)
            # Wait briefly for vault save after remove_active_offer_for_account
            for _ in range(50):
                if vault.get_account("acc_ban").get("status") == "ready" and not vault.get_account("acc_ban").get("offer_id"):
                    break
                time.sleep(0.02)
            api_mock.remove_active_offer_for_account.assert_called_once()
            saved_ban = vault.get_account("acc_ban")
            self.assertTrue(saved_ban.get("banned"))
            self.assertEqual(saved_ban.get("status"), "ready")
            self.assertEqual(saved_ban.get("offer_id"), "")
            self.assertEqual(saved_ban.get("last_listing_url"), "")

    def test_execution_state_guard_and_window_keep_awake_lifecycle(self) -> None:
        from types import SimpleNamespace
        from autopilot import _ExecutionStateGuard
        from app import ChessAssistantWindow

        guard = _ExecutionStateGuard("Chess Assistant Pro - test keep-awake")
        try:
            self.assertFalse(guard.active)
            guard.set_active(True)
            self.assertTrue(guard.active)
            guard.refresh()
            self.assertTrue(guard.active)
            guard.set_active(False)
            self.assertFalse(guard.active)
        finally:
            guard.release()

        win_guard = _ExecutionStateGuard("Chess Assistant Pro - window test")
        fake_win = SimpleNamespace(
            _shutting_down=False,
            _cleaned_up=False,
            _autopilot_workers={"acc_1": SimpleNamespace(state=SimpleNamespace(running=False))},
            _creator_busy=False,
            _pool_active=False,
            _pending_queue_launches=set(),
            _auto_publish_timers={},
            _keep_awake_guard=win_guard,
        )
        try:
            self.assertFalse(ChessAssistantWindow._sync_keep_awake_state(fake_win))
            self.assertFalse(win_guard.active)

            fake_win._autopilot_workers["acc_1"].state.running = True
            self.assertTrue(ChessAssistantWindow._sync_keep_awake_state(fake_win))
            self.assertTrue(win_guard.active)

            fake_win._autopilot_workers["acc_1"].state.running = False
            fake_win._pool_active = True
            self.assertTrue(ChessAssistantWindow._sync_keep_awake_state(fake_win))
            self.assertTrue(win_guard.active)

            fake_win._pool_active = False
            fake_win._creator_busy = True
            self.assertTrue(ChessAssistantWindow._sync_keep_awake_state(fake_win))
            self.assertTrue(win_guard.active)

            fake_win._creator_busy = False
            self.assertFalse(ChessAssistantWindow._sync_keep_awake_state(fake_win))
            self.assertFalse(win_guard.active)

            fake_win._pool_active = True
            fake_win._shutting_down = True
            self.assertFalse(ChessAssistantWindow._sync_keep_awake_state(fake_win))
            self.assertFalse(win_guard.active)
        finally:
            win_guard.release()

    def test_refresh_badges_protects_all_modes_and_uses_web_stats_on_pub_lag(self) -> None:
        import threading
        import time
        from types import SimpleNamespace
        from unittest.mock import patch
        from config import AppConfig
        import app as app_mod

        with tempfile.TemporaryDirectory() as tmpdir:
            base = Path(tmpdir)
            vault = SellerVault(base / "vault.json")
            vault.save_account("acc_114", {
                "username": "CleverCheck7383",
                "status": "listed",
                "blitz_elo": 2014,
                "bullet_elo": 2009,
                "rapid_elo": 2005,
            })
            emits: list[dict] = []
            cfg = AppConfig(
                browser_profiles=[{"id": "acc_114", "label": "Compte #114", "username": "CleverCheck7383", "dir": "browser_profiles/acc_114"}],
            )
            win = SimpleNamespace(
                cfg=cfg,
                _badges_lock=threading.Lock(),
                _account_badges={},
                _badges_fetched_at={},
                _live_rating_hints={},
                _ap_states={"acc_114": {
                    "phase": "done",
                    "running": False,
                    "time_control": "3",
                    "current_rating": 2014,
                    "verified_ratings": {"blitz": 2014, "bullet": 2009, "rapid": 2005},
                }},
                _sale_server=SimpleNamespace(vault=vault),
                _stop_worker=False,
                _build_sale_statuses=lambda: {"acc_114": "listed"},
                _emit_js=lambda payload: emits.append(payload),
                set_profile_banned=lambda *a, **k: None,
            )

            # Updating blitz, bullet, then rapid live hints must keep all 3 categories intact
            app_mod.ChessAssistantWindow._update_live_account_badge(win, "CleverCheck7383", "3", 2014)
            app_mod.ChessAssistantWindow._update_live_account_badge(win, "CleverCheck7383", "2|1", 2009)
            app_mod.ChessAssistantWindow._update_live_account_badge(win, "CleverCheck7383", "10", 2005)
            self.assertEqual(
                app_mod.ChessAssistantWindow._extract_live_rating_hint(win._live_rating_hints, "clevercheck7383", "blitz"),
                2014,
            )
            self.assertEqual(
                app_mod.ChessAssistantWindow._extract_live_rating_hint(win._live_rating_hints, "clevercheck7383", "bullet"),
                2009,
            )
            self.assertEqual(
                app_mod.ChessAssistantWindow._extract_live_rating_hint(win._live_rating_hints, "clevercheck7383", "rapid"),
                2005,
            )

            # Targeted 95s refresh must ask include_web_stats=True and return live 2014/2009/2005
            seen_calls: list[tuple[str, bool]] = []

            def fake_fetch(uname: str, timeout: float = 4.0, include_web_stats: bool = False) -> dict:
                seen_calls.append((uname, include_web_stats))
                if include_web_stats:
                    return {
                        "username": uname.lower(),
                        "banned": False,
                        "profile_verified": True,
                        "ratings": {"blitz": 2014, "bullet": 2009, "rapid": 2005},
                        "modes": [
                            {"code": "B", "label": "Blitz", "rating": 2014},
                            {"code": "Bu", "label": "Bullet", "rating": 2009},
                            {"code": "R", "label": "Rapide", "rating": 2005},
                        ],
                        "game_counts": {"blitz": 6, "bullet": 1, "rapid": 1},
                    }
                return {
                    "username": uname.lower(),
                    "banned": False,
                    "ratings": {"blitz": 1904, "bullet": None, "rapid": None},
                    "modes": [{"code": "B", "label": "Blitz", "rating": 1904}],
                    "game_counts": {"blitz": 4, "bullet": 0, "rapid": 0},
                }

            def _wait_badge_refresh(target_username: str = "") -> None:
                deadline = time.monotonic() + 2.0
                app_mod.ChessAssistantWindow.refresh_account_badges_async(win, force=True, target_username=target_username)
                while "clevercheck7383" not in win._badges_fetched_at and time.monotonic() < deadline:
                    time.sleep(0.01)

            with patch.object(app_mod, "fetch_chesscom_account_badge", side_effect=fake_fetch):
                _wait_badge_refresh("CleverCheck7383")
            self.assertEqual(seen_calls[-1], ("CleverCheck7383", True))
            b1 = win._account_badges["clevercheck7383"]
            self.assertEqual(b1["ratings"], {"blitz": 2014, "bullet": 2009, "rapid": 2005})

            # Bulk refresh hits /pub/player lag (1904) -> auto-escalates to include_web_stats=True
            seen_calls.clear()
            win._badges_fetched_at.clear()
            with patch.object(app_mod, "fetch_chesscom_account_badge", side_effect=fake_fetch):
                _wait_badge_refresh("")
            self.assertEqual(seen_calls, [("CleverCheck7383", False), ("CleverCheck7383", True)])
            b2 = win._account_badges["clevercheck7383"]
            self.assertEqual(b2["ratings"], {"blitz": 2014, "bullet": 2009, "rapid": 2005})

            # Even with 1-arg mock (no web stats support), stale 1904 never overwrites known 2014/2009/2005
            win._badges_fetched_at.clear()
            with patch.object(app_mod, "fetch_chesscom_account_badge", return_value=fake_fetch("CleverCheck7383", include_web_stats=False)):
                _wait_badge_refresh("")
            b3 = win._account_badges["clevercheck7383"]
            self.assertEqual(b3["ratings"], {"blitz": 2014, "bullet": 2009, "rapid": 2005})

    def test_pool_eligibility_keeps_uncalibrated_blitz_goal_account_queued(self) -> None:
        from types import SimpleNamespace
        from config import AppConfig
        import app as app_mod

        with tempfile.TemporaryDirectory() as tmpdir:
            base = Path(tmpdir)
            vault = SellerVault(base / "vault.json")
            vault.save_account("acc_118", {"username": "SharpRook6395", "status": "ready", "chess_email": "sr@outlook.com", "chess_password": "pw"})
            vault.save_account("acc_119", {"username": "DoneBoth119", "status": "ready", "chess_email": "db@outlook.com", "chess_password": "pw"})
            cfg = AppConfig(
                autopilot_time_control="3",
                autopilot_target_elo=2000,
                autopilot_smart_quota_allocation=False,
                autopilot_calibrate_bullet_rapid=True,
                browser_profiles=[
                    {"id": "default", "label": "Main", "username": "", "dir": "browser_profile"},
                    {"id": "acc_118", "label": "Compte #118", "username": "SharpRook6395", "dir": "browser_profiles/acc_118"},
                    {"id": "acc_119", "label": "Compte #119", "username": "DoneBoth119", "dir": "browser_profiles/acc_119"},
                ],
            )
            badges = {
                "sharprook6395": {
                    "username": "sharprook6395",
                    "banned": False,
                    "ratings": {"blitz": 2027, "bullet": None, "rapid": None},
                    "game_counts": {"blitz": 5, "bullet": 0, "rapid": 0},
                },
                "doneboth119": {
                    "username": "doneboth119",
                    "banned": False,
                    "ratings": {"blitz": 2027, "bullet": 2010, "rapid": 2005},
                    "game_counts": {"blitz": 6, "bullet": 1, "rapid": 1},
                },
            }
            fake_win = SimpleNamespace(
                cfg=cfg,
                _ap_states={},
                _autopilot_workers={},
                _sale_server=SimpleNamespace(vault=vault),
                _build_sale_statuses=lambda: {"acc_118": "ready", "acc_119": "ready"},
                _get_badges_snapshot=lambda: badges,
            )
            q_pids = app_mod.ChessAssistantWindow._get_eligible_queue_pids(fake_win)
            self.assertIn("acc_118", q_pids)
            self.assertNotIn("acc_119", q_pids)

    def test_zero_move_abort_and_unrated_dom_rating_do_not_finish_calibration_or_hallucinate_2000(self) -> None:
        from autopilot import AutopilotWorker, TIME_CONTROL_META
        from config import AppConfig
        import board_reader as br_mod

        self.assertIn("return 'ABORTED'", br_mod._READ_BOARD_JS)

        with tempfile.TemporaryDirectory() as tmpdir:
            base = Path(tmpdir)
            logs: list[str] = []
            cfg = AppConfig(autopilot_time_control="3", autopilot_target_elo=2000, autopilot_calibrate_bullet_rapid=True)
            with patch("autopilot.ChessComReader"), patch("autopilot.UnifiedEngineService"):
                worker = AutopilotWorker(
                    base,
                    cfg,
                    {"id": "acc_118", "label": "#118", "dir": "p118", "username": "SharpRook6395"},
                    on_state=lambda _s: None,
                    on_log=lambda msg, _k="info": logs.append(msg),
                )
            worker.state.username = "SharpRook6395"
            worker._enter_next_calibration_stage("rapid")

            # Unrated Rapid DOM fallback (2000) when /callback/member/stats confirms 0 Rapid games must NOT write 2000 to _stage_ratings
            zero_web = {
                "username": "sharprook6395",
                "profile_verified": True,
                "ratings": {"blitz": 2027, "bullet": 2039, "rapid": None},
                "game_counts": {"blitz": 5, "bullet": 2, "rapid": 0},
            }
            with patch("autopilot.fetch_chesscom_account_badge", return_value=zero_web):
                worker._refresh_official_rating(TIME_CONTROL_META["10"], fallback_rating=2000, force_web_stats=True)
            self.assertNotIn("rapid", worker._stage_ratings)

            # High-rated placement opponent (e.g. 2128 in Bullet) scales ceiling above 2200 while keeping <=1500 gentle
            plan_1500 = worker._get_winrate_plan(opponent_rating=1500)
            self.assertLessEqual(plan_1500["winrate_baseline_elo"], 2200)
            with patch("autopilot.plan_game_strength", return_value={"winrate_observed_pct": None, "winrate_sample_size": 0, "winrate_baseline_elo": 2400, "winrate_limited": False}) as mock_plan:
                worker._get_winrate_plan(opponent_rating=2128)
                self.assertEqual(mock_plan.call_args.kwargs["ceiling"], 2400)

    def test_high_elo_climb_uses_natural_80_90_winrate_and_progressive_ceiling(self) -> None:
        from autopilot import AutopilotWorker, effective_autopilot_winrate, high_elo_ceiling
        from config import AppConfig
        from engines import compute_adaptive_base_elo
        from winrate_control import plan_game_strength

        self.assertEqual(effective_autopilot_winrate(100, 2400), 90)
        self.assertEqual(effective_autopilot_winrate(100, 2300), 92)
        self.assertEqual(effective_autopilot_winrate(100, 2200), 95)
        self.assertEqual(effective_autopilot_winrate(100, 2100), 95)
        self.assertEqual(effective_autopilot_winrate(100, 2000), 95)
        self.assertEqual(effective_autopilot_winrate(100, 1800), 100)
        self.assertEqual(effective_autopilot_winrate(90, 2400), 90)
        self.assertEqual(effective_autopilot_winrate(80, 2400), 80)
        self.assertEqual(effective_autopilot_winrate(100, 2400, in_calibration=True), 100)

        from autopilot import high_elo_stint_game_limit, high_elo_rotation_cooldown_sec
        self.assertEqual(high_elo_stint_game_limit(2200, 1850), 3)
        self.assertEqual(high_elo_stint_game_limit(2400, 2100), 1)
        self.assertLessEqual(high_elo_rotation_cooldown_sec(2100, target_elo=2200), 360)

        from stealth import compute_human_delay
        import chess
        b_late = chess.Board()
        for san in ("e4", "e5", "Nf3", "Nc6", "Bb5", "a6", "Ba4", "Nf6", "O-O", "Be7"):
            b_late.push_san(san)
        fast_low_clk = compute_human_delay(b_late, eval_gap_cp=20, adaptive=True, remaining_sec=22.0, time_control_cat="blitz")
        self.assertLessEqual(fast_low_clk.delay_sec, 0.30)

        # Target 85% works cleanly in winrate_control & compute_adaptive_base_elo
        p85 = plan_game_strength(
            [],
            username="HighEloBot",
            profile_id="acc_hi",
            time_control="3",
            target=85,
            opponent_elo=1500,
            ceiling=high_elo_ceiling(2400, 1500, 1500),
        )
        self.assertEqual(p85["target_winrate"], 85)
        self.assertLessEqual(p85["winrate_baseline_elo"], 1800)
        soft_elo = compute_adaptive_base_elo(
            2000, opp_rating=1900, my_rating=1920, target_winrate=85, game_roll=5, apply_rating_ceiling=True
        )
        self.assertLess(soft_elo, 1960)

        with tempfile.TemporaryDirectory() as tmpdir:
            base = Path(tmpdir)
            cfg = AppConfig(autopilot_time_control="3", autopilot_target_elo=2400, autopilot_target_winrate=100)
            with patch("autopilot.ChessComReader"), patch("autopilot.UnifiedEngineService"):
                worker = AutopilotWorker(
                    base,
                    cfg,
                    {"id": "acc_2400", "label": "#2400", "dir": "p2400", "username": "High2400"},
                    on_state=lambda _s: None,
                    on_log=lambda _m, _k="info": None,
                )
            worker.state.current_rating = 1650
            plan_early = worker._get_winrate_plan(opponent_rating=1620)
            self.assertEqual(plan_early["target_winrate"], 90)
            self.assertLessEqual(plan_early["winrate_baseline_elo"], 1950)

            worker.state.current_rating = 2320
            plan_late = worker._get_winrate_plan(opponent_rating=2300)
            self.assertEqual(plan_late["target_winrate"], 90)
            self.assertLessEqual(plan_late["winrate_baseline_elo"], 2520)

    def test_high_elo_stint_rotation_yields_pool_slot_and_preserves_phase(self) -> None:
        from autopilot import AutopilotWorker
        from config import AppConfig

        with tempfile.TemporaryDirectory() as tmpdir:
            base = Path(tmpdir)
            logs: list[str] = []
            cfg = AppConfig(
                autopilot_time_control="3",
                autopilot_target_elo=2400,
                autopilot_target_winrate=100,
                autopilot_queue_enabled=True,
            )
            with patch("autopilot.ChessComReader"), patch("autopilot.UnifiedEngineService"):
                worker = AutopilotWorker(
                    base,
                    cfg,
                    {"id": "acc_hi", "label": "#hi", "dir": "phi", "username": "HighClimb"},
                    on_state=lambda _s: None,
                    on_log=lambda msg, _k="info": logs.append(msg),
                    can_rotate_in_pool=lambda: True,
                )
            # Above 2050, after 1 completed Blitz game and goal not reached, rotate out cleanly
            worker.state.current_rating = 2120
            worker._stint_games_played = 1
            act = worker._advance_after_goal_or_stage_end(2120, allow_max_games_stop=True)
            self.assertEqual(act, "rotated")
            self.assertEqual(worker.state.phase, "rotated")
            self.assertGreaterEqual(worker.state.rotation_cooldown_sec, 660)

            # Reaching >= 2400 still proceeds to calibration/done instead of rotating away
            worker.state.phase = "pause"
            worker._calibration_checked = True
            worker._calibration_queue.clear()
            with patch.object(worker, "_verify_profile_ratings_before_done", return_value={"blitz": 2408}):
                act_done = worker._advance_after_goal_or_stage_end(2408, allow_max_games_stop=True)
            self.assertEqual(act_done, "done")
            self.assertEqual(worker.state.phase, "done")

    def test_pool_cooldown_rotation_skips_cooling_account_resumes_on_expiry_and_never_auto_publishes(self) -> None:
        import threading
        import time
        from types import SimpleNamespace
        from config import AppConfig
        import app as app_mod

        with tempfile.TemporaryDirectory() as tmpdir:
            base = Path(tmpdir)
            vault = SellerVault(base / "vault.json")
            vault.save_account("acc_a", {"username": "Alpha2400", "status": "ready", "chess_email": "a@outlook.com", "chess_password": "pw"})
            vault.save_account("acc_b", {"username": "Beta2400", "status": "ready", "chess_email": "b@outlook.com", "chess_password": "pw"})
            cfg = AppConfig(
                autopilot_time_control="3",
                autopilot_target_elo=2400,
                autopilot_queue_enabled=True,
                autopilot_max_concurrent=1,
                autopilot_smart_quota_allocation=False,
                autopilot_auto_publish_on_goal=True,
                browser_profiles=[
                    {"id": "default", "label": "Main", "username": "", "dir": "browser_profile"},
                    {"id": "acc_a", "label": "Compte #A", "username": "Alpha2400", "dir": "browser_profiles/acc_a"},
                    {"id": "acc_b", "label": "Compte #B", "username": "Beta2400", "dir": "browser_profiles/acc_b"},
                ],
            )
            badges = {
                "alpha2400": {"username": "alpha2400", "banned": False, "ratings": {"blitz": 2120}},
                "beta2400": {"username": "beta2400", "banned": False, "ratings": {"blitz": 2080}},
            }
            published_calls: list[str] = []
            launched_slots: list[str] = []
            filled_calls: list[int] = []
            toasts: list[dict] = []
            fake_win = SimpleNamespace(
                cfg=cfg,
                _pool_lock=threading.Lock(),
                _pool_active=True,
                _pool_stopping=False,
                _pool_manual_stopped=set(),
                _pool_cooldown_until={},
                _queue_advanced_for=set(),
                _pending_queue_launches=set(),
                _autopilot_workers={},
                _ap_states={},
                _last_pool_sig_by_pid={},
                _last_ap_emit_ts={},
                _sale_server=SimpleNamespace(vault=vault),
                _build_sale_statuses=lambda: {"acc_a": "ready", "acc_b": "ready"},
                _get_badges_snapshot=lambda: badges,
                _get_profile_entry=lambda pid: next((p for p in cfg.browser_profiles if p["id"] == pid), {}),
                _sync_reserve_progress_from_state=lambda *_a, **_kw: None,
                _update_live_account_badge=lambda *_a, **_kw: None,
                _any_autopilot_running=lambda: False,
                _emit_js=lambda payload: toasts.append(payload),
                _emit_browser_profiles=lambda: None,
                _emit_pool_state=lambda: None,
                _schedule_auto_publish_after_goal=lambda pid, **_kw: published_calls.append(pid),
                _launch_queued_profile_slot=lambda pid: (fake_win._pending_queue_launches.discard(pid), launched_slots.append(pid)),
                _fill_pool_slots_if_active=lambda: filled_calls.append(1) or 1,
            )
            fake_win._pick_next_autopilot_profile = lambda exclude_pid="": app_mod.ChessAssistantWindow._pick_next_autopilot_profile(fake_win, exclude_pid)

            with patch.object(app_mod, "_persist_win_config"), patch.object(app_mod.QTimer, "singleShot", side_effect=lambda _ms, fn: fn()):
                app_mod.ChessAssistantWindow._on_autopilot_state(
                    fake_win,
                    "acc_a",
                    {
                        "running": False,
                        "phase": "rotated",
                        "username": "Alpha2400",
                        "current_rating": 2120,
                        "target_elo": 2400,
                        "rotation_cooldown_sec": 720,
                        "stop_after_game": False,
                    },
                )

            # Auto-publish MUST NOT run on rotation pause; acc_a cools down while acc_b takes the Pool slot
            self.assertEqual(published_calls, [])
            self.assertGreater(fake_win._pool_cooldown_until.get("acc_a", 0.0), time.monotonic())
            self.assertEqual(launched_slots, ["acc_b"])
            q_pids = app_mod.ChessAssistantWindow._get_eligible_queue_pids(fake_win)
            self.assertNotIn("acc_a", q_pids)
            self.assertIn("acc_b", q_pids)

            # Pool snapshot shows 1 cooldown account with remaining seconds
            snap = app_mod.ChessAssistantWindow._build_pool_snapshot(fake_win)
            self.assertEqual(snap["cooldown_count"], 1)
            self.assertIn("acc_a", snap["cooldown_pids"])
            self.assertEqual(snap["states_by_profile"]["acc_a"], "cooldown")

            # Expiring cooldown unlocks acc_a and refills open Pool slot automatically
            fake_win._pool_cooldown_until["acc_a"] = time.monotonic() - 1.0
            app_mod.ChessAssistantWindow._check_pool_cooldowns(fake_win)
            self.assertNotIn("acc_a", fake_win._pool_cooldown_until)
            self.assertEqual(filled_calls, [1])
            q_pids_after = app_mod.ChessAssistantWindow._get_eligible_queue_pids(fake_win)
            self.assertIn("acc_a", q_pids_after)

    def test_g2g_isolation_vault_routes_and_prefill_never_affect_eldorado(self) -> None:
        import urllib.request
        from eldorado_api import compute_market_quotas_snapshot, sanitize_g2g_description
        from g2g_browser import (
            G2G_CDP_PORT,
            G2G_CHESS_CREATE_URL,
            format_g2g_delivery_payload,
            resolve_g2g_destination_url,
        )
        from sale_server import LocalSaleServer

        self.assertIn("/offers/v1/create", resolve_g2g_destination_url("sell"))
        self.assertIn("lgc_game_36378", G2G_CHESS_CREATE_URL)
        self.assertNotIn("https://", sanitize_g2g_description("Chess account https://spam.example ok"))

        with tempfile.TemporaryDirectory() as tmpdir:
            base = Path(tmpdir)
            (base / "ui" / "sale").mkdir(parents=True, exist_ok=True)
            profiles = [
                {"id": "acc_1", "label": "Compte #1", "username": "G2GChess2205", "dir": "browser_profiles/acc_1"},
                {"id": "acc_2", "label": "Compte #2", "username": "G2GReady2150", "dir": "browser_profiles/acc_2"},
            ]
            badges = {
                "g2gchess2205": {
                    "username": "g2gchess2205",
                    "banned": False,
                    "ratings": {"blitz": 2205, "bullet": 2201, "rapid": 2004},
                    "game_counts": {"blitz": 12, "bullet": 1, "rapid": 1},
                    "modes": [
                        {"code": "B", "label": "Blitz", "rating": 2205},
                        {"code": "Bu", "label": "Bullet", "rating": 2201},
                        {"code": "R", "label": "Rapide", "rating": 2004},
                    ],
                },
                "g2gready2150": {
                    "username": "g2gready2150",
                    "banned": False,
                    "ratings": {"blitz": 2150, "bullet": 2100, "rapid": 2010},
                    "game_counts": {"blitz": 10, "bullet": 1, "rapid": 1},
                    "modes": [
                        {"code": "B", "label": "Blitz", "rating": 2150},
                        {"code": "Bu", "label": "Bullet", "rating": 2100},
                        {"code": "R", "label": "Rapide", "rating": 2010},
                    ],
                },
            }
            srv = LocalSaleServer(lambda: profiles, lambda: badges, base_dir=base)
            # acc_1 belongs to Eldorado (listed)
            srv.vault.save_account("acc_1", {
                "username": "G2GChess2205",
                "chess_email": "g2gchess@outlook.com",
                "chess_password": "ChessPw123!",
                "mail_password": "MailPw456!",
                "status": "listed",
                "offer_id": "el-offer-99",
                "price": 2.98,
            })
            # acc_2 is ready and eligible for G2G
            srv.vault.save_account("acc_2", {
                "username": "G2GReady2150",
                "chess_email": "g2gready@outlook.com",
                "chess_password": "ChessPw789!",
                "mail_password": "MailPw987!",
                "status": "ready",
                "price": 2.48,
            })
            self.assertEqual(srv.g2g_browser.cdp_port, G2G_CDP_PORT)
            self.assertNotEqual(srv.g2g_browser.cdp_port, srv.browser.cdp_port)

            payload_txt = format_g2g_delivery_payload({
                "username": "G2GReady2150",
                "chess_login": "g2gready@outlook.com",
                "chess_password": "ChessPw789!",
                "chess_email": "g2gready@outlook.com",
                "mail_password": "MailPw987!",
                "mail_provider_url": "https://outlook.live.com/",
                "original_email": "Yes",
            })
            self.assertIn("Chess.com Username: G2GReady2150", payload_txt)
            self.assertIn("outlook.live.com", payload_txt)

            url = srv.start()
            try:
                tok = srv._token
                base_http = url.split("/?")[0]
                headers = {"X-Sale-Token": tok, "Content-Type": "application/json"}

                # 1. Cross-lock: Eldorado-listed acc_1 MUST be blocked from G2G listing & prefill
                req_blk_save = urllib.request.Request(
                    f"{base_http}/api/g2g/account/save",
                    data=json.dumps({"profile_id": "acc_1", "g2g_status": "listed"}).encode("utf-8"),
                    headers=headers,
                    method="POST",
                )
                with urllib.request.urlopen(req_blk_save, timeout=5) as resp:
                    r_blk = json.loads(resp.read().decode("utf-8"))
                    self.assertFalse(r_blk["ok"])
                    self.assertTrue(r_blk.get("eldorado_locked"))

                req_blk_pub = urllib.request.Request(
                    f"{base_http}/api/g2g/publish",
                    data=json.dumps({"profile_id": "acc_1"}).encode("utf-8"),
                    headers=headers,
                    method="POST",
                )
                with urllib.request.urlopen(req_blk_pub, timeout=5) as resp:
                    r_pub_blk = json.loads(resp.read().decode("utf-8"))
                    self.assertFalse(r_pub_blk["ok"])
                    self.assertTrue(r_pub_blk.get("eldorado_locked"))

                # 2. Ready acc_2 can prefill on G2G then be marked En vente G2G
                with patch.object(
                    srv.g2g_browser,
                    "prefill_offer_via_browser",
                    return_value={"ok": True, "step": "create_form", "matched_fields": ["platform", "title", "description", "price", "auto_delivery"], "needs_2fa": True},
                ) as mock_prefill:
                    req_pub = urllib.request.Request(
                        f"{base_http}/api/g2g/publish",
                        data=json.dumps({"profile_id": "acc_2"}).encode("utf-8"),
                        headers=headers,
                        method="POST",
                    )
                    with urllib.request.urlopen(req_pub, timeout=5) as resp_pub:
                        pub_res = json.loads(resp_pub.read().decode("utf-8"))
                        self.assertTrue(pub_res["ok"])
                        self.assertTrue(pub_res["needs_2fa"])
                        self.assertEqual(len(mock_prefill.call_args.kwargs.get("delivery_payload") or ""), len(payload_txt))

                req_save = urllib.request.Request(
                    f"{base_http}/api/g2g/account/save",
                    data=json.dumps({
                        "profile_id": "acc_2",
                        "g2g_status": "listed",
                        "g2g_price": 4.49,
                        "g2g_title": "Chess.com 2150+ Blitz Full Access",
                        "g2g_delivery_payload": payload_txt,
                    }).encode("utf-8"),
                    headers=headers,
                    method="POST",
                )
                with urllib.request.urlopen(req_save, timeout=5) as resp:
                    self.assertTrue(json.loads(resp.read().decode("utf-8"))["ok"])

                acc2_after = srv.vault.get_account("acc_2")
                self.assertEqual(acc2_after["status"], "ready")
                self.assertEqual(acc2_after["g2g_status"], "listed")
                self.assertEqual(float(acc2_after["g2g_price"]), 4.49)

                # 3. Cross-lock: G2G-listed acc_2 MUST be blocked from Eldorado publish & Eldorado quota ready pool
                req_el_blk = urllib.request.Request(
                    f"{base_http}/api/eldorado/publish_api",
                    data=json.dumps({"profile_id": "acc_2"}).encode("utf-8"),
                    headers=headers,
                    method="POST",
                )
                with urllib.request.urlopen(req_el_blk, timeout=5) as resp_el:
                    r_el = json.loads(resp_el.read().decode("utf-8"))
                    self.assertFalse(r_el["ok"])
                    self.assertTrue(r_el.get("g2g_locked"))

                mq = compute_market_quotas_snapshot((srv.vault.snapshot() or {}).get("accounts"), badges, profiles=profiles)
                self.assertEqual(len(mq.get("ready_accounts") or []), 0)

                with patch.object(srv.g2g_browser, "inspect_status", return_value={"connected": False, "logged_in": False, "url": "", "port": G2G_CDP_PORT}):
                    req_st = urllib.request.Request(f"{base_http}/api/state", headers={"X-Sale-Token": tok})
                    with urllib.request.urlopen(req_st, timeout=5) as resp_st:
                        st = json.loads(resp_st.read().decode("utf-8"))
                        self.assertIn("g2g", st)
                        self.assertIn("g2g_browser_status", st)
                        by_id = {x["profile_id"]: x for x in st["accounts"]}
                        self.assertEqual(by_id["acc_1"]["status"], "listed")
                        self.assertEqual(by_id["acc_2"]["g2g_status"], "listed")
                        self.assertFalse(by_id["acc_1"]["g2g_eligible"])
                        self.assertFalse(by_id["acc_2"]["g2g_eligible"])
            finally:
                srv.stop()

    def test_manual_mark_sold_automatically_removes_active_eldorado_offer(self) -> None:
        import urllib.request
        from sale_server import LocalSaleServer

        with tempfile.TemporaryDirectory() as tmpdir:
            base = Path(tmpdir)
            (base / "ui" / "sale").mkdir(parents=True, exist_ok=True)
            profiles = [{"id": "acc_84", "label": "Compte #84", "username": "KeenRook574", "dir": "browser_profiles/acc_84"}]
            srv = LocalSaleServer(lambda: profiles, lambda: {}, base_dir=base)
            srv.vault.update_eldorado({"client_id": "cid", "client_secret": "csec"})
            srv.vault.save_account("acc_84", {
                "username": "KeenRook574",
                "chess_email": "kr@outlook.com",
                "status": "listed",
                "offer_id": "offer-kr-84",
                "last_listing_url": "https://www.eldorado.gg/account-offers/offer-kr-84",
            })
            url = srv.start()
            try:
                tok = srv._token
                base_http = url.split("/?")[0]
                with patch.object(
                    srv.api,
                    "call_api",
                    return_value={"ok": True, "status": 200},
                ) as mock_call:
                    req = urllib.request.Request(
                        f"{base_http}/api/account/save",
                        data=json.dumps({
                            "profile_id": "acc_84",
                            "username": "KeenRook574",
                            "chess_email": "kr@outlook.com",
                            "status": "sold",
                            "eldorado_order_id": "",
                        }).encode("utf-8"),
                        headers={"X-Sale-Token": tok, "Content-Type": "application/json"},
                        method="POST",
                    )
                    with urllib.request.urlopen(req, timeout=5) as resp:
                        out = json.loads(resp.read().decode("utf-8"))
                self.assertTrue(out["ok"])
                self.assertTrue(out["eldorado_offer_removed"])
                mock_call.assert_called_once_with("DELETE", "/api/v1/account-management/me/offers/offer-kr-84")
                acc_after = srv.vault.get_account("acc_84")
                self.assertEqual(acc_after["status"], "sold")
                self.assertEqual(acc_after.get("offer_id", ""), "")
            finally:
                srv.stop()

    def test_max_games_below_target_never_marks_done_or_auto_publishes(self) -> None:
        from types import SimpleNamespace
        import app as app_mod
        from autopilot import AutopilotState, AutopilotWorker
        from config import AppConfig

        cfg = AppConfig(autopilot_time_control="3", autopilot_target_elo=2300, autopilot_max_games=1)
        st = AutopilotState(
            profile_id="acc_10",
            username="BraveKnight828",
            running=True,
            phase="pause",
            time_control="3",
            category="blitz",
            target_elo=2300,
            max_games=1,
            games_played=1,
            current_rating=2197,
        )
        worker = AutopilotWorker.__new__(AutopilotWorker)
        worker.cfg = cfg
        worker.state = st
        worker.stop_after_game_event = SimpleNamespace(is_set=lambda: False)
        worker._calibration_stage = ""
        worker._calibration_checked = False
        worker._calibration_queue = []
        worker._primary_tc = "3"
        worker._primary_category = "blitz"
        worker._primary_target_elo = 2300
        worker._primary_completed_rating = None
        worker._stage_ratings = {}
        worker._stint_games_played = 1
        worker.can_rotate_in_pool = None
        worker._log = lambda *_a, **_kw: None
        verify_calls = []
        worker._verify_profile_ratings_before_done = lambda: verify_calls.append(1)

        act = AutopilotWorker._advance_after_goal_or_stage_end(worker, 2197, allow_max_games_stop=True)
        self.assertEqual(act, "stop_after_game")
        self.assertEqual(worker.state.phase, "max_games")
        self.assertIn("non atteint", worker.state.status)
        self.assertEqual(verify_calls, [])

        pub_calls = []
        launched_slots = []
        fake_win = SimpleNamespace(
            cfg=AppConfig(
                autopilot_queue_enabled=True,
                autopilot_max_concurrent=1,
                autopilot_auto_publish_on_goal=True,
                active_browser_profile="acc_10",
                autopilot_profile_id="acc_10",
                browser_profiles=[
                    {"id": "acc_10", "label": "C10", "username": "BraveKnight828", "dir": "browser_profiles/acc_10"},
                    {"id": "acc_11", "label": "C11", "username": "NextAcc", "dir": "browser_profiles/acc_11"},
                ],
            ),
            _ap_states={},
            _last_ap_sig={},
            _last_ap_emit_ts={},
            _last_pool_sig_by_pid={},
            _pending_queue_launches=set(),
            _queue_advanced_for=set(),
            _autopilot_workers={},
            _pool_stopping=False,
            _pool_lock=threading.Lock(),
            _auto_publish_timers={},
            _update_profile_rating_from_autopilot_state=lambda *_a, **_kw: None,
            _sync_profile_badge_from_autopilot_state=lambda *_a, **_kw: None,
            _sync_reserve_progress_from_state=lambda *_a, **_kw: None,
            _update_live_account_badge=lambda *_a, **_kw: None,
            _any_autopilot_running=lambda: False,
            _emit_js=lambda *_a, **_kw: None,
            _emit_autopilot_state=lambda *_a, **_kw: None,
            _emit_pool_state=lambda: None,
            _emit_browser_profiles=lambda: None,
            _clear_pool_assigned_target=lambda *_a, **_kw: None,
            _get_profile_entry=lambda pid: {"id": pid, "label": pid, "username": "NextAcc", "dir": f"browser_profiles/{pid}"},
            _pick_next_autopilot_profile=lambda exclude_pid="": "acc_11",
            _launch_queued_profile_slot=lambda pid: (fake_win._pending_queue_launches.discard(pid), launched_slots.append(pid)),
            _fill_pool_slots_if_active=lambda: 0,
            _schedule_auto_publish_after_goal=lambda pid, **_kw: pub_calls.append(pid),
        )
        with patch.object(app_mod, "_persist_win_config"), patch.object(
            app_mod.QTimer, "singleShot", side_effect=lambda _ms, fn: fn()
        ):
            app_mod.ChessAssistantWindow._on_autopilot_state(
                fake_win,
                "acc_10",
                {
                    "profile_id": "acc_10",
                    "running": False,
                    "phase": "max_games",
                    "target_elo": 2300,
                    "current_rating": 2197,
                    "games_played": 1,
                    "max_games": 1,
                    "manual_stopped": False,
                },
            )
            # Even if phase='done' arrives with sub-target blitz rating outside calibration, never auto-publish
            app_mod.ChessAssistantWindow._on_autopilot_state(
                fake_win,
                "acc_10",
                {
                    "profile_id": "acc_10",
                    "running": False,
                    "phase": "done",
                    "target_elo": 2300,
                    "current_rating": 2197,
                    "calibration_stage": "",
                    "manual_stopped": False,
                },
            )
        self.assertEqual(pub_calls, [])
        self.assertEqual(launched_slots, ["acc_11"])

    def test_smart_quota_prioritizes_core_tiers_and_near_threshold_over_empty_high_tiers(self) -> None:
        from types import SimpleNamespace
        import app as app_mod
        from config import AppConfig
        from eldorado_api import compute_market_quotas_snapshot, pick_smart_quota_target_elo

        vault_accs = {
            f"p20_{i}": {"username": f"U20_{i}", "status": "listed"} for i in range(5)
        }
        vault_accs.update({f"p21_{i}": {"username": f"U21_{i}", "status": "listed"} for i in range(6)})
        vault_accs.update({f"p22_{i}": {"username": f"U22_{i}", "status": "listed"} for i in range(5)})
        vault_accs["acc_2197"] = {"username": "Brave2197", "status": "ready", "chess_email": "b@o.com", "chess_password": "pw"}
        badges = {f"u20_{i}": {"modes": [{"code": "B", "label": "Blitz", "rating": 2030}]} for i in range(5)}
        badges.update({f"u21_{i}": {"modes": [{"code": "B", "label": "Blitz", "rating": 2130}]} for i in range(6)})
        badges.update({f"u22_{i}": {"modes": [{"code": "B", "label": "Blitz", "rating": 2230}]} for i in range(5)})
        badges["brave2197"] = {"modes": [{"code": "B", "label": "Blitz", "rating": 2197}], "ratings": {"blitz": 2197}}

        quotas = {"2000": 10, "2100": 10, "2200": 10, "2300": 10, "2400": 10}
        snap = compute_market_quotas_snapshot(vault_accs, badges, custom_quotas=quotas)

        # Even though 2300/2400 are 0/10 (ratio 1.0), 1500 accounts must fill core 2000-2200 tiers first
        tgt_1500, bk_1500 = pick_smart_quota_target_elo(1500, snap)
        self.assertLessEqual(tgt_1500, 2200)
        self.assertIn(bk_1500, ("2000", "2100", "2200"))

        # Account at 2197 must finish 2200 even if 5 speculative 1500 accounts are already penciled to 2200
        win = SimpleNamespace(
            cfg=AppConfig(autopilot_target_elo=2000, autopilot_smart_quota_allocation=True, browser_profiles=[]),
            _sale_server=SimpleNamespace(vault=SimpleNamespace(snapshot=lambda: {"accounts": vault_accs, "eldorado": {"market_quotas": quotas}})),
            _build_market_quotas_snapshot=lambda: snap,
            _get_badges_snapshot=lambda: badges,
            _autopilot_workers={},
            _pool_assigned_targets={f"q_{i}": 2200 for i in range(5)},
        )
        tgt_near, bk_near = app_mod.ChessAssistantWindow._assign_smart_target_for_profile(win, "acc_2197", "Brave2197")
        self.assertEqual((tgt_near, bk_near), (2200, "2200"))

    def test_first_game_loss_caps_goal_to_2000_and_quota_ceiling_blocks_2300_2400(self) -> None:
        from types import SimpleNamespace
        import chess
        import app as app_mod
        from autopilot import AutopilotWorker
        from config import AppConfig
        from eldorado_api import compute_market_quotas_snapshot, pick_smart_quota_target_elo

        with tempfile.TemporaryDirectory() as tmpdir:
            base = Path(tmpdir)
            cfg = AppConfig(
                autopilot_time_control="3",
                autopilot_target_elo=2200,
                autopilot_target_winrate=100,
                autopilot_smart_quota_max_elo=2200,
            )
            with patch("autopilot.ChessComReader"), patch("autopilot.UnifiedEngineService"):
                worker = AutopilotWorker(
                    base,
                    cfg,
                    {"id": "acc_fresh", "label": "#1", "dir": "p1", "username": "FreshBot"},
                    on_state=lambda _s: None,
                    on_log=lambda *_a: None,
                )
            # Simulate Game #1 loss on a fresh 0-prior-games account -> stops & sells immediately at current ELO ($1.28)
            worker._initial_category_games = 0
            worker.tracker = SimpleNamespace(
                my_moves_played=12,
                last_game_url="",
                session_games=[],
                _extract_gid=lambda _u: "",
                _load_persistent_history=lambda: [],
                set_game_result=lambda *_a, **_kw: None,
                archive_current_game=lambda: False,
            )
            worker.state.current_rating = 1338
            snap_loss = SimpleNamespace(game_result="1-0", my_rating=1338)
            wdl = worker._record_game_outcome(snap_loss, "Les Blancs gagnent", chess.BLACK)
            self.assertEqual(wdl, "Défaite")
            self.assertEqual(worker.state.losses, 1)
            self.assertEqual(worker._primary_target_elo, 1338)
            self.assertEqual(worker.state.target_elo, 1338)
            self.assertTrue(worker._opening_loss_immediate_sell)
            self.assertTrue(worker.state.opening_loss_immediate_sell)
            with patch.object(worker, "_verify_profile_ratings_before_done", return_value={"blitz": 1338}):
                self.assertEqual(worker._advance_after_goal_or_stage_end(1338), "done")
            self.assertEqual(worker.state.phase, "done")

            # An account that already lost before session (0V/1D at 1338) also triggers immediate $1.28 sell
            with patch("autopilot.ChessComReader"), patch("autopilot.UnifiedEngineService"):
                worker_re = AutopilotWorker(
                    base,
                    AppConfig(autopilot_time_control="3", autopilot_target_elo=2200),
                    {"id": "acc_re", "label": "#2", "dir": "p2", "username": "LostOpening"},
                    on_state=lambda _s: None,
                    on_log=lambda *_a: None,
                )
            self.assertTrue(worker_re._maybe_cap_target_on_opening_loss(1338, initial_category_games=1))
            self.assertEqual(worker_re._primary_target_elo, 1338)
            self.assertTrue(worker_re._opening_loss_immediate_sell)

            # An account that already had prior wins (e.g. 6 games at 2120) must NOT drop on a mid-climb loss
            with patch("autopilot.ChessComReader"), patch("autopilot.UnifiedEngineService"):
                worker_mid = AutopilotWorker(
                    base,
                    AppConfig(autopilot_time_control="3", autopilot_target_elo=2200),
                    {"id": "acc_mid", "label": "#3", "dir": "p3", "username": "MidBot"},
                    on_state=lambda _s: None,
                    on_log=lambda *_a: None,
                )
            worker_mid._initial_category_games = 6
            worker_mid.tracker = SimpleNamespace(
                my_moves_played=15,
                last_game_url="",
                session_games=[],
                _extract_gid=lambda _u: "",
                _load_persistent_history=lambda: [],
                set_game_result=lambda *_a, **_kw: None,
                archive_current_game=lambda: False,
            )
            worker_mid.state.current_rating = 2120
            worker_mid._record_game_outcome(SimpleNamespace(game_result="1-0", my_rating=2120), "1-0", chess.BLACK)
            self.assertEqual(worker_mid._primary_target_elo, 2200)

        # Smart quota ceiling = 2200 must NEVER pick 2300/2400 even when 2000..2200 are 100% full
        vault_full_low = {}
        badges = {
            "lostopening": {"modes": [{"code": "B", "label": "Blitz", "rating": 1338}], "ratings": {"blitz": 1338}},
            "done2210": {"modes": [{"code": "B", "label": "Blitz", "rating": 2210}], "ratings": {"blitz": 2210}},
        }
        for b_elo in (2000, 2100, 2200):
            for i in range(10):
                uid = f"f{b_elo}_{i}"
                vault_full_low[uid] = {"username": uid, "status": "listed"}
                badges[uid] = {"modes": [{"code": "B", "label": "Blitz", "rating": b_elo + 20}]}
        quotas = {"2000": 10, "2100": 10, "2200": 10, "2300": 10, "2400": 10}
        snap_full = compute_market_quotas_snapshot(vault_full_low, badges, custom_quotas=quotas)

        tgt_cap, _ = pick_smart_quota_target_elo(1500, snap_full, max_target_elo=2200)
        self.assertLessEqual(tgt_cap, 2200)

        win = SimpleNamespace(
            cfg=AppConfig(
                autopilot_target_elo=2000,
                autopilot_smart_quota_allocation=True,
                autopilot_smart_quota_max_elo=2200,
                browser_profiles=[],
            ),
            _sale_server=SimpleNamespace(vault=SimpleNamespace(snapshot=lambda: {"accounts": vault_full_low, "eldorado": {"market_quotas": quotas}})),
            _build_market_quotas_snapshot=lambda: snap_full,
            _get_badges_snapshot=lambda: badges,
            _autopilot_workers={},
            _pool_assigned_targets={},
        )
        self.assertEqual(app_mod.ChessAssistantWindow._effective_pool_target_for_elo(win, 2210, snap_full), 2200)
        self.assertEqual(app_mod.ChessAssistantWindow._assign_smart_target_for_profile(win, "acc_1338", "LostOpening"), (2000, "2000"))
        tgt_pool, _ = app_mod.ChessAssistantWindow._assign_smart_target_for_profile(win, "acc_new", "Fresh1500")
        self.assertLessEqual(tgt_pool, 2200)

    def test_mid_session_adaptive_near_bracket_upgrade_respects_threshold_quota_and_cap(self) -> None:
        from types import SimpleNamespace
        from collections import deque
        import app as app_mod
        from autopilot import AutopilotWorker
        from config import AppConfig
        from eldorado_api import compute_market_quotas_snapshot

        quotas = {"2000": 10, "2100": 10, "2200": 10, "2300": 10, "2400": 10}
        snap_open = compute_market_quotas_snapshot({}, {}, custom_quotas=quotas)

        with tempfile.TemporaryDirectory() as tmpdir:
            base = Path(tmpdir)
            cfg = AppConfig(
                autopilot_time_control="3",
                autopilot_target_elo=2000,
                autopilot_target_winrate=100,
                autopilot_smart_quota_allocation=True,
                autopilot_smart_quota_max_elo=2200,
                autopilot_calibrate_bullet_rapid=False,
            )
            win = SimpleNamespace(
                cfg=cfg,
                _pool_lock=threading.Lock(),
                _build_market_quotas_snapshot=lambda: snap_open,
                _pool_assigned_targets={"acc_jump": 2000},
            )
            with patch("autopilot.ChessComReader"), patch("autopilot.UnifiedEngineService"):
                worker = AutopilotWorker(
                    base,
                    cfg,
                    {"id": "acc_jump", "label": "#1", "dir": "p1", "username": "JumpUser"},
                    on_state=lambda _s: None,
                    on_log=lambda *_a: None,
                    next_tier_resolver=lambda cur_r, cur_t: app_mod.ChessAssistantWindow._resolve_near_next_bracket_upgrade(
                        win, "acc_jump", cur_r, cur_t
                    ),
                )
            worker.state.games_played = 5
            worker.state.max_games = 30
            worker._verify_profile_ratings_before_done = lambda: {}

            # 1) Jump from ~1990 to 2075 -> within <= 50 of 2100 -> upgrades live to 2100 & continues
            act_up = worker._advance_after_goal_or_stage_end(2075)
            self.assertEqual(act_up, "continue")
            self.assertEqual(worker._primary_target_elo, 2100)
            self.assertEqual(worker.state.target_elo, 2100)
            self.assertEqual(win._pool_assigned_targets["acc_jump"], 2100)

            # 2) Respects opening-loss 2000 cap (never upgrades back up after first-game loss)
            worker.set_primary_target_elo(2000)
            worker._opening_loss_capped = True
            act_capped = worker._advance_after_goal_or_stage_end(2075)
            self.assertEqual(act_capped, "done")
            self.assertEqual(worker._primary_target_elo, 2000)

            # 3) Far from next bracket (2045 -> 55 away) does NOT upgrade
            worker._opening_loss_capped = False
            worker.state.phase = "playing"
            worker.set_primary_target_elo(2000)
            act_far = worker._advance_after_goal_or_stage_end(2045)
            self.assertEqual(act_far, "done")

            # 4) Respects max_cap (2280 -> 2300 is blocked when smart_quota_max_elo == 2200)
            worker.state.phase = "playing"
            worker.set_primary_target_elo(2200)
            act_max = worker._advance_after_goal_or_stage_end(2280)
            self.assertEqual(act_max, "done")
            self.assertEqual(worker._primary_target_elo, 2200)

    def test_pool_maintains_four_concurrent_slots_across_verif_idle_and_failed_launches(self):
        import app as app_mod
        from config import AppConfig

        profiles = [{"id": f"p{i}", "label": f"C{i}", "username": f"User{i}", "dir": f"browser_profiles/p{i}"} for i in range(1, 9)]
        cfg = AppConfig(
            autopilot_queue_enabled=True,
            autopilot_max_concurrent=4,
            autopilot_smart_quota_allocation=False,
            autopilot_auto_publish_on_goal=False,
            autopilot_profile_id="p1",
            active_browser_profile="p1",
            browser_profiles=profiles,
        )
        workers = {f"p{i}": SimpleNamespace(state=SimpleNamespace(running=True, phase="playing")) for i in range(1, 5)}

        fake_win = SimpleNamespace(
            cfg=cfg,
            _autopilot_workers=workers,
            _ap_states={pid: {"profile_id": pid, "running": True, "phase": "playing", "username": f"User{pid[1:]}"} for pid in workers},
            _last_ap_sig={},
            _last_ap_emit_ts={},
            _last_pool_sig_by_pid={},
            _pending_queue_launches=set(),
            _queue_advanced_for=set(),
            _pool_manual_stopped=set(),
            _pool_error_blocked=set(),
            _pool_cooldown_until={},
            _pool_assigned_targets={},
            _pool_stopping=False,
            _pool_active=True,
            _pool_lock=threading.Lock(),
            _last_captcha_pid="",
            _build_sale_statuses=lambda: {},
            _get_badges_snapshot=lambda: {},
            _build_market_quotas_snapshot=lambda: {},
            _update_live_account_badge=lambda *_a, **_kw: None,
            _sync_reserve_progress_from_state=lambda *_a, **_kw: None,
            _sync_keep_awake_state=lambda *_a, **_kw: None,
            _emit_js=lambda *_a, **_kw: None,
            _emit_pool_state=lambda: None,
            _emit_browser_profiles=lambda: None,
            _get_profile_entry=lambda pid: next((p for p in profiles if p["id"] == pid), {"id": pid, "label": pid}),
            _any_autopilot_running=lambda: any(w.state.running for w in fake_win._autopilot_workers.values()),
        )

        # Fail once when launching p7 to prove failed slot falls through to p8 cleanly
        fail_pids = {"p7"}

        def _fake_start(pid: str) -> bool:
            if pid in fail_pids:
                return False
            fake_win._autopilot_workers[pid] = SimpleNamespace(state=SimpleNamespace(running=True, phase="playing"))
            fake_win._ap_states[pid] = {"profile_id": pid, "running": True, "phase": "playing", "username": f"User{pid[1:]}"}
            return True

        fake_win._start_autopilot_worker_locked = _fake_start
        fake_win._get_eligible_queue_pids = lambda exclude_pids=None: app_mod.ChessAssistantWindow._get_eligible_queue_pids(
            fake_win, exclude_pids=exclude_pids
        )
        fake_win._pick_next_autopilot_profile = lambda exclude_pid="": app_mod.ChessAssistantWindow._pick_next_autopilot_profile(
            fake_win, exclude_pid=exclude_pid
        )
        fake_win._fill_pool_slots_if_active = lambda: app_mod.ChessAssistantWindow._fill_pool_slots_if_active(fake_win)
        fake_win._launch_queued_profile_slot = lambda pid: app_mod.ChessAssistantWindow._launch_queued_profile_slot(fake_win, pid)

        with patch.object(app_mod, "_persist_win_config"), patch.object(app_mod, "normalize_browser_profiles"), patch.object(
            app_mod.QTimer, "singleShot", side_effect=lambda _ms, fn: fn()
        ):
            # 1) p1 hits manual verification / captcha -> held aside in _pool_error_blocked and p5 fills slot (still 4 active)
            workers["p1"].state.running = False
            workers["p1"].state.phase = "error"
            app_mod.ChessAssistantWindow._on_autopilot_state(
                fake_win,
                "p1",
                {"profile_id": "p1", "running": False, "phase": "error", "status": "Captcha / vérification manuelle requise", "username": "User1"},
            )
            self.assertIn("p1", fake_win._pool_error_blocked)
            active = sorted(k for k, w in workers.items() if w.state.running)
            self.assertEqual(active, ["p2", "p3", "p4", "p5"])

            # 2) p2 stops via plain phase="idle" (e.g. external ban/abort) with manual_stopped=False -> p6 takes slot (still 4 active)
            workers["p2"].state.running = False
            workers["p2"].state.phase = "idle"
            app_mod.ChessAssistantWindow._on_autopilot_state(
                fake_win,
                "p2",
                {"profile_id": "p2", "running": False, "phase": "idle", "manual_stopped": False, "username": "User2"},
            )
            active = sorted(k for k, w in workers.items() if w.state.running)
            self.assertEqual(active, ["p3", "p4", "p5", "p6"])

            # 3) p3 finishes and queued launch of p7 fails -> falls through immediately to p8 (still 4 active, p1 never re-picked!)
            workers["p3"].state.running = False
            workers["p3"].state.phase = "done"
            app_mod.ChessAssistantWindow._on_autopilot_state(
                fake_win,
                "p3",
                {"profile_id": "p3", "running": False, "phase": "done", "username": "User3"},
            )
            active = sorted(k for k, w in workers.items() if w.state.running)
            self.assertEqual(active, ["p4", "p5", "p6", "p8"])
            self.assertNotIn("p1", active)

            # 4) Periodic _check_pool_cooldowns with empty _pool_cooldown_until tops up any dropped slot (3 -> 4)
            fail_pids.clear()
            fake_win._pool_cooldown_until.clear()
            workers["p4"].state.running = False
            fake_win._ap_states["p4"]["running"] = False
            app_mod.ChessAssistantWindow._check_pool_cooldowns(fake_win)
            active = sorted(k for k, w in workers.items() if w.state.running)
            self.assertEqual(active, ["p2", "p5", "p6", "p8"])
            self.assertEqual(len(active), 4)
            self.assertNotIn("p1", active)

    def test_refund_reserve_strict_checkbox_smart_fill_routing_and_delivery(self):
        import app as app_mod
        from config import AppConfig
        from eldorado_api import SellerVault, compute_market_quotas_snapshot
        from email_reserve import EmailReserveStore, STATUS_REFUND_DELIVERED, STATUS_REFUND_RESERVE

        with tempfile.TemporaryDirectory() as tmp:
            tmp_dir = Path(tmp)
            vault = SellerVault(tmp_dir / "vault.json")
            vault.update_eldorado({"market_quotas": {"2000": 1, "2100": 1, "2200": 1, "2300": 0, "2400": 0}})
            reserve = EmailReserveStore(tmp_dir / "reserve.db")
            reserve.add_emails([
                {"email": f"r{i}@firstmail.ltd", "email_password": f"Mp{i}", "mail_provider": "firstmail"}
                for i in range(1, 5)
            ])
            e1 = reserve.reserve_next("acc_rr2000")
            reserve.mark_created(e1["id"], "UserRR2000", "PassChess1!", profile_id="acc_rr2000")
            e2 = reserve.reserve_next("acc_q2000")
            reserve.mark_created(e2["id"], "UserQ2000", "PassChess2!", profile_id="acc_q2000")
            e3 = reserve.reserve_next("acc_new2000")
            reserve.mark_created(e3["id"], "UserNew2000", "PassChess3!", profile_id="acc_new2000")
            e4 = reserve.reserve_next("acc_pool2100")
            reserve.mark_created(e4["id"], "UserPool2100", "PassChess4!", profile_id="acc_pool2100")

            # Seed 2000 normal quota FULL (1/1) and 2000 refund_reserve partial (1/2)
            vault.save_account("acc_q2000", {"username": "UserQ2000", "status": "listed", "blitz_elo": 2030, "offer_id": "of_1"})
            vault.save_account("acc_rr2000", {
                "username": "UserRR2000",
                "status": STATUS_REFUND_RESERVE,
                "elo_tier": "2000",
                "blitz_elo": 2040,
                "chess_email": "r1@firstmail.ltd",
                "chess_password": "PassChess1!",
                "mail_password": "Mp1",
            })
            reserve.mark_refund_reserve(e1["id"], profile_id="acc_rr2000", chess_username="UserRR2000", elo_tier="2000", current_elo=2040)

            # Locked refund_reserve account MUST NEVER appear in standard Eldorado exports
            self.assertNotIn("UserRR2000", reserve.export_eldorado_ready("text"))

            cfg = AppConfig(
                autopilot_queue_enabled=True,
                autopilot_max_concurrent=4,
                autopilot_smart_quota_allocation=True,
                autopilot_smart_quota_max_elo=2200,
                auto_fill_refund_reserve=False,
                refund_reserve_per_tier=2,
                browser_profiles=[
                    {"id": "acc_rr2000", "label": "RR2000", "username": "UserRR2000", "dir": "p1"},
                    {"id": "acc_q2000", "label": "Q2000", "username": "UserQ2000", "dir": "p2"},
                    {"id": "acc_new2000", "label": "New2000", "username": "UserNew2000", "dir": "p3"},
                    {"id": "acc_pool2100", "label": "Pool2100", "username": "UserPool2100", "dir": "p4"},
                ],
            )
            fake_sale = SimpleNamespace(vault=vault, reserve=reserve, api=SimpleNamespace(token_status=lambda: {"has_credentials": False}))
            toasts = []
            launched = []
            fake_win = SimpleNamespace(
                cfg=cfg,
                _sale_server=fake_sale,
                _autopilot_workers={},
                _ap_states={},
                _account_badges={},
                _badges_lock=threading.Lock(),
                _pool_lock=threading.Lock(),
                _pool_assigned_targets={},
                _pool_refund_targets={},
                _pending_queue_launches=set(),
                _pool_manual_stopped=set(),
                _pool_error_blocked=set(),
                _pool_cooldown_until={},
                _pool_stopping=False,
                _pool_active=False,
                _get_badges_snapshot=lambda: {},
                _build_sale_statuses=lambda: app_mod.ChessAssistantWindow._build_sale_statuses(fake_win),
                _get_profile_entry=lambda pid: next((p for p in cfg.browser_profiles if p["id"] == pid), {"id": pid, "label": pid}),
                _on_autopilot_log=lambda *_a: None,
                _emit_js=lambda msg: toasts.append(msg),
                _emit_pool_state=lambda: None,
                _schedule_save_config=lambda: None,
                _build_market_quotas_snapshot=lambda: app_mod.ChessAssistantWindow._build_market_quotas_snapshot(fake_win),
                _get_eligible_queue_pids=lambda exclude_pids=None: app_mod.ChessAssistantWindow._get_eligible_queue_pids(fake_win, exclude_pids=exclude_pids),
                _start_autopilot_worker_locked=lambda pid, target_elo_override=None: (
                    launched.append((pid, target_elo_override)),
                    fake_win._autopilot_workers.__setitem__(pid, SimpleNamespace(state=SimpleNamespace(running=True, phase="playing"))),
                    True,
                )[-1],
            )

            # 1) Unchecked auto_fill_refund_reserve -> strict refusal on manual button & routing
            res_disabled = app_mod.ChessAssistantWindow.fill_refund_reserve_pool(fake_win)
            self.assertFalse(res_disabled.get("ok"))
            self.assertEqual(res_disabled.get("reason"), "disabled")
            self.assertEqual(launched, [])
            self.assertEqual(app_mod.ChessAssistantWindow._should_route_to_refund_reserve(fake_win, "acc_new2000", 2045), (False, ""))

            # 2) Checked auto_fill_refund_reserve -> finished 2000 account locks into refund_reserve when 2000 quota (1/1) is full
            cfg.auto_fill_refund_reserve = True
            self.assertEqual(app_mod.ChessAssistantWindow._should_route_to_refund_reserve(fake_win, "acc_new2000", 2045), (True, "2000"))
            # 2100 normal quota is NOT full (0/1) -> does NOT hijack 2100 to refund_reserve prematurely
            self.assertEqual(app_mod.ChessAssistantWindow._should_route_to_refund_reserve(fake_win, "acc_pool2100", 2120), (False, ""))

            lock_res = app_mod.ChessAssistantWindow._lock_account_in_refund_reserve(
                fake_win, "acc_new2000", canon_elo=2045, tier_key="2000", rank_res={"blitz": 2045, "bullet": 2010, "rapid": 2005}
            )
            self.assertTrue(lock_res.get("refund_reserved"))
            self.assertEqual(vault.get_account("acc_new2000").get("status"), STATUS_REFUND_RESERVE)
            # Excluded from Autopilot queue eligibility once in refund_reserve
            eligible = fake_win._get_eligible_queue_pids()
            self.assertNotIn("acc_rr2000", eligible)
            self.assertNotIn("acc_new2000", eligible)

            # 3) Smart fill ignores FULL 2000 tier (2/2) and targets missing tier (2100 or 2200)
            fill_res = app_mod.ChessAssistantWindow.fill_refund_reserve_pool(fake_win)
            self.assertTrue(fill_res.get("ok"))
            self.assertEqual(len(launched), 1)
            self.assertIn(launched[0][1], (2100, 2200))

            # 4) Quota snapshot shows 2000 refund_count == 2/2 and refund_reserve_accounts excludes delivered
            snap = fake_win._build_market_quotas_snapshot()
            b2000 = next(b for b in snap["brackets"] if b["key"] == "2000")
            self.assertEqual(b2000["refund_count"], 2)
            self.assertEqual(b2000["refund_target"], 2)
            self.assertEqual(b2000["refund_deficit"], 0)

            # 5) Use account for refund -> copies complete delivery block & marks refund_delivered cleanly
            dlv_res = app_mod.ChessAssistantWindow.use_account_for_refund(fake_win, "acc_rr2000", "Order #ELD-9988")
            self.assertTrue(dlv_res.get("ok"))
            self.assertEqual(dlv_res.get("status"), STATUS_REFUND_DELIVERED)
            self.assertIn("UserRR2000", dlv_res["delivery_block"])
            self.assertIn("r1@firstmail.ltd", dlv_res["delivery_block"])
            self.assertIn("PassChess1!", dlv_res["delivery_block"])
            self.assertIn("Mp1", dlv_res["delivery_block"])
            self.assertIn("Order #ELD-9988", dlv_res["delivery_block"])
            self.assertEqual(vault.get_account("acc_rr2000").get("status"), STATUS_REFUND_DELIVERED)
            db_row = reserve.get_entry(e1["id"])
            self.assertEqual(db_row["status"], STATUS_REFUND_DELIVERED)
            self.assertEqual(db_row["refund_note"], "Order #ELD-9988")
            self.assertTrue(bool(db_row["refund_delivered_at"]))
            # Double delivery protection
            dlv_again = app_mod.ChessAssistantWindow.use_account_for_refund(fake_win, "acc_rr2000", "dup")
            self.assertFalse(dlv_again.get("ok"))
            self.assertTrue(dlv_again.get("already_used"))

    def test_live_gaming_mode_slow_rotation_and_optional_proxy(self) -> None:
        from unittest.mock import MagicMock, patch
        import app as app_mod
        from autopilot import (
            AutopilotWorker,
            high_elo_rotation_cooldown_sec,
            high_elo_stint_game_limit,
        )
        from config import AppConfig
        from engines import StockfishManager, compute_gaming_cpu_mask

        # 1. Slow Pool rotation only when >= 8 backups are waiting; 4-for-4 chains without slowdown
        self.assertEqual(high_elo_stint_game_limit(2200, 1850, pool_backup_count=0), 3)
        self.assertEqual(high_elo_stint_game_limit(2200, 1900, pool_backup_count=10), 1)
        self.assertEqual(high_elo_stint_game_limit(2200, 1700, pool_backup_count=10), 2)
        cd_large = high_elo_rotation_cooldown_sec(1850, target_elo=2200, pool_backup_count=10)
        self.assertGreaterEqual(cd_large, 600)
        self.assertLessEqual(cd_large, 900)

        with tempfile.TemporaryDirectory() as tmpdir:
            base = Path(tmpdir)
            # With 4 accounts on 4 slots -> can_rotate_in_pool False -> never rotates into sleep
            cfg4 = AppConfig(autopilot_time_control="3", autopilot_target_elo=2200, autopilot_queue_enabled=True, autopilot_max_concurrent=4)
            with patch("autopilot.ChessComReader"), patch("autopilot.UnifiedEngineService"):
                w4 = AutopilotWorker(
                    base, cfg4, {"id": "a1", "label": "a1", "dir": "p1"},
                    on_state=lambda _s: None, on_log=lambda *_a: None,
                    can_rotate_in_pool=lambda: False,
                )
            w4._stint_games_played = 3
            self.assertEqual(w4._advance_after_goal_or_stage_end(1800), "continue")

            # 2. Gaming Mode CPU mask + Stockfish limit ceiling & fast response
            mask_8c = compute_gaming_cpu_mask(16)
            self.assertEqual(bin(mask_8c).count("1"), 6)
            self.assertEqual(mask_8c & 0x0FF, 0)  # First cores stay completely free for Valorant/OS
            mgr = StockfishManager()
            lim_gaming, lim_mpv = mgr._build_limit(
                AppConfig(stockfish_depth=16, gaming_mode_enabled=True),
                target_elo=2200,
                legal_count=20,
                clock_sec=90.0,
            )
            self.assertLessEqual(lim_gaming.depth, 11)
            self.assertLessEqual(lim_gaming.time, 0.25)
            self.assertLessEqual(lim_mpv, 3)

            # 3. Live Gaming Mode toggles 4 -> <= 2 via graceful yield of first 2 finishing workers, then back to 4
            cfg_live = AppConfig(autopilot_max_concurrent=4, autopilot_queue_enabled=True, gaming_mode_enabled=False)
            workers = {}
            for i in range(1, 5):
                pid = f"acc_{i}"
                workers[pid] = SimpleNamespace(
                    state=SimpleNamespace(running=True),
                    cfg=SimpleNamespace(threads=2),
                    engines=MagicMock(),
                    reader=SimpleNamespace(_browser_pid=0),
                )
            filled_calls = []
            fake_win = SimpleNamespace(
                cfg=cfg_live,
                _pool_lock=threading.Lock(),
                _autopilot_workers=workers,
                _pending_queue_launches=set(),
                _gaming_yielded_pids=set(),
                _queue_advanced_for={"acc_1", "acc_2"},
                _pool_cooldown_until={"acc_1": 99999999.0},
                _fill_pool_slots_if_active=lambda: filled_calls.append(cfg_live.gaming_mode_enabled) or 2,
                _emit_js=lambda _p: None,
                _emit_pool_state=lambda: None,
                _schedule_save_config=lambda: None,
            )
            app_mod.ChessAssistantWindow.toggle_gaming_mode(fake_win, True)
            self.assertEqual(app_mod.ChessAssistantWindow._effective_max_concurrent(fake_win), 2)
            # First two workers finish their game -> yield True
            self.assertTrue(app_mod.ChessAssistantWindow._claim_gaming_yield_slot(fake_win, "acc_1"))
            self.assertTrue(app_mod.ChessAssistantWindow._claim_gaming_yield_slot(fake_win, "acc_2"))
            # Remaining 2 keep playing -> False
            self.assertFalse(app_mod.ChessAssistantWindow._claim_gaming_yield_slot(fake_win, "acc_3"))
            self.assertFalse(app_mod.ChessAssistantWindow._claim_gaming_yield_slot(fake_win, "acc_4"))
            # Toggle OFF -> restores max_conc=4, clears yielded cooldowns, and refills immediately
            app_mod.ChessAssistantWindow.toggle_gaming_mode(fake_win, False)
            self.assertEqual(app_mod.ChessAssistantWindow._effective_max_concurrent(fake_win), 4)
            self.assertEqual(filled_calls, [False])
            self.assertNotIn("acc_1", fake_win._pool_cooldown_until)

            # 4. Optional proxy resolution stays available for account creation
            cfg_proxy = AppConfig(autopilot_proxy_pool=["http://u:p@1.2.3.4:8080"], browser_profiles=[{"id": "acc_1", "proxy": ""}])
            fake_p = SimpleNamespace(cfg=cfg_proxy, _get_profile_entry=lambda pid: {"id": pid, "proxy": ""})
            self.assertEqual(app_mod.ChessAssistantWindow._resolve_proxy_for_profile(fake_p, "acc_1"), "http://1.2.3.4:8080")
            cfg_proxy.autopilot_proxies_enabled = False
            self.assertEqual(app_mod.ChessAssistantWindow._resolve_proxy_for_profile(fake_p, "acc_1"), "")
            self.assertEqual(list(cfg_proxy.autopilot_proxy_pool), ["http://u:p@1.2.3.4:8080"])
            cfg_proxy.autopilot_proxies_enabled = True
            cfg_proxy.autopilot_proxy_pool = []
            self.assertEqual(app_mod.ChessAssistantWindow._resolve_proxy_for_profile(fake_p, "acc_1"), "")

            # 5. Autopilot play ignores stored/pool proxies and keeps the local IP
            with tempfile.TemporaryDirectory() as play_tmp:
                with patch("autopilot.ChessComReader"), patch("autopilot.UnifiedEngineService"):
                    play_worker = AutopilotWorker(
                        Path(play_tmp),
                        AppConfig(),
                        {"id": "acc_1", "label": "acc_1", "dir": "p1", "proxy": "http://u:p@1.2.3.4:8080"},
                        on_state=lambda _s: None,
                        on_log=lambda *_a: None,
                        proxy_server="http://u:p@1.2.3.4:8080",
                    )
                self.assertEqual(play_worker.proxy_server, "")

            # 6. Creation tries first proxy, then a second proxy, then the local IP
            self.assertEqual(
                app_mod.ChessAssistantWindow._creation_proxy_attempts(
                    ["http://p1:1", "http://p2:2", "http://p3:3"],
                    "http://p1:1",
                ),
                ["http://p1:1", "http://p2:2", ""],
            )
            self.assertEqual(app_mod.ChessAssistantWindow._creation_proxy_attempts([], ""), [""])

            class _FakeCreator:
                def __init__(self) -> None:
                    self.browser = MagicMock()
                    self.opened: list[str] = []

                    def _open(**kwargs):
                        proxy = str(kwargs.get("proxy_server") or "")
                        self.opened.append(proxy)
                        return {"ok": proxy == ""}

                    self.browser.open_chesscom_for_account.side_effect = _open

                def _log(self, *_a, **_k) -> None:
                    return None

            fake_creator = _FakeCreator()
            fake_win = SimpleNamespace(
                _creator_stop_event=threading.Event(),
                signals=SimpleNamespace(creator_progress=SimpleNamespace()),
                _safe_emit=lambda *_a, **_k: None,
            )
            with patch.object(app_mod.ChessAssistantWindow, "_close_profile_chrome"), patch.object(
                app_mod, "BASE_DIR", Path(tempfile.gettempdir())
            ):
                opened = app_mod.ChessAssistantWindow._open_creation_browser_with_fallback(
                    fake_win,
                    fake_creator,
                    profile_rel_dir="browser_profiles/acc_fake",
                    email="fake@outlook.com",
                    password="Pw1!",
                    username="FakeUser1",
                    skill_level="tournament",
                    attempts=["http://p1:1", "http://p2:2", ""],
                    probe_fn=lambda: True,
                )
            self.assertTrue(opened.get("ok"))
            self.assertEqual(opened.get("proxy"), "")
            self.assertEqual(fake_creator.opened, ["http://p1:1", "http://p2:2", ""])

            self.assertEqual(app_mod.ChessAssistantWindow._classify_register_probe("chrome://newtab/", "Nouvel onglet"), "loading")
            self.assertEqual(app_mod.ChessAssistantWindow._classify_register_probe("about:blank", ""), "loading")
            self.assertEqual(app_mod.ChessAssistantWindow._classify_register_probe("https://www.chess.com/register", ""), "loading")
            self.assertEqual(
                app_mod.ChessAssistantWindow._classify_register_probe("https://www.chess.com/register", "Choose a Username"),
                "ready",
            )
            self.assertEqual(app_mod.ChessAssistantWindow._classify_register_probe("chrome-error://chromewebdata/", "ERR_PROXY_CONNECTION_FAILED"), "failed")
            from board_reader import normalize_chrome_proxy_server
            self.assertEqual(normalize_chrome_proxy_server("http://127.0.0.1:8080/"), "http://127.0.0.1:8080")
            self.assertEqual(normalize_chrome_proxy_server("http://user:pass@127.0.0.1:8080/"), "http://127.0.0.1:8080")
            self.assertEqual(
                app_mod.ChessAssistantWindow._creation_proxy_attempts(
                    ["http://127.0.0.1:8080/", "http://127.0.0.1:8081/"],
                    "http://127.0.0.1:8080/",
                ),
                ["http://127.0.0.1:8080", "http://127.0.0.1:8081", ""],
            )


class TestOneClickSoldDelivery(unittest.TestCase):
    def test_one_click_delivery_preview_and_mark_sold_with_logs(self):
        import tempfile
        from pathlib import Path
        from types import SimpleNamespace
        from unittest.mock import patch

        import app as app_mod
        from config import AppConfig
        from email_reserve import EmailReserveStore
        from sale_server import LocalSaleServer

        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            email = "clientfix99@firstmail.ltd"
            cfg = AppConfig(
                browser_profiles=[
                    {
                        "id": "acc_99",
                        "name": "ClientFixChess",
                        "chess_email": email,
                        "chess_password": "ChessPass!99",
                        "email_password": "MailPass!99",
                    }
                ]
            )
            server = LocalSaleServer(
                lambda: cfg.browser_profiles,
                lambda: {"acc_99": {"blitz": 2055, "bullet": 1500, "rapid": 1500}},
                base_dir=tmp_path,
            )
            reserve = server.reserve
            imp = reserve.import_text(f"{email}:MailPass!99")
            entry_id = int(imp["added_ids"][0])
            reserve.mark_created(entry_id, chess_username="ClientFixChess", chess_password="ChessPass!99", profile_id="acc_99")

            server.vault.save_account(
                "acc_99",
                {
                    "status": "listed",
                    "offer_id": "offer-del-99",
                    "last_listing_url": "https://www.eldorado.gg/users/me/offers/offer-del-99",
                    "username": "ClientFixChess",
                    "chess_login": "ClientFixChess",
                    "chess_email": email,
                    "chess_password": "ChessPass!99",
                    "mail_password": "MailPass!99",
                    "blitz_elo": 2055,
                },
            )

            delete_calls = []
            server.api.token_status = lambda: {"has_credentials": True}
            server.api.call_api = lambda method, path, **kw: (delete_calls.append((method, path)) or {"ok": True})

            stopped_workers = []

            class _DummyWorker:
                state = SimpleNamespace(running=True)

                def stop(self):
                    stopped_workers.append(True)

            emitted = []
            clipboard_holder = {"text": ""}

            class _FakeClipboard:
                def setText(self, val):
                    clipboard_holder["text"] = val

            fake_win = SimpleNamespace(
                cfg=cfg,
                _sale_server=server,
                _get_profile_entry=lambda pid: cfg.browser_profiles[0] if pid == "acc_99" else None,
                _lookup_profile_credentials=lambda pid, uname="": {
                    "chess_username": "ClientFixChess",
                    "chess_login": "ClientFixChess",
                    "chess_email": email,
                    "chess_password": "ChessPass!99",
                    "email_password": "MailPass!99",
                },
                _get_badges_snapshot=lambda: {"acc_99": {"blitz": 2055, "bullet": 1500, "rapid": 1500}},
                _autopilot_workers={"acc_99": _DummyWorker()},
                _emit_js=lambda msg: emitted.append(msg),
                _sync_remove_offer_in_tests=True,
                signals=None,
                _build_sale_statuses=lambda: {},
            )

            preview = app_mod.ChessAssistantWindow.get_account_delivery_preview(fake_win, "acc_99")
            self.assertTrue(preview.get("ok"))
            expected_block = "\n".join([
                "Chess.com Username: ClientFixChess",
                "Chess.com Login: ClientFixChess",
                f"Chess.com Email: {email}",
                "Chess.com Password: ChessPass!99",
                "Email Password: MailPass!99",
                "Email Provider: https://firstmail.ltd/webmail/",
            ])
            self.assertEqual(preview.get("delivery_block"), expected_block)
            self.assertEqual(server.vault.get_account("acc_99").get("status"), "listed")
            self.assertTrue(any(isinstance(m, dict) and m.get("type") == "delivery_preview" for m in emitted))

            with patch.object(app_mod.QApplication, "clipboard", return_value=_FakeClipboard()):
                res = app_mod.ChessAssistantWindow.mark_account_sold_and_copy(fake_win, "acc_99", "Refund client A")

            self.assertTrue(res.get("ok"))
            self.assertEqual(clipboard_holder["text"], expected_block)
            self.assertEqual(stopped_workers, [True])
            self.assertEqual(delete_calls, [("DELETE", "/api/v1/account-management/me/offers/offer-del-99")])

            saved = server.vault.get_account("acc_99")
            self.assertEqual(saved.get("status"), "sold")
            self.assertEqual(saved.get("offer_id"), "")
            self.assertEqual(saved.get("last_listing_url"), "")

            row = reserve.get_entry_by_email(email)
            self.assertIsNotNone(row)
            self.assertEqual(row.get("status"), "delivered_eldorado")

        ui_dir = Path(__file__).resolve().parent / "ui"
        html_text = (ui_dir / "index.html").read_text(encoding="utf-8")
        js_text = (ui_dir / "app.js").read_text(encoding="utf-8")
        for marker in ("deliveryModal", "btnMarkSoldAndCopy", "btnActiveAccLogs"):
            self.assertIn(marker, html_text)
        for marker in ("openDeliveryModalFor", "mark_account_sold_and_copy"):
            self.assertIn(marker, js_text)

    def test_ready_2000_accounts_reunlock_on_smart_2400_and_batch_quota_launch(self) -> None:
        import app as app_mod
        from config import AppConfig
        from eldorado_api import SellerVault

        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            vault = SellerVault(base / "vault.json")
            vault.update_eldorado({"market_quotas": {"2000": 10, "2100": 10, "2200": 10, "2300": 10, "2400": 10}})
            profiles = []
            badges = {}
            ap_states = {}
            for i in range(235, 241):
                pid = f"acc_{i}"
                uname = f"ReadyUser{i}"
                profiles.append({"id": pid, "label": f"Compte #{i}", "username": uname})
                vault.save_account(pid, {"username": uname, "status": "ready", "blitz_elo": 2023})
                badges[uname.lower()] = {"banned": False, "ratings": {"blitz": 2023, "bullet": 2000, "rapid": 2000}}
                ap_states[pid] = {"running": False, "phase": "done", "current_rating": 2023}

            started = []
            cfg = AppConfig(
                autopilot_time_control="3",
                autopilot_target_elo=2000,
                autopilot_smart_quota_allocation=False,
                autopilot_smart_quota_max_elo=2400,
                autopilot_max_concurrent=4,
                browser_profiles=profiles,
            )
            win = SimpleNamespace(
                cfg=cfg,
                _sale_server=SimpleNamespace(vault=vault, reserve=None),
                _autopilot_workers={},
                _ap_states=ap_states,
                _ap_logs={},
                _pool_lock=threading.RLock(),
                _pool_active=False,
                _pool_stopping=False,
                _pool_manual_stopped=set(),
                _pending_queue_launches=set(),
                _queue_advanced_for={f"acc_{i}" for i in range(235, 241)},
                _auto_publish_timers={},
                _auto_publish_inflight=set(),
                _pool_assigned_targets={},
                _get_badges_snapshot=lambda: badges,
                _build_sale_statuses=lambda: {f"acc_{i}": "ready" for i in range(235, 241)},
                _get_profile_entry=lambda pid: next(p for p in profiles if p["id"] == pid),
                _emit_js=lambda msg: None,
                _emit_pool_state=lambda: None,
                _start_autopilot_worker_locked=lambda pid, target_elo_override=None: (
                    started.append((pid, target_elo_override))
                    or win._autopilot_workers.__setitem__(pid, SimpleNamespace(state=SimpleNamespace(running=True)))
                    or True
                ),
            )
            win._build_market_quotas_snapshot = lambda: app_mod.ChessAssistantWindow._build_market_quotas_snapshot(win)

            with patch.object(app_mod, "BASE_DIR", base), patch.object(app_mod, "normalize_browser_profiles"), patch.object(app_mod, "_persist_win_config", lambda w: None):
                # Previously completed at 2000 in manual 2000 mode -> Objectif OK
                self.assertEqual(app_mod.ChessAssistantWindow._get_eligible_queue_pids(win), [])

                # Switching live to Répartition auto <= 2400 unlocks all 2000-ready accounts immediately
                app_mod.ChessAssistantWindow.apply_config_json(win, json.dumps({
                    "autopilot_smart_quota_allocation": True,
                    "autopilot_smart_quota_max_elo": 2400,
                }))
                elig = app_mod.ChessAssistantWindow._get_eligible_queue_pids(win)
                self.assertEqual(len(elig), 6)
                for pid_k in elig:
                    self.assertEqual(ap_states[pid_k]["phase"], "idle")

                # Batch quota launch respects max_concurrent=4 without failing/spamming, and activates queue for remaining 2
                win.cfg.autopilot_smart_quota_allocation = False
                win.cfg.autopilot_pool_excluded = [f"acc_{i}" for i in range(235, 241)]
                launched = app_mod.ChessAssistantWindow.launch_accounts_to_target(
                    win, json.dumps([f"acc_{i}" for i in range(235, 241)]), 0
                )
                self.assertEqual(launched, 4)
                self.assertTrue(win.cfg.autopilot_smart_quota_allocation)
                self.assertTrue(win.cfg.autopilot_queue_enabled)
                self.assertTrue(win._pool_active)
                self.assertEqual(win.cfg.autopilot_pool_excluded, [])

    def test_pool_pauses_accelerate_on_thin_reserve_and_end_immediately_on_open_slot(self) -> None:
        import threading
        import time
        from types import SimpleNamespace
        from unittest.mock import patch
        import app as app_mod
        from autopilot import high_elo_rotation_cooldown_sec
        from config import AppConfig

        # 1. Small/thin pool scales cooldown smoothly while big pools (>=8 backups) keep full human pause
        small_cd = high_elo_rotation_cooldown_sec(2120, target_elo=2400, pool_backup_count=2)
        large_cd = high_elo_rotation_cooldown_sec(2120, target_elo=2400, pool_backup_count=10)
        self.assertLessEqual(small_cd, 210)
        self.assertGreaterEqual(large_cd, 780)

        with tempfile.TemporaryDirectory() as tmpdir:
            base = Path(tmpdir)
            vault = SellerVault(base / "vault.json")
            profiles = [{"id": "default", "label": "Main", "username": "", "dir": "browser_profile"}]
            badges = {}
            statuses = {}
            for i in range(1, 10):
                pid = f"acc_{i}"
                uname = f"Bot_{i}"
                vault.save_account(pid, {"username": uname, "status": "ready", "chess_email": f"{pid}@m.com", "chess_password": "pw"})
                profiles.append({"id": pid, "label": f"#{i}", "username": uname, "dir": pid})
                badges[uname.lower()] = {"username": uname.lower(), "banned": False, "ratings": {"blitz": 2120}}
                statuses[pid] = "ready"

            cfg = AppConfig(
                autopilot_time_control="3",
                autopilot_target_elo=2400,
                autopilot_queue_enabled=True,
                autopilot_max_concurrent=4,
                autopilot_smart_quota_allocation=False,
                browser_profiles=profiles,
            )
            workers = {f"acc_{i}": SimpleNamespace(state=SimpleNamespace(running=True)) for i in range(1, 5)}
            now_m = time.monotonic()
            # acc_5 and acc_6 in long 14m/16m spaced pauses; acc_7, acc_8, acc_9 ready unpaused backups
            # wait -> remove acc_9 first so when 4 backups (Wait: 5..9) exist:
            started: list[str] = []
            logs: list[tuple[str, str]] = []
            fake_win = SimpleNamespace(
                cfg=cfg,
                _pool_lock=threading.RLock(),
                _pool_active=True,
                _pool_stopping=False,
                _pool_manual_stopped=set(),
                _pool_error_blocked=set(),
                _pool_cooldown_until={"acc_5": now_m + 840.0, "acc_6": now_m + 960.0},
                _pool_cooldown_reasons={"acc_5": "rotated", "acc_6": "rotated"},
                _pool_cooldown_duration={"acc_5": 840.0, "acc_6": 960.0},
                _pool_cooldown_released_at={},
                _queue_advanced_for={"acc_5", "acc_6"},
                _pending_queue_launches=set(),
                _autopilot_workers=workers,
                _ap_states={},
                _sale_server=SimpleNamespace(vault=vault),
                _build_sale_statuses=lambda: statuses,
                _get_badges_snapshot=lambda: badges,
                _on_autopilot_log=lambda pid, msg, _k="info": logs.append((pid, msg)),
                _emit_pool_state=lambda: None,
                _start_autopilot_worker_locked=lambda pid: (
                    started.append(pid)
                    or workers.__setitem__(pid, SimpleNamespace(state=SimpleNamespace(running=True)))
                    or True
                ),
            )

            with patch.object(app_mod, "BASE_DIR", base), patch.object(app_mod, "normalize_browser_profiles"):
                # Case A: Plenty of unpaused backups (acc_7,8,9 + more -> wait 4 backups >= max_conc=4): pauses untouched
                statuses["acc_4_extra"] = "ready"
                profiles.append({"id": "acc_10", "label": "#10", "username": "Bot_10", "dir": "acc_10"})
                vault.save_account("acc_10", {"username": "Bot_10", "status": "ready", "chess_email": "10@m.com", "chess_password": "pw"})
                badges["bot_10"] = {"username": "bot_10", "banned": False, "ratings": {"blitz": 2120}}
                statuses["acc_10"] = "ready"
                reb_full = app_mod.ChessAssistantWindow._rebalance_pool_pauses_locked(fake_win, now_m=now_m)
                self.assertEqual(reb_full["released"], [])
                self.assertEqual(reb_full["accelerated"], [])
                self.assertGreater(fake_win._pool_cooldown_until["acc_5"] - now_m, 800.0)

                # Case B: Reserve shrinks to 1 ready backup (< max_conc=4) while 4 slots run -> upcoming pauses accelerate
                for drop_pid in ("acc_8", "acc_9", "acc_10"):
                    statuses[drop_pid] = "listed"
                reb_thin = app_mod.ChessAssistantWindow._rebalance_pool_pauses_locked(fake_win, now_m=now_m)
                self.assertEqual(reb_thin["released"], [])
                self.assertEqual(set(reb_thin["accelerated"]), {"acc_5", "acc_6"})
                self.assertLessEqual(fake_win._pool_cooldown_until["acc_5"] - now_m, 30.0)
                self.assertLessEqual(fake_win._pool_cooldown_until["acc_6"] - now_m, 65.0)

                # Case C: 2 slots drop (acc_3, acc_4 done & listed) with only 1 ready backup (acc_7) -> longest-rested pause (acc_5) ends IMMEDIATELY
                workers["acc_3"].state.running = False
                workers["acc_4"].state.running = False
                statuses["acc_3"] = "listed"
                statuses["acc_4"] = "listed"
                launched_now = app_mod.ChessAssistantWindow._fill_pool_slots_if_active(fake_win)
                self.assertEqual(launched_now, 2)
                self.assertEqual(set(started), {"acc_7", "acc_5"})
                self.assertNotIn("acc_5", fake_win._pool_cooldown_until)
                self.assertEqual(sum(1 for w in workers.values() if w.state.running), 4)

    def test_system_resource_usage_and_ui_metrics_pill(self) -> None:
        import time
        import app as app_mod

        m1, t1 = app_mod.read_system_resource_usage(None)
        self.assertIn("cpu_pct", m1)
        self.assertIn("ram_pct", m1)
        self.assertIsInstance(m1["ram_pct"], float)
        self.assertGreater(m1["ram_total_gb"], 0.0)
        time.sleep(0.05)
        m2, t2 = app_mod.read_system_resource_usage(t1)
        if t1 is not None and t2 is not None:
            self.assertIsInstance(m2["cpu_pct"], float)
            self.assertGreaterEqual(m2["cpu_pct"], 0.0)
            self.assertLessEqual(m2["cpu_pct"], 100.0)

        ui_dir = Path(app_mod.BASE_DIR) / "ui"
        html = (ui_dir / "index.html").read_text(encoding="utf-8")
        js = (ui_dir / "app.js").read_text(encoding="utf-8")
        self.assertIn('id="sysMetricsPill"', html)
        self.assertIn("renderSystemMetrics", js)
        self.assertIn('version: "2.4.2"', js)
        self.assertIn('version: "2.4.3"', js)

    def test_gaming_mode_threads_compat_max_games_cooldown_and_cul0_fixes(self) -> None:
        import threading
        import time
        from types import SimpleNamespace
        from unittest.mock import MagicMock, create_autospec, patch
        import account_creator as ac
        import app as app_mod
        from autopilot import AutopilotWorker
        from config import AppConfig
        from engines import UnifiedEngineService

        # 1. Real UnifiedEngineService accepts both normal_threads= and legacy base_threads= without TypeError
        svc = UnifiedEngineService()
        svc.sf._engine = MagicMock()
        svc.ref_sf._engine = None
        svc.apply_live_gaming_mode(True, normal_threads=2)
        svc.apply_live_gaming_mode(False, base_threads=3)
        self.assertGreaterEqual(svc.sf._engine.configure.call_count, 2)

        # 2. Autopilot _maybe_cap_target_on_opening_loss respects autopilot_sell_on_opening_loss=False
        with tempfile.TemporaryDirectory() as tmpdir:
            base = Path(tmpdir)
            with patch("autopilot.ChessComReader"), patch("autopilot.UnifiedEngineService"):
                w_off = AutopilotWorker(
                    base,
                    AppConfig(autopilot_target_elo=2300, autopilot_sell_on_opening_loss=False),
                    {"id": "acc_x", "label": "#x", "dir": "px"},
                    on_state=lambda _s: None,
                    on_log=lambda *_a: None,
                )
            w_off.state.games_played = 1
            w_off.state.losses = 1
            self.assertFalse(w_off._maybe_cap_target_on_opening_loss(1340, initial_category_games=0))

        # 3. max_games exit enters pool cooldown instead of immediately restarting in 3s
        with tempfile.TemporaryDirectory() as tmpdir:
            base = Path(tmpdir)
            vault = SellerVault(base / "vault.json")
            vault.save_account("acc_m", {"username": "MaxBot", "status": "ready"})
            cfg = AppConfig(autopilot_queue_enabled=True, autopilot_max_concurrent=1, browser_profiles=[{"id": "acc_m", "label": "#m", "username": "MaxBot", "dir": "pm"}])
            fake_win = SimpleNamespace(
                cfg=cfg,
                _pool_lock=threading.RLock(),
                _pool_active=True,
                _pool_stopping=False,
                _pool_manual_stopped=set(),
                _pool_cooldown_until={},
                _pool_cooldown_reasons={},
                _pool_cooldown_duration={},
                _pool_rotation_cycles={},
                _queue_advanced_for=set(),
                _pending_queue_launches=set(),
                _autopilot_workers={},
                _ap_states={"acc_m": {"running": True}},
                _last_pool_sig_by_pid={},
                _last_ap_emit_ts={},
                _sale_server=SimpleNamespace(vault=vault),
                _build_sale_statuses=lambda: {"acc_m": "ready"},
                _get_badges_snapshot=lambda: {},
                _get_profile_entry=lambda _p: {"id": "acc_m", "username": "MaxBot"},
                _sync_reserve_progress_from_state=lambda *_a: None,
                _any_autopilot_running=lambda: False,
                _emit_js=lambda _m: None,
                _emit_pool_state=lambda: None,
                _pick_next_autopilot_profile=lambda exclude_pid="": "",
            )
            app_mod.ChessAssistantWindow._on_autopilot_state(
                fake_win,
                "acc_m",
                {"running": False, "phase": "max_games", "username": "MaxBot", "stop_after_game": False},
            )
            self.assertGreater(fake_win._pool_cooldown_until.get("acc_m", 0.0) - time.monotonic(), 800.0)

        # 4. /activate_account verifies server-side on /settings fallback & Sale UI exposes "Enlever de la vente"
        r = create_autospec(ac.ChessComReader, instance=True)
        r.evaluate_js.side_effect = [
            {"href": "https://www.chess.com/home", "needsVerify": True, "verifyButtonText": "Verify", "onActivatePage": False, "isLoginOrRegister": False},
            None,
            {"href": "https://www.chess.com/activate_account", "needsVerify": True, "verifyButtonText": "Activez votre compte", "onActivatePage": True, "hasCaptcha": False, "isLoginOrRegister": False},
            {"clicked": True, "text": "Activez votre compte"},
        ] + [
            {"href": "https://www.chess.com/activate_account", "needsVerify": True, "verifyButtonText": "", "onActivatePage": True, "hasCaptcha": False, "isLoginOrRegister": False}
        ] * 9 + [
            None,  # window.location.href = 'https://www.chess.com/settings'
            {"href": "https://www.chess.com/settings", "needsVerify": False, "hasSettingsUi": True, "onActivatePage": False, "isLoginOrRegister": False},
        ]
        with patch("account_creator.time.sleep", return_value=None):
            act_res = ac.verify_chesscom_email_on_reader(r, lambda _: {"ok": True, "link": "https://links.chess.com/act"}, "u@fmze.net", timeout_sec=5.0)
        self.assertTrue(act_res["ok"])
        self.assertTrue(act_res["verified"])

        sale_html = (Path(app_mod.BASE_DIR) / "ui" / "sale" / "index.html").read_text(encoding="utf-8")
        self.assertIn("setAccountStatus('ready')", sale_html)
        self.assertIn("Enlever de la vente", sale_html)


if __name__ == "__main__":
    unittest.main()
