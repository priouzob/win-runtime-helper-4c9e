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
            self.assertEqual(calls, [("attach", "http://127.0.0.1:9239"), ("nav", "https://www.chess.com/play/online")])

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
                default_mail_provider="outlook",
            )
            save_config(cfg, base)
            reloaded = load_config(base)
            self.assertEqual(reloaded.autopilot_max_concurrent, 6)
            self.assertEqual(reloaded.autopilot_max_relogin_attempts, 5)
            self.assertEqual(reloaded.default_mail_provider, "outlook")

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


if __name__ == "__main__":
    unittest.main()
