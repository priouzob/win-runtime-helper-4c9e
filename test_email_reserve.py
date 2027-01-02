# Chess Assistant Pro - test_email_reserve.py
from __future__ import annotations

import json
import tempfile
import threading
import unittest
from pathlib import Path

import requests

from account_creator import (
    AccountCreationConfig,
    AccountCreationManager,
    classify_registration_page_issue,
    collect_vault_used_emails,
    sync_vault_into_reserve,
)
from eldorado_seller import LocalSaleServer, SellerVault
from email_reserve import (
    QUEUE_BANNED,
    QUEUE_IDLE,
    STATUS_AVAILABLE,
    STATUS_CREATED,
    STATUS_DELIVERED,
    STATUS_FAILED,
    STATUS_IN_PROGRESS,
    EmailReserveStore,
    normalize_email,
)
import reserve_cli


class EmailReserveStoreTests(unittest.TestCase):
    def test_strict_case_insensitive_uniqueness_and_vault_exclusion(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = EmailReserveStore(Path(tmp) / "reserve.db")
            self.assertEqual(normalize_email("  Foo.Bar@Proton.ME "), "foo.bar@proton.me")
            self.assertEqual(normalize_email("invalid-email"), "")

            res = store.import_text(
                "Alice@Proton.me:MailPass1!\n"
                "alice@proton.me:OtherPass!\n"
                "alreadyused@gmail.com:Pass2!\n"
                "badlinewithoutpassword\n"
                "Bob@Gmail.com;MailPassBob$\n",
                existing_used_emails={"ALREADYUSED@gmail.com"},
            )
            self.assertEqual(res["added"], 2)
            self.assertEqual(res["skipped_duplicate"], 2)
            self.assertEqual(res["skipped_invalid"], 1)

            stats = store.stats()
            self.assertEqual(stats[STATUS_AVAILABLE], 2)

    def test_flytellablitz_domain_is_excluded_from_creation_reserve(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db = Path(tmp) / "reserve.db"
            store = EmailReserveStore(db)
            store.import_text(
                "keep@fmze.net:pwKeep1\n"
                "burn@flytellablitz.com:pwBurn1\n"
                "keep2@otpzmail.com:pwKeep2\n"
            )
            self.assertIsNone(store.get_entry_by_email("burn@flytellablitz.com"))
            first = store.reserve_next(profile_id="acc_keep")
            self.assertIsNotNone(first)
            self.assertEqual(first["email"], "keep@fmze.net")
            second = store.reserve_next(profile_id="acc_keep2")
            self.assertIsNotNone(second)
            self.assertEqual(second["email"], "keep2@otpzmail.com")
            self.assertIsNone(store.reserve_next(profile_id="acc_none"))

            conn = store._connect()
            try:
                conn.execute(
                    "INSERT INTO email_accounts (email, email_norm, email_password, status, queue_state, updated_at) "
                    "VALUES (?, ?, ?, ?, ?, ?)",
                    ("late@flytellablitz.com", "late@flytellablitz.com", "pwLate", STATUS_AVAILABLE, "idle", "2027-01-02T00:00:00"),
                )
            finally:
                conn.close()
            store._ensure_builtin_blocklist()
            late = store.get_entry_by_email("late@flytellablitz.com")
            self.assertIsNotNone(late)
            self.assertEqual(late["status"], STATUS_FAILED)
            self.assertEqual(late["failure_reason"], "blocklist_excluded")

    def test_snapshot_entries_keep_next_available_without_full_scan_decrypt(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = EmailReserveStore(Path(tmp) / "reserve.db")
            store.import_text("snap1@outlook.com:pw1\nsnap2@outlook.com:pw2\nsnap3@outlook.com:pw3")
            snap_rows = store.list_snapshot_entries(available_limit=2)
            self.assertEqual([r["email"] for r in snap_rows], ["snap1@outlook.com", "snap2@outlook.com"])
            self.assertEqual(store.list_email_norms(), {"snap1@outlook.com", "snap2@outlook.com", "snap3@outlook.com"})
            light_rows = store.list_snapshot_entries(available_limit=2, decrypt_secrets=False)
            self.assertEqual(light_rows[0]["email_password"], "")
            self.assertTrue(light_rows[0]["has_email_password"])
            self.assertEqual(store.get_entry(1)["email_password"], "pw1")

    def test_concurrent_reservation_is_atomic_and_never_doubles(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = EmailReserveStore(Path(tmp) / "reserve.db")
            store.import_text("solo@proton.me:SecretMail1!")
            results: list[dict | None] = []
            barrier = threading.Barrier(4)

            def worker(idx: int) -> None:
                barrier.wait(timeout=3)
                results.append(store.reserve_next(profile_id=f"acc_{idx}"))

            threads = [threading.Thread(target=worker, args=(i,)) for i in range(4)]
            for t in threads:
                t.start()
            for t in threads:
                t.join(timeout=5)

            claimed = [r for r in results if r is not None]
            self.assertEqual(len(claimed), 1)
            self.assertEqual(claimed[0]["status"], STATUS_IN_PROGRESS)
            self.assertIsNone(store.reserve_next(profile_id="acc_late"))

    def test_lifecycle_preserves_distinct_email_password_through_eldorado_export(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            store = EmailReserveStore(base / "email_reserve.db")
            vault = SellerVault(base / "seller_vault.json")
            mgr = AccountCreationManager(
                store,
                vault,
                config=AccountCreationConfig(cooldown_sec=0.0, reuse_email_password=False),
            )
            store.import_text("seller1@proton.me:OrigMailPass99$\nseller2@proton.me:OrigMailPass88$")

            prep1 = mgr.reserve_and_prepare(profile_id="acc_1", open_browser=False)
            self.assertTrue(prep1["ok"])
            self.assertNotEqual(prep1["chess_password"], "OrigMailPass99$")

            created = mgr.confirm_created(
                entry_id=prep1["entry"]["id"],
                profile_id="acc_1",
                chess_username="GrandDemo99",
            )
            self.assertEqual(created["status"], STATUS_CREATED)
            self.assertEqual(created["email_password"], "OrigMailPass99$")
            self.assertEqual(created["chess_password"], prep1["chess_password"])

            # Verify SellerVault keeps both distinct passwords linked
            v_acc = vault.get_account("acc_1")
            self.assertEqual(v_acc["mail_password"], "OrigMailPass99$")
            self.assertEqual(v_acc["chess_password"], prep1["chess_password"])
            self.assertEqual(v_acc["username"], "GrandDemo99")
            self.assertTrue(v_acc["created_at"])

            # Second entry fails cleanly and does not get reused
            prep2 = mgr.reserve_and_prepare(profile_id="acc_2", open_browser=False)
            failed = mgr.mark_attempt_failed(prep2["entry"]["id"], "captcha_required")
            self.assertEqual(failed["status"], STATUS_FAILED)
            self.assertEqual(failed["failure_reason"], "captcha_required")
            self.assertIsNone(store.reserve_next(profile_id="acc_3"))

            # Ready list & export preserve email_password + chess_password
            ready = store.list_ready_for_eldorado()
            self.assertEqual(len(ready), 1)
            export_json = json.loads(store.export_eldorado_ready("json"))
            self.assertEqual(export_json[0]["email_password"], "OrigMailPass99$")
            self.assertEqual(export_json[0]["chess_password"], prep1["chess_password"])
            self.assertIn("OrigMailPass99$", store.export_eldorado_ready("text"))

            dlv = store.mark_delivered_eldorado("seller1@proton.me", order_id="ORD-4242")
            self.assertEqual(dlv["status"], STATUS_DELIVERED)
            self.assertEqual(dlv["eldorado_order_id"], "ORD-4242")
            self.assertTrue(dlv["eldorado_sent_at"])
            self.assertEqual(store.list_ready_for_eldorado(), [])

    def test_issue_classifier_and_vault_sync_prevents_reuse(self) -> None:
        from account_creator import build_register_step_js, generate_chess_username

        uname = generate_chess_username("Chess")
        self.assertTrue(uname.startswith("Chess"))
        self.assertGreaterEqual(len(uname), 7)
        js = build_register_step_js("demo@proton.me", "Pass123$", uname)
        self.assertIn("registration_email", js)
        self.assertIn("captcha_required", js)

        self.assertEqual(classify_registration_page_issue("This email is already in use"), "email_already_used")
        self.assertEqual(
            classify_registration_page_issue("An account already exists with this email address. Do you want to log in?"),
            "email_already_used",
        )
        self.assertEqual(
            classify_registration_page_issue("Un compte existe déjà avec cette adresse e-mail"),
            "email_already_used",
        )
        self.assertEqual(classify_registration_page_issue("Please verify you are human (hCaptcha)"), "captcha_required")
        self.assertEqual(classify_registration_page_issue("Error 508 Loop Detected"), "")
        self.assertIn("recover_508_signup", js)
        self.assertIn("isLoop508", js)
        self.assertIn("cloudflare_checkbox", js)
        self.assertIn("challenges.cloudflare", js)
        self.assertIn("collectDeep", js)
        self.assertIn("shadowRoot", js)
        self.assertIn("data-sitekey", js)
        self.assertIn("complete the security check", js)
        self.assertEqual(classify_registration_page_issue("Password is too weak"), "invalid_password")
        self.assertEqual(classify_registration_page_issue("502 Bad Gateway timed out"), "network_timeout")

        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            vault = SellerVault(base / "seller_vault.json")
            vault.save_account("acc_old", {
                "username": "OldUser",
                "chess_email": "existing@proton.me",
                "mail_password": "ExistingMailPw!",
                "chess_password": "ExistingChessPw!",
                "status": "sold",
            })
            store = EmailReserveStore(base / "reserve.db")
            synced = sync_vault_into_reserve(store, vault)
            self.assertEqual(synced, 1)
            imp = store.import_text("EXISTING@proton.me:NewTry!", existing_used_emails=collect_vault_used_emails(vault))
            self.assertEqual(imp["added"], 0)
            self.assertEqual(imp["skipped_duplicate"], 1)


class ReserveServerAndCliTests(unittest.TestCase):
    def test_local_sale_server_reserve_routes_and_cli_roundtrip(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            srv = LocalSaleServer(
                get_profiles_fn=lambda: [{"id": "acc_1", "label": "Compte #1", "username": ""}],
                get_badges_fn=lambda: {},
                base_dir=base,
            )
            url = srv.start()
            try:
                base_url, tok = url.split("?token=")
                h = {"X-Sale-Token": tok}
                r_imp = requests.post(
                    f"{base_url}api/reserve/import",
                    headers=h,
                    json={"raw_text": "pool1@proton.me:MailPw123$"},
                    timeout=3,
                ).json()
                self.assertTrue(r_imp["ok"])
                self.assertEqual(r_imp["added"], 1)

                r_start = requests.post(
                    f"{base_url}api/reserve/start",
                    headers=h,
                    json={"profile_id": "acc_1", "cooldown_sec": 0},
                    timeout=3,
                ).json()
                self.assertTrue(r_start["ok"])
                eid = r_start["entry"]["id"]

                r_comp = requests.post(
                    f"{base_url}api/reserve/complete",
                    headers=h,
                    json={"entry_id": eid, "profile_id": "acc_1", "chess_username": "PoolChess1"},
                    timeout=3,
                ).json()
                self.assertTrue(r_comp["ok"])

                exp_txt = requests.get(f"{base_url}api/reserve/export?format=text&token={tok}", timeout=3).text
                self.assertIn("MailPw123$", exp_txt)
                self.assertIn("PoolChess1", exp_txt)

                # Marking sold via /api/account/save marks reserve entry delivered_eldorado
                requests.post(
                    f"{base_url}api/account/save",
                    headers=h,
                    json={"profile_id": "acc_1", "status": "sold", "eldorado_order_id": "ELD-77"},
                    timeout=3,
                )
                entry = srv.reserve.get_entry(eid)
                self.assertEqual(entry["status"], STATUS_DELIVERED)
                self.assertEqual(entry["eldorado_order_id"], "ELD-77")
            finally:
                srv.stop()

            cli_db = base / "cli.db"
            cli_vault = base / "cli_vault.json"
            self.assertEqual(reserve_cli.main(["--db", str(cli_db), "--vault", str(cli_vault), "import", "--text", "cli@proton.me:CliPw9!"]), 0)
            self.assertEqual(reserve_cli.main(["--db", str(cli_db), "--vault", str(cli_vault), "reserve-next"]), 0)
            self.assertEqual(reserve_cli.main(["--db", str(cli_db), "--vault", str(cli_vault), "mark-created", "--id", "1", "--username", "CliChess"]), 0)
            self.assertEqual(reserve_cli.main(["--db", str(cli_db), "--vault", str(cli_vault), "ready", "--format", "csv"]), 0)
            self.assertEqual(reserve_cli.main(["--db", str(cli_db), "--vault", str(cli_vault), "delivered", "--target", "cli@proton.me", "--order-id", "O-9"]), 0)

    def test_four_field_outlook_import_preserves_tokens_and_separates_chess_password(self) -> None:
        tok_with_colons = "M.C526_BAY.0.U.-CpB8*test:part2:part3$end"
        uuid_val = "9e5f94bc-e8a4-4e73-b8be-63a64c8fd50e"
        raw_text = (
            f"JohnDoe99@outlook.com:MailOrigPw1!:{tok_with_colons}:{uuid_val}\n"
            f"JOHNDOE99@OUTLOOK.COM:Duplicate!:{tok_with_colons}:{uuid_val}\n"
            "legacy2@hotmail.com:HotmailPw2#\n"
        )
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            store = EmailReserveStore(base / "email_reserve.db")
            vault = SellerVault(base / "vault.json")
            mgr = AccountCreationManager(store, vault, config=AccountCreationConfig(cooldown_sec=0.0))

            res = store.import_text(raw_text)
            self.assertEqual(res["added"], 2)
            self.assertEqual(res["skipped_duplicate"], 1)

            prep = mgr.reserve_and_prepare(profile_id="acc_2", open_browser=False)
            self.assertTrue(prep["ok"])
            entry = prep["entry"]
            self.assertEqual(entry["email"], "JohnDoe99@outlook.com")
            self.assertEqual(entry["email_password"], "MailOrigPw1!")
            self.assertEqual(entry["auth_token"], tok_with_colons)
            self.assertEqual(entry["uuid_or_client_id"], uuid_val)
            self.assertEqual(entry["mail_provider"], "outlook")
            self.assertEqual(entry["mail_provider_url"], "https://outlook.live.com/")

            chess_pw = prep["chess_password"]
            self.assertNotEqual(chess_pw, entry["email_password"])
            self.assertEqual(entry["chess_password"], chess_pw)

            # Confirm created without losing mail_password/auth_token/uuid or setting Proton URL
            confirmed = mgr.confirm_created(entry["id"], "acc_2", "JohnChess99", chess_pw)
            self.assertEqual(confirmed["email_password"], "MailOrigPw1!")
            self.assertEqual(confirmed["auth_token"], tok_with_colons)
            self.assertEqual(confirmed["uuid_or_client_id"], uuid_val)
            self.assertEqual(confirmed["mail_provider_url"], "https://outlook.live.com/")

            v_rec = vault.get_account("acc_2")
            self.assertEqual(v_rec["mail_password"], "MailOrigPw1!")
            self.assertEqual(v_rec["chess_password"], chess_pw)
            self.assertEqual(v_rec["auth_token"], tok_with_colons)
            self.assertEqual(v_rec["uuid_or_client_id"], uuid_val)
            self.assertEqual(v_rec["mail_provider"], "outlook")
            self.assertIn("outlook.live.com", v_rec["mail_provider_url"])

            # Verify JSON export retains auth_token & uuid and BAN flag updates reserve queue_state
            exp_json = json.loads(store.export_eldorado_ready("json"))
            self.assertEqual(len(exp_json), 1)
            self.assertEqual(exp_json[0]["auth_token"], tok_with_colons)
            self.assertEqual(exp_json[0]["uuid_or_client_id"], uuid_val)

            b_row = store.mark_banned(profile_id="acc_2", banned=True, reason="manual_ban")
            self.assertEqual(b_row["queue_state"], QUEUE_BANNED)
            ub_row = store.mark_banned(profile_id="acc_2", banned=False)
            self.assertEqual(ub_row["queue_state"], QUEUE_IDLE)

    def test_username_taken_retries_and_verify_code_autofill_completes_creation(self) -> None:
        from unittest.mock import MagicMock, create_autospec, patch
        import account_creator as ac

        self.assertEqual(ac.classify_registration_page_issue("This username is already taken"), "")
        self.assertEqual(
            ac.classify_registration_page_issue("This email address is already registered"),
            "email_already_used",
        )

        js_src = ac.build_register_step_js("auto1@outlook.com", "StrongPw!1", "AutoChess123")
        self.assertIn("with email", js_src)
        self.assertIn("i accept", js_src)
        self.assertIn('[role="button"]', js_src)
        self.assertIn("window.context.user.username", js_src)
        self.assertIn("skip for now", js_src)
        self.assertIn("non, merci", js_src)
        self.assertIn('[data-test-element="user-popover-username"]', js_src)
        self.assertNotIn("user-tagline-username", js_src)
        self.assertIn("INVALID_USERNAMES", js_src)
        self.assertIn("matches.sort", js_src)
        self.assertNotIn("/selected|active|checked/i", js_src)
        self.assertIn("tournoi", js_src)
        self.assertIn("tournament", js_src)
        self.assertIn("skill-ready", js_src)
        self.assertNotIn("t.includes('intermediate')", js_src)
        self.assertLess(js_src.index("setVal(emailInp, c.email)"), js_src.index("stage: 'captcha_required'"))
        self.assertNotIn("bt === 'sign up' || bt === \"s'inscrire\"", js_src.split("// Skill level onboarding")[0])
        self.assertIn('low.includes("nom d\'utilisateur déjà pris")', js_src)

        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            (base / "browser_profiles" / "acc_auto").mkdir(parents=True)
            store = EmailReserveStore(base / "reserve.db")
            vault = SellerVault(base / "vault.json")
            browser = MagicMock()
            browser.read_webmail_code.return_value = {"ok": True, "code": "482910"}
            mgr = AccountCreationManager(
                store,
                vault,
                browser_automator=browser,
                config=AccountCreationConfig(cooldown_sec=0.0),
            )
            store.import_text("auto1@outlook.com:MailPw99!")
            prep = mgr.reserve_and_prepare(profile_id="acc_auto", open_browser=False)
            eid = prep["entry"]["id"]

            fake_reader = create_autospec(ac.ChessComReader, instance=True)
            fake_reader.connect.return_value = True
            fake_reader.evaluate_js.side_effect = [
                {"stage": "username_taken", "txt": "This username is already taken"},
                {"stage": "pending", "txt": "Please enter the confirmation code sent to verify your email"},
                True,
                {"stage": "logged_in", "username": "RetryWinner99"},
            ]

            step_events = []
            with (
                patch.object(ac, "_find_cdp_port_owning_dir", return_value=9229),
                patch.object(ac, "ChessComReader", return_value=fake_reader),
                patch("account_creator.time.sleep", return_value=None),
            ):
                res = mgr.drive_registration_until_done(
                    base_dir=base,
                    entry_id=eid,
                    profile_id="acc_auto",
                    profile_rel_dir="browser_profiles/acc_auto",
                    email="auto1@outlook.com",
                    chess_password=prep["chess_password"],
                    initial_username="TakenName1",
                    timeout_sec=30.0,
                    on_step_fn=lambda stg, pay: step_events.append((stg, dict(pay))),
                )

            self.assertTrue(res["ok"])
            self.assertEqual(res["username"], "RetryWinner99")
            self.assertTrue(all(pay.get("chess_password") == prep["chess_password"] for _, pay in step_events))
            self.assertTrue(any(stg == "email_code_found" and pay.get("code") == "482910" for stg, pay in step_events))
            entry = store.get_entry(eid)
            self.assertEqual(entry["status"], STATUS_CREATED)
            self.assertEqual(entry["chess_username"], "RetryWinner99")
            self.assertEqual(entry["email_password"], "MailPw99!")
            # Check that verification code 482910 was injected cleanly
            eval_calls = [str(c.args[0]) for c in fake_reader.evaluate_js.call_args_list if c.args]
            self.assertTrue(any("482910" in s for s in eval_calls))

    def test_quoted_msa_artifacts_batch_import_parses_all_fields_cleanly(self) -> None:
        from email_reserve import parse_reserve_entries

        quoted_batch = (
            '"UserOne1@outlook.com:passone12:M.C553_BAY.0.U.MsaArtifacts.-TokOne*A!f8$:9e5f94bc-e8a4-4e73-b8be-63a64c29d753\n'
            'UserTwo2@outlook.com:passtwo34:M.C552_SN1.0.U.MsaArtifacts.-TokTwo$g$$:9e5f94bc-e8a4-4e73-b8be-63a64c29d753"'
        )
        parsed = parse_reserve_entries(quoted_batch)
        self.assertEqual(len(parsed), 2)
        self.assertEqual(parsed[0]["email"], "UserOne1@outlook.com")
        self.assertEqual(parsed[0]["email_password"], "passone12")
        self.assertTrue(parsed[0]["auth_token"].startswith("M.C553_BAY.0.U.MsaArtifacts.-TokOne"))
        self.assertEqual(parsed[0]["uuid_or_client_id"], "9e5f94bc-e8a4-4e73-b8be-63a64c29d753")
        self.assertEqual(parsed[1]["email"], "UserTwo2@outlook.com")
        self.assertEqual(parsed[1]["email_password"], "passtwo34")
        self.assertTrue(parsed[1]["auth_token"].endswith("$g$$"))
        self.assertEqual(parsed[1]["uuid_or_client_id"], "9e5f94bc-e8a4-4e73-b8be-63a64c29d753")

    def test_sale_reserve_start_allocates_virgin_profile_instead_of_logged_in_default(self) -> None:
        from unittest.mock import patch
        import requests
        from sale_server import LocalSaleServer

        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            profiles = [{"id": "default", "label": "Main", "username": "IndependentBowl", "dir": "browser_profile"}]
            (base / "browser_profile" / "Default").mkdir(parents=True)
            alloc_calls = []

            def _alloc() -> dict:
                pid = f"acc_{len(alloc_calls) + 2}"
                entry = {"id": pid, "label": f"Compte #{len(alloc_calls) + 2}", "dir": f"browser_profiles/{pid}", "username": ""}
                profiles.append(entry)
                alloc_calls.append(pid)
                return entry

            srv = LocalSaleServer(
                get_profiles_fn=lambda: list(profiles),
                get_badges_fn=lambda: {},
                base_dir=base,
                allocate_profile_fn=_alloc,
            )
            srv.reserve.import_text("virgin1@outlook.com:MailPass123!")
            with (
                patch("eldorado_browser.verify_outlook_web_login", return_value={"ok": True, "blocked": False, "method": "outlook_web_login"}),
                patch.object(srv.browser, "open_chesscom_for_account", return_value={"ok": True}) as mock_open,
                patch.object(srv.creator, "drive_registration_until_done", return_value={"ok": True, "username": "NewPlayer1"}),
            ):
                url = srv.start()
                try:
                    base_url, tok = url.split("?token=")
                    resp = requests.post(
                        f"{base_url}api/reserve/start",
                        headers={"X-Sale-Token": tok},
                        json={"profile_id": "default", "cooldown_sec": 0},
                        timeout=4,
                    ).json()
                    self.assertTrue(resp["ok"])
                    self.assertEqual(resp["profile_id"], "acc_2")
                    self.assertEqual(alloc_calls, ["acc_2"])
                    mock_open.assert_called_once()
                    self.assertEqual(mock_open.call_args.kwargs["profile_rel_dir"], "browser_profiles/acc_2")
                    self.assertNotEqual(mock_open.call_args.kwargs["username"], "IndependentBowl")
                finally:
                    srv.stop()

    def test_outlook_token_verification_skips_and_quarantines_blocked_emails(self) -> None:
        from unittest.mock import MagicMock, patch
        import requests
        from account_creator import AccountCreationConfig, AccountCreationManager
        from eldorado_api import SellerVault
        from sale_server import LocalSaleServer

        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            store = EmailReserveStore(base / "email_reserve.db")
            vault = SellerVault(base / "vault.json")
            store.import_text(
                "blocked1@outlook.com:pw1:M.C.BlockedTok:9e5f94bc-e8a4-4e73-b8be-63a64c29d753\n"
                "healthy2@outlook.com:pw2:M.C.HealthyTok:9e5f94bc-e8a4-4e73-b8be-63a64c29d753\n"
                "blocked3@outlook.com:pw3:M.C.BlockedTok3:9e5f94bc-e8a4-4e73-b8be-63a64c29d753"
            )
            mgr = AccountCreationManager(store, vault, config=AccountCreationConfig(cooldown_sec=0.0))

            def _fake_verify(email_addr: str, refresh_token: str, client_id: str = "") -> dict:
                if "Blocked" in refresh_token:
                    return {"ok": False, "blocked": True, "error": "invalid_grant: account locked"}
                return {"ok": True, "blocked": False, "method": "imap_oauth2"}

            with (
                patch("eldorado_browser.verify_outlook_oauth_token", side_effect=_fake_verify),
                patch("eldorado_browser.verify_outlook_web_login", return_value={"ok": True, "blocked": False, "method": "outlook_web_login"}),
            ):
                prep = mgr.reserve_and_prepare(
                    profile_id="acc_2",
                    open_browser=False,
                    verify_token=True,
                )
            self.assertTrue(prep["ok"])
            self.assertEqual(prep["entry"]["email"], "healthy2@outlook.com")
            self.assertEqual(len(prep["skipped_blocked"]), 1)
            self.assertEqual(prep["skipped_blocked"][0]["email"], "blocked1@outlook.com")

            # Blocked email is preserved in SQLite as 'failed' (never deleted)
            b1 = store.get_entry_by_email("blocked1@outlook.com")
            self.assertIsNotNone(b1)
            self.assertEqual(b1["status"], "failed")
            self.assertIn("mail_token_blocked", b1["failure_reason"])

            # Verify batch pre-check endpoint /api/reserve/verify_tokens
            srv = LocalSaleServer(get_profiles_fn=lambda: [], get_badges_fn=lambda: {}, base_dir=base)
            with (
                patch("eldorado_browser.verify_outlook_oauth_token", side_effect=_fake_verify),
                patch("eldorado_browser.verify_outlook_web_login", return_value={"ok": True, "blocked": False, "method": "outlook_web_login"}),
            ):
                url = srv.start()
                try:
                    base_url, tok = url.split("?token=")
                    r_chk = requests.post(
                        f"{base_url}api/reserve/verify_tokens",
                        headers={"X-Sale-Token": tok},
                        json={},
                        timeout=4,
                    ).json()
                    self.assertTrue(r_chk["ok"])
                    self.assertEqual(r_chk["checked"], 1)
                    self.assertEqual(r_chk["blocked"], 1)
                    b3 = srv.reserve.get_entry_by_email("blocked3@outlook.com")
                    self.assertEqual(b3["status"], "failed")
                    self.assertIn("mail_token_blocked", b3["failure_reason"])

                    # Verify /api/reserve/cancel sets stop event and marks active in_progress entry failed
                    srv.reserve.import_text("tocancel@outlook.com:pwc")
                    r_st = requests.post(
                        f"{base_url}api/reserve/start",
                        headers={"X-Sale-Token": tok},
                        json={"profile_id": "acc_9", "open_browser": False, "cooldown_sec": 0},
                        timeout=4,
                    ).json()
                    self.assertTrue(r_st["ok"])
                    r_can = requests.post(
                        f"{base_url}api/reserve/cancel",
                        headers={"X-Sale-Token": tok},
                        json={"entry_id": r_st["entry"]["id"]},
                        timeout=4,
                    ).json()
                    self.assertTrue(r_can["ok"])
                    self.assertTrue(srv._reg_stop_event.is_set())
                    self.assertEqual(r_can["entry"]["status"], "failed")
                    self.assertEqual(r_can["entry"]["failure_reason"], "cancelled_by_user")
                finally:
                    srv.stop()

    def test_onboarding_early_detection_confirms_and_survives_stalled_onboarding(self) -> None:
        from unittest.mock import create_autospec, patch
        import account_creator as ac
        from account_creator import AccountCreationConfig, AccountCreationManager
        from eldorado_api import SellerVault

        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            store = EmailReserveStore(base / "reserve.db")
            vault = SellerVault(base / "vault.json")
            mgr = AccountCreationManager(store, vault, config=AccountCreationConfig(cooldown_sec=0.0))
            store.import_text("early@outlook.com:MailEarly1!")
            prep = mgr.reserve_and_prepare(profile_id="acc_7", open_browser=False)
            eid = prep["entry"]["id"]

            fake_reader = create_autospec(ac.ChessComReader, instance=True)
            fake_reader.connect.return_value = True
            # Simulates Chrome landing on /onboarding?returnUrl=... (account ALREADY created!),
            # followed by onboarding timeout/stall before reaching /home.
            fake_reader.evaluate_js.return_value = {
                "stage": "pending",
                "regStep": "onboarding",
                "accountCreated": True,
                "username": "PureCastell813",
                "txt": "Quel est votre niveau",
            }
            step_events: list[tuple[str, dict]] = []
            ticks = iter([0.0, 0.2, 0.5, 1.0, 1.0, 27.0, 27.5])
            with (
                patch.object(ac, "_find_cdp_port_owning_dir", return_value=9235),
                patch.object(ac, "ChessComReader", return_value=fake_reader),
                patch("account_creator.time.sleep", return_value=None),
                patch("account_creator.time.monotonic", side_effect=lambda: next(ticks, 30.0)),
            ):
                res = mgr.drive_registration_until_done(
                    base_dir=base,
                    entry_id=eid,
                    profile_id="acc_7",
                    profile_rel_dir="browser_profiles/acc_7",
                    email="early@outlook.com",
                    chess_password=prep["chess_password"],
                    initial_username="PureCastell813",
                    timeout_sec=120.0,
                    on_step_fn=lambda stg, pay: step_events.append((stg, dict(pay))),
                )

            self.assertTrue(res["ok"])
            self.assertEqual(res["username"], "PureCastell813")
            self.assertTrue(any(stg == "account_detected" and pay.get("username") == "PureCastell813" for stg, pay in step_events))
            self.assertTrue(any(stg == "created" and pay.get("username") == "PureCastell813" for stg, pay in step_events))
            fake_reader.persist_session_cookies.assert_called_with(allow_phpsessid_only=True)
            entry = store.get_entry(eid)
            self.assertEqual(entry["status"], STATUS_CREATED)
            self.assertEqual(entry["chess_username"], "PureCastell813")
            v_acc = vault.get_account("acc_7")
            self.assertEqual(v_acc["username"], "PureCastell813")
            self.assertEqual(v_acc["chess_email"], "early@outlook.com")
            self.assertEqual(v_acc["mail_password"], "MailEarly1!")

    def test_register_backtrack_loop_pauses_resubmit_and_recovers_if_account_exists(self) -> None:
        from unittest.mock import create_autospec, patch
        import account_creator as ac
        from account_creator import AccountCreationConfig, AccountCreationManager
        from eldorado_api import SellerVault

        # Case A: Backtrack to step 1 while account was NOT created -> pause auto-submit cleanly
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            store = EmailReserveStore(base / "reserve.db")
            vault = SellerVault(base / "vault.json")
            mgr = AccountCreationManager(store, vault, config=AccountCreationConfig(cooldown_sec=0.0))
            store.import_text("loop1@outlook.com:LoopPw1!")
            prep = mgr.reserve_and_prepare(profile_id="acc_8", open_browser=False)
            eid = prep["entry"]["id"]

            fake_reader = create_autospec(ac.ChessComReader, instance=True)
            fake_reader.connect.return_value = True
            fake_reader.read_logged_in_username.return_value = ""
            eval_calls_allow_submit: list[bool] = []
            responses = iter([
                {"stage": "pending", "regStep": "username", "submittedStep": "username", "acted": ["submit:continue"], "txt": ""},
                {"stage": "pending", "regStep": "splash", "submittedStep": "", "acted": [], "txt": "Create Your Chess.com Account"},
                {"stage": "pending", "regStep": "splash", "submittedStep": "", "acted": [], "txt": "Create Your Chess.com Account"},
            ])

            def _fake_eval(expr, timeout=0.0):
                eval_calls_allow_submit.append('"allowSubmit": true' in str(expr))
                return next(responses, {"stage": "pending", "regStep": "splash", "submittedStep": "", "acted": [], "txt": ""})

            fake_reader.evaluate_js.side_effect = _fake_eval
            step_events: list[tuple[str, dict]] = []
            ticks = iter([0.0, 0.1, 0.2, 1.0, 2.0, 3.0, 4.0, 10.0, 11.0, 12.0, 25.0])
            with (
                patch.object(ac, "_find_cdp_port_owning_dir", return_value=9235),
                patch.object(ac, "ChessComReader", return_value=fake_reader),
                patch.object(ac, "_check_chesscom_username_exists", return_value=False),
                patch("account_creator.time.sleep", return_value=None),
                patch("account_creator.time.monotonic", side_effect=lambda: next(ticks, 30.0)),
            ):
                mgr.drive_registration_until_done(
                    base_dir=base,
                    entry_id=eid,
                    profile_id="acc_8",
                    profile_rel_dir="browser_profiles/acc_8",
                    email="loop1@outlook.com",
                    chess_password=prep["chess_password"],
                    initial_username="LoopKnight11",
                    timeout_sec=20.0,
                    on_step_fn=lambda stg, pay: step_events.append((stg, dict(pay))),
                )
            self.assertTrue(any(stg == "loop_paused" for stg, _ in step_events))
            self.assertIn(False, eval_calls_allow_submit)

        # Case B: Backtrack after username submit when account WAS already created -> switch to /login
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            store = EmailReserveStore(base / "reserve.db")
            vault = SellerVault(base / "vault.json")
            mgr = AccountCreationManager(store, vault, config=AccountCreationConfig(cooldown_sec=0.0))
            store.import_text("loop2@outlook.com:LoopPw2!")
            prep = mgr.reserve_and_prepare(profile_id="acc_9", open_browser=False)
            eid = prep["entry"]["id"]

            fake_reader = create_autospec(ac.ChessComReader, instance=True)
            fake_reader.connect.return_value = True
            fake_reader.evaluate_js.side_effect = [
                {"stage": "pending", "regStep": "username", "submittedStep": "username", "acted": ["submit:continue"], "txt": ""},
                {"stage": "pending", "regStep": "splash", "submittedStep": "", "acted": [], "txt": ""},
                None,  # window.location.href = 'https://www.chess.com/login'
                {"stage": "logged_in", "username": "LoopWinner22"},
            ]
            with (
                patch.object(ac, "_find_cdp_port_owning_dir", return_value=9235),
                patch.object(ac, "ChessComReader", return_value=fake_reader),
                patch.object(ac, "_check_chesscom_username_exists", return_value=True),
                patch("account_creator.time.sleep", return_value=None),
            ):
                res = mgr.drive_registration_until_done(
                    base_dir=base,
                    entry_id=eid,
                    profile_id="acc_9",
                    profile_rel_dir="browser_profiles/acc_9",
                    email="loop2@outlook.com",
                    chess_password=prep["chess_password"],
                    initial_username="LoopWinner22",
                    timeout_sec=30.0,
                )
            self.assertTrue(res["ok"])
            self.assertEqual(res["username"], "LoopWinner22")
            self.assertEqual(store.get_entry(eid)["status"], STATUS_CREATED)

    def test_transient_outlook_api_failure_releases_reservation_without_linking(self) -> None:
        from unittest.mock import patch

        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            store = EmailReserveStore(base / "reserve.db")
            vault = SellerVault(base / "vault.json")
            store.import_text("flaky1@outlook.com:pw1:M.C.Tok1:9e5f94bc-e8a4-4e73-b8be-63364c29d753")
            mgr = AccountCreationManager(store, vault, config=AccountCreationConfig(cooldown_sec=0.0))
            with patch(
                "eldorado_browser.verify_outlook_oauth_token",
                return_value={"ok": False, "blocked": False, "error": "Timeout API Outlook"},
            ):
                prep = mgr.reserve_and_prepare(profile_id="acc_10", open_browser=False, verify_token=True)
            self.assertFalse(prep["ok"])
            self.assertIn("Timeout API Outlook", prep["error"])
            row = store.get_entry_by_email("flaky1@outlook.com")
            self.assertIsNotNone(row)
            self.assertEqual(row["status"], STATUS_AVAILABLE)
            self.assertEqual(row["profile_id"], "")
            self.assertEqual(vault.get_account("acc_10"), {})

    def test_blocklist_dedup_auto_verify_on_import_and_recheck_blocked(self) -> None:
        from unittest.mock import patch

        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            srv = LocalSaleServer(get_profiles_fn=lambda: [], get_badges_fn=lambda: {}, base_dir=base)
            # Simulate an old false-positive IMAP block in failed
            srv.reserve.import_text("recover1@outlook.com:pwR:M.C.RecTok:9e5f94bc-e8a4-4e73-b8be-63a64c29d753")
            rec_entry = srv.reserve.get_entry_by_email("recover1@outlook.com")
            srv.reserve.mark_failed(int(rec_entry["id"]), "mail_token_blocked: User is authenticated but not connected.")

            def _fake_verify(email_addr: str, refresh_token: str, client_id: str = "") -> dict:
                if "Dead" in refresh_token:
                    return {"ok": False, "blocked": True, "error": "invalid_grant: expired"}
                return {"ok": True, "blocked": False, "method": "outlook_rest_v2"}

            with (
                patch("eldorado_browser.verify_outlook_oauth_token", side_effect=_fake_verify),
                patch("eldorado_browser.verify_outlook_web_login", return_value={"ok": True, "blocked": False, "method": "outlook_web_login"}),
            ):
                url = srv.start()
                try:
                    base_url, tok = url.split("?token=")
                    h = {"X-Sale-Token": tok}
                    raw_txt = "\n".join([
                        "good1@outlook.com:pw1:M.C.Good1:9e5f94bc-e8a4-4e73-b8be-63a64c29d753",
                        "GOOD1@outlook.com:pw1:M.C.Good1:9e5f94bc-e8a4-4e73-b8be-63a64c29d753",  # intra-batch dup
                        "dead1@outlook.com:pw2:M.C.Dead1:9e5f94bc-e8a4-4e73-b8be-63a64c29d753",
                        "banned@spamdomain.com:pw3",
                        "badline_no_pw",
                    ])
                    blk_txt = "@spamdomain.com\nblockedexact@outlook.com:ignoredpw"
                    r_imp = requests.post(
                        f"{base_url}api/reserve/import",
                        headers=h,
                        json={"raw_text": raw_txt, "blocklist_text": blk_txt, "auto_verify": True},
                        timeout=5,
                    ).json()
                    self.assertTrue(r_imp["ok"])
                    self.assertEqual(r_imp["added"], 2)  # good1 + dead1
                    self.assertEqual(r_imp["skipped_duplicate"], 1)
                    self.assertEqual(r_imp["skipped_blocklist"], 1)
                    self.assertEqual(r_imp["skipped_invalid"], 1)
                    self.assertEqual(r_imp["verify"]["valid"], 1)
                    self.assertEqual(r_imp["verify"]["blocked"], 1)
                    self.assertEqual(srv.reserve.get_entry_by_email("good1@outlook.com")["status"], STATUS_AVAILABLE)
                    self.assertEqual(srv.reserve.get_entry_by_email("dead1@outlook.com")["status"], "failed")
                    self.assertIsNone(srv.reserve.get_entry_by_email("banned@spamdomain.com"))

                    # Adding blocklist later also quarantines existing matching available row
                    r_blk = requests.post(
                        f"{base_url}api/reserve/import",
                        headers=h,
                        json={"raw_text": "", "blocklist_text": "good1@outlook.com"},
                        timeout=5,
                    ).json()
                    self.assertTrue(r_blk["ok"])
                    self.assertEqual(r_blk["blocklist"]["quarantined_available"], 1)
                    self.assertEqual(srv.reserve.get_entry_by_email("good1@outlook.com")["failure_reason"], "blocklist_excluded")

                    # Recheck false-positive IMAP blocks restores recover1@outlook.com
                    r_rec = requests.post(f"{base_url}api/reserve/recheck_blocked", headers=h, json={}, timeout=5).json()
                    self.assertTrue(r_rec["ok"])
                    self.assertEqual(r_rec["restored"], 1)
                    self.assertEqual(srv.reserve.get_entry_by_email("recover1@outlook.com")["status"], STATUS_AVAILABLE)
                finally:
                    srv.stop()

    def test_creator_opens_on_left_monitor_and_steps_rapidly(self) -> None:
        from unittest.mock import MagicMock, create_autospec, patch
        import account_creator as ac
        from account_creator import AccountCreationConfig, AccountCreationManager
        from eldorado_api import SellerVault
        from eldorado_browser import EldoradoBrowserAutomator

        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            vault = SellerVault(base / "vault.json")
            browser = EldoradoBrowserAutomator(vault, base_dir=base)
            left_bounds = {"left": -1920, "top": 165, "width": 1920, "height": 1080}
            fake_reader = create_autospec(ac.ChessComReader, instance=True)
            with (
                patch("eldorado_browser.get_left_secondary_monitor_bounds", return_value=left_bounds),
                patch("eldorado_browser._find_cdp_port_owning_dir", return_value=None),
                patch("eldorado_browser._find_chrome_executable", return_value=("C:/Chrome/chrome.exe", "chrome")),
                patch("eldorado_browser.requests.get", side_effect=OSError("not running")),
                patch("eldorado_browser.subprocess.Popen") as mock_popen,
                patch("eldorado_browser.ChessComReader", return_value=fake_reader),
                patch("eldorado_browser.position_cdp_window_bounds", return_value=True) as mock_pos,
                patch("eldorado_browser.time.sleep", return_value=None),
            ):
                res = browser.open_chesscom_for_account(
                    profile_rel_dir="browser_profiles/acc_50",
                    mode="register",
                    email="fast@outlook.com",
                    password="Pw!",
                    username="FastKnight101",
                )
            self.assertTrue(res["ok"])
            self.assertEqual(res.get("bounds"), left_bounds)
            cmd_args = mock_popen.call_args.args[0]
            self.assertIn("--window-position=-1920,165", cmd_args)
            self.assertIn("--window-size=1920,1080", cmd_args)
            self.assertNotIn("--start-maximized", cmd_args)
            mock_pos.assert_called_once()

            # Cross-step transitions advance immediately without waiting 5.5s per step
            store = EmailReserveStore(base / "reserve.db")
            mgr = AccountCreationManager(store, vault, config=AccountCreationConfig())
            self.assertLessEqual(mgr.config.cooldown_sec, 1.5)
            store.import_text("faststep@outlook.com:MailFast1!")
            prep = mgr.reserve_and_prepare(profile_id="acc_51", open_browser=False)
            eid = prep["entry"]["id"]

            step_reader = create_autospec(ac.ChessComReader, instance=True)
            step_reader.connect.return_value = True
            allow_flags: list[bool] = []
            step_responses = iter([
                {"stage": "pending", "regStep": "splash", "submittedStep": "splash", "acted": ["open_email_form"], "txt": ""},
                {"stage": "pending", "regStep": "email_pw", "submittedStep": "email_pw", "acted": ["email", "password", "submit:continue"], "txt": ""},
                {"stage": "pending", "regStep": "skill", "submittedStep": "skill", "acted": ["skill", "submit:continue"], "txt": ""},
                {"stage": "pending", "regStep": "username", "submittedStep": "username", "acted": ["username", "submit:continue"], "txt": ""},
                {"stage": "logged_in", "username": "FastKnight101", "accountCreated": True, "txt": ""},
            ])
            clock_t = {"v": 0.0}

            def _eval_step(expr, timeout=0.0):
                if '"allowSubmit":' in str(expr):
                    allow_flags.append('"allowSubmit": true' in str(expr))
                    return next(step_responses)
                return {"needsVerify": False, "explicitlyVerifiedText": True}

            step_reader.evaluate_js.side_effect = _eval_step
            with (
                patch.object(ac, "_find_cdp_port_owning_dir", return_value=9236),
                patch.object(ac, "ChessComReader", return_value=step_reader),
                patch("account_creator.time.sleep", side_effect=lambda _s: clock_t.__setitem__("v", clock_t["v"] + 0.45)),
                patch("account_creator.time.monotonic", side_effect=lambda: clock_t["v"]),
            ):
                done = mgr.drive_registration_until_done(
                    base_dir=base,
                    entry_id=eid,
                    profile_id="acc_51",
                    profile_rel_dir="browser_profiles/acc_51",
                    email="faststep@outlook.com",
                    chess_password=prep["chess_password"],
                    initial_username="FastKnight101",
                    timeout_sec=30.0,
                )
            self.assertTrue(done["ok"])
            self.assertEqual(done["username"], "FastKnight101")
            self.assertTrue(all(allow_flags))

    def test_cloudflare_checkbox_is_clicked_during_registration(self) -> None:
        from unittest.mock import create_autospec, patch
        import account_creator as ac
        from account_creator import AccountCreationConfig, AccountCreationManager
        from eldorado_api import SellerVault

        js_src = ac.build_register_step_js("cf@outlook.com", "StrongPw1!", "CloudKnight1")
        self.assertIn("cloudflare_checkbox", js_src)
        self.assertIn("clickX", js_src)

        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            store = EmailReserveStore(base / "reserve.db")
            vault = SellerVault(base / "vault.json")
            mgr = AccountCreationManager(store, vault, config=AccountCreationConfig(cooldown_sec=0.0))
            store.import_text("cf@outlook.com:MailPw1!")
            prep = mgr.reserve_and_prepare(profile_id="acc_cf", open_browser=False)
            eid = prep["entry"]["id"]

            fake_reader = create_autospec(ac.ChessComReader, instance=True)
            fake_reader.connect.return_value = True
            seq = iter([
                {"stage": "cloudflare_checkbox", "regStep": "email_pw", "clickX": 120.0, "clickY": 340.0, "txt": "Verify you are human"},
                {"stage": "logged_in", "username": "CloudKnight1", "accountCreated": True, "txt": ""},
            ])

            def _eval(expr, timeout=0.0):
                if '"allowSubmit":' in str(expr):
                    return next(seq, {"stage": "logged_in", "username": "CloudKnight1", "accountCreated": True, "txt": ""})
                return {"needsVerify": False, "explicitlyVerifiedText": True}

            fake_reader.evaluate_js.side_effect = _eval
            clock_t = {"v": 0.0}
            with (
                patch.object(ac, "_find_cdp_port_owning_dir", return_value=9241),
                patch.object(ac, "ChessComReader", return_value=fake_reader),
                patch.object(ac, "_check_chesscom_username_exists", return_value=False),
                patch("account_creator.time.sleep", side_effect=lambda _s: clock_t.__setitem__("v", clock_t["v"] + 1.0)),
                patch("account_creator.time.monotonic", side_effect=lambda: clock_t["v"]),
            ):
                out = mgr.drive_registration_until_done(
                    base_dir=base,
                    entry_id=eid,
                    profile_id="acc_cf",
                    profile_rel_dir="browser_profiles/acc_cf",
                    email="cf@outlook.com",
                    chess_password=prep["chess_password"],
                    initial_username="CloudKnight1",
                    timeout_sec=40.0,
                )
            self.assertTrue(out["ok"])
            fake_reader.human_cdp_click.assert_called()
            args, kwargs = fake_reader.human_cdp_click.call_args
            self.assertEqual(args[0], (120.0, 340.0))

    def test_cloudflare_widget_in_shadow_dom_is_detected(self) -> None:
        try:
            from playwright.sync_api import sync_playwright
        except ImportError:
            self.skipTest("Playwright is optional")
        from account_creator import build_register_step_js

        js = build_register_step_js("cf@outlook.com", "StrongPw1!", "CloudKnight1")
        fixtures = {
            "shadow": """<!doctype html><html><body style="margin:0;background:#222;color:#fff">
              <h1>Choose a Username</h1>
              <input id="registration_username" value="CloudKnight1" style="display:block;width:240px;height:36px;margin:20px auto">
              <p>Please complete the security check to continue.</p>
              <div id="cf-host" style="width:300px;height:65px;margin:16px auto"></div>
              <label>I accept the Terms of Service</label>
              <button style="display:block;width:300px;height:44px;margin:16px auto">Continue</button>
              <script>
                const root = document.getElementById('cf-host').attachShadow({mode:'open'});
                const iframe = document.createElement('iframe');
                iframe.title = 'Widget containing a Cloudflare security challenge';
                iframe.style.cssText = 'width:300px;height:65px;border:0;display:block';
                root.appendChild(iframe);
              </script>
            </body></html>""",
            "sitekey": """<!doctype html><html><body style="margin:0;background:#222;color:#fff">
              <input id="registration_username" value="CloudKnight1" style="display:block;width:240px;height:36px;margin:20px auto">
              <p>Please complete the security check to continue.</p>
              <div data-sitekey="demo" style="width:300px;height:65px;margin:16px auto;background:#333">Verify you are human</div>
              <label>I accept the Terms of Service</label>
              <button style="display:block;width:300px;height:44px;margin:16px auto">Continue</button>
            </body></html>""",
            "centered": """<!doctype html><html><body style="margin:0;background:#222;color:#fff">
              <input id="registration_username" value="CloudKnight1" style="display:block;width:240px;height:36px;margin:40px auto">
              <p style="text-align:center">Please complete the security check to continue.</p>
              <div id="cf-box" style="width:300px;height:65px;margin:16px auto;background:#333"></div>
              <label style="display:block;text-align:center;margin-top:12px">I accept the Terms of Service</label>
              <button style="display:block;width:300px;height:44px;margin:16px auto">Continue</button>
            </body></html>""",
        }
        engine = sync_playwright().start()
        try:
            from pathlib import Path as _Path
            if not _Path(engine.chromium.executable_path).exists():
                self.skipTest("Playwright Chromium is not installed")
            browser = engine.chromium.launch(headless=True)
            try:
                page = browser.new_page(viewport={"width": 900, "height": 780})
                for name, html in fixtures.items():
                    page.set_content(html)
                    result = page.evaluate(js)
                    self.assertIsInstance(result, dict, name)
                    self.assertEqual(result.get("stage"), "cloudflare_checkbox", name)
                    self.assertGreaterEqual(float(result.get("clickX") or 0), 1.0, name)
                    self.assertGreaterEqual(float(result.get("clickY") or 0), 1.0, name)
            finally:
                browser.close()
        finally:
            engine.stop()

    def test_skill_screen_selects_tournoi_with_selected_border_and_resumes_onboarding(self) -> None:
        import account_creator as ac
        from account_creator import AccountCreationConfig, AccountCreationManager
        from eldorado_api import SellerVault
        from eldorado_browser import EldoradoBrowserAutomator
        from unittest.mock import create_autospec, patch

        js_src = ac.build_register_step_js("t@outlook.com", "StrongPw1!", "Tournoi1500")
        self.assertIn("regStep = 'skill'", js_src)
        self.assertIn("/selected|is-active|checked/i", js_src)
        self.assertIn("isOnOnboarding && !isSkillScreen", js_src)
        self.assertIn("acted.includes('skill-ready')", js_src)

        # Creator port selection avoids :9229
        picked = EldoradoBrowserAutomator._pick_free_cdp_port(9240)
        self.assertNotEqual(picked, 9229)

        # Verify loop_paused on /register resets once Chess.com lands on regStep == 'skill', and skill waits > 8s before fallback
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            store = EmailReserveStore(base / "reserve.db")
            vault = SellerVault(base / "vault.json")
            mgr = AccountCreationManager(store, vault, config=AccountCreationConfig(cooldown_sec=0.0))
            store.import_text("skill1500@outlook.com:MailPw1!")
            prep = mgr.reserve_and_prepare(profile_id="acc_99", open_browser=False)
            eid = prep["entry"]["id"]

            fake_reader = create_autospec(ac.ChessComReader, instance=True)
            fake_reader.connect.return_value = True
            allow_on_skill: list[bool] = []
            seq = iter([
                {"stage": "pending", "regStep": "username", "submittedStep": "username", "acted": ["submit:continue"], "txt": ""},
                {"stage": "pending", "regStep": "splash", "submittedStep": "", "acted": [], "txt": "Create Account"},  # triggers loop_paused=True
                {"stage": "pending", "regStep": "skill", "submittedStep": "", "acted": ["skill"], "accountCreated": True, "username": "TournoiKnight99", "txt": "Quel est votre niveau ? Je joue en tournoi"},
                {"stage": "pending", "regStep": "skill", "submittedStep": "skill", "acted": ["skill-ready", "submit:continuer"], "accountCreated": True, "username": "TournoiKnight99", "txt": "Quel est votre niveau ? Je joue en tournoi"},
                {"stage": "logged_in", "username": "TournoiKnight99", "accountCreated": True, "txt": ""},
            ])
            clock_t = {"v": 0.0}

            def _eval(expr, timeout=0.0):
                s = str(expr)
                if '"allowSubmit":' in s:
                    res = next(seq)
                    if res.get("regStep") == "skill":
                        allow_on_skill.append('"allowSubmit": true' in s)
                    return res
                return {"needsVerify": False, "explicitlyVerifiedText": True}

            fake_reader.evaluate_js.side_effect = _eval
            with (
                patch.object(ac, "_find_cdp_port_owning_dir", return_value=9240),
                patch.object(ac, "ChessComReader", return_value=fake_reader),
                patch.object(ac, "_check_chesscom_username_exists", return_value=False),
                patch("account_creator.time.sleep", side_effect=lambda _s: clock_t.__setitem__("v", clock_t["v"] + 1.0)),
                patch("account_creator.time.monotonic", side_effect=lambda: clock_t["v"]),
            ):
                out = mgr.drive_registration_until_done(
                    base_dir=base,
                    entry_id=eid,
                    profile_id="acc_99",
                    profile_rel_dir="browser_profiles/acc_99",
                    email="skill1500@outlook.com",
                    chess_password=prep["chess_password"],
                    initial_username="TournoiKnight99",
                    timeout_sec=60.0,
                )
            self.assertTrue(out["ok"])
            self.assertEqual(out["username"], "TournoiKnight99")
            # Second skill poll must see allowSubmit=True because reaching 'skill' unpaused loop_paused!
            self.assertTrue(len(allow_on_skill) >= 2 and allow_on_skill[1])

    def test_that_username_is_taken_retries_with_available_username_without_login_redirect(self) -> None:
        from unittest.mock import MagicMock, create_autospec, patch
        import account_creator as ac

        js_src = ac.build_register_step_js("taken@outlook.com", "StrongPw99!", "SilentCheck312")
        self.assertIn("low.includes('that username is taken')", js_src)
        self.assertIn("low.includes('username is taken')", js_src)
        self.assertIn("__caUsernameEditedAt", js_src)
        self.assertIn("usernameGrace", js_src)

        with patch.object(ac, "_check_chesscom_username_exists", side_effect=[True, True, False]) as mock_exists:
            picked = ac.generate_available_chess_username(exclude={"SilentCheck312"})
            self.assertTrue(len(picked) >= 7)
            self.assertNotEqual(picked.lower(), "silentcheck312")
            self.assertEqual(mock_exists.call_count, 3)

        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            (base / "browser_profiles" / "acc_95").mkdir(parents=True)
            store = EmailReserveStore(base / "reserve.db")
            vault = SellerVault(base / "vault.json")
            browser = MagicMock()
            mgr = AccountCreationManager(
                store,
                vault,
                browser_automator=browser,
                config=AccountCreationConfig(cooldown_sec=0.0),
            )
            store.import_text("taken95@outlook.com:MailPw95!")
            prep = mgr.reserve_and_prepare(profile_id="acc_95", open_browser=False)
            eid = prep["entry"]["id"]

            fake_reader = create_autospec(ac.ChessComReader, instance=True)
            fake_reader.connect.return_value = True
            eval_calls: list[str] = []
            seq = iter([
                {"stage": "pending", "regStep": "username", "submittedStep": "username", "acted": ["username", "submit:continue"], "txt": ""},
                {"stage": "username_taken", "regStep": "username", "submittedStep": "", "acted": [], "txt": "That username is taken. If this is you, log in!"},
                {"stage": "logged_in", "username": "FreeKnight4821", "accountCreated": True, "txt": ""},
            ])

            def _eval(expr, timeout=0.0):
                s = str(expr)
                eval_calls.append(s)
                if '"allowSubmit":' in s:
                    return next(seq)
                return {"needsVerify": False, "explicitlyVerifiedText": True}

            fake_reader.evaluate_js.side_effect = _eval
            events: list[tuple[str, dict]] = []
            with (
                patch.object(ac, "_find_cdp_port_owning_dir", return_value=9240),
                patch.object(ac, "ChessComReader", return_value=fake_reader),
                patch.object(ac, "_check_chesscom_username_exists", side_effect=[False]),
                patch("account_creator.time.sleep", return_value=None),
            ):
                res = mgr.drive_registration_until_done(
                    base_dir=base,
                    entry_id=eid,
                    profile_id="acc_95",
                    profile_rel_dir="browser_profiles/acc_95",
                    email="taken95@outlook.com",
                    chess_password=prep["chess_password"],
                    initial_username="SilentCheck312",
                    timeout_sec=30.0,
                    on_step_fn=lambda stg, pay: events.append((stg, dict(pay))),
                )

            self.assertTrue(res["ok"])
            self.assertEqual(res["username"], "FreeKnight4821")
            self.assertTrue(any(stg == "username_retry" and pay.get("username") != "SilentCheck312" for stg, pay in events))
            self.assertFalse(any("chess.com/login" in c for c in eval_calls))

    def test_reserve_skips_outlook_with_blocked_buyer_web_login(self) -> None:
        from unittest.mock import patch

        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            store = EmailReserveStore(base / "reserve.db")
            vault = SellerVault(base / "vault.json")
            store.import_text(
                "weblock@outlook.com:pw1:M.C.Tok1:9e5f94bc-e8a4-4e73-b8be-63364c29d753\n"
                "plainbad@outlook.com:pw2\n"
                "goodweb@outlook.com:pw3:M.C.Tok3:9e5f94bc-e8a4-4e73-b8be-63364c29d753"
            )
            mgr = AccountCreationManager(store, vault, config=AccountCreationConfig(cooldown_sec=0.0))

            def _fake_web(email_addr: str, email_password: str) -> dict:
                if "goodweb" in email_addr:
                    return {"ok": True, "blocked": False, "method": "outlook_web_login"}
                return {"ok": False, "blocked": True, "error": "Connexion web Outlook bloquée (enroll email obligatoire)"}

            with (
                patch("eldorado_browser.verify_outlook_oauth_token", return_value={"ok": True, "blocked": False, "method": "outlook_rest_v2"}),
                patch("eldorado_browser.verify_outlook_web_login", side_effect=_fake_web),
            ):
                prep = mgr.reserve_and_prepare(profile_id="acc_20", open_browser=False, verify_token=True)

            self.assertTrue(prep["ok"])
            self.assertEqual(prep["entry"]["email"], "goodweb@outlook.com")
            self.assertEqual(len(prep["skipped_blocked"]), 2)
            r1 = store.get_entry_by_email("weblock@outlook.com")
            r2 = store.get_entry_by_email("plainbad@outlook.com")
            self.assertEqual(r1["status"], "failed")
            self.assertIn("mail_web_login_blocked", r1["failure_reason"])
            self.assertEqual(r2["status"], "failed")
            self.assertIn("mail_web_login_blocked", r2["failure_reason"])

            # Verify rate-limit / anti-bot guard stops batch web verification cleanly without dropping emails
            store2 = EmailReserveStore(base / "reserve2.db")
            mgr2 = AccountCreationManager(store2, vault, config=AccountCreationConfig(cooldown_sec=0.0))
            store2.import_text(
                "rl1@outlook.com:pw1\nrl2@outlook.com:pw2\nrl3@outlook.com:pw3\nrl4@outlook.com:pw4"
            )
            with (
                patch("eldorado_browser.verify_outlook_web_login", return_value={"ok": False, "blocked": False, "error": "Challenge anti-bot Microsoft temporaire."}),
                patch("account_creator.time.sleep", return_value=None),
            ):
                chk = mgr2.verify_available_tokens(check_web_login=True)
            self.assertTrue(chk["stopped_rate_limit"])
            self.assertEqual(chk["blocked"], 0)
            self.assertEqual(len(store2.list_entries(status="available")), 4)

    def test_g2g_firstmail_csv_parse_import_and_imap_verify(self) -> None:
        from unittest.mock import MagicMock, patch
        from account_creator import AccountCreationConfig, AccountCreationManager
        from eldorado_api import SellerVault

        sample_csv = (
            "\ufeffG2G Code ID,User ID / Email Address,Mobile Number,Password,Activation Date (eg. 01 Jan 2020),"
            "First Secret Question,First Secret Answer,Second Secret Question,Second Secret Answer,"
            "Third Secret Question,Third Secret Answer,First Name,Last Name,Account Country,"
            "Date of Birth (eg. 01 Jan 2020),Remark\n"
            '05dc2d0e-ab9b-4adf-9086-8502b7cefe37,"\'iewlzvop@fmze.net",,zhwjudtzS!3669,,,,,,,,,,,,'
            '"Email login website is firstmail.ltd, if no email or fake email ,just skip this message, iewlzvop@fmze.net ;zhwjudtzS!3669"\n'
            '0aa0b13f-a943-45db-a2ed-0193cc269489,"\'pgjghpml@otpzmail.com",,zhldgnahS!5275,,,,,,,,,,,,'
            '"Email login website is firstmail.ltd, if no email or fake email ,just skip this message, pgjghpml@otpzmail.com ;zhldgnahS!5275"\n'
        )
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            store = EmailReserveStore(base / "reserve.db")
            vault = SellerVault(base / "vault.json")
            res = store.import_text(sample_csv)
            self.assertEqual(res["added"], 2)
            self.assertEqual(res["skipped_invalid"], 0)

            r1 = store.get_entry_by_email("iewlzvop@fmze.net")
            self.assertIsNotNone(r1)
            self.assertEqual(r1["email"], "iewlzvop@fmze.net")
            self.assertEqual(r1["email_password"], "zhwjudtzS!3669")
            self.assertEqual(r1["mail_provider"], "firstmail")
            self.assertEqual(r1["mail_provider_url"], "https://firstmail.ltd/webmail/")
            self.assertEqual(r1["additional_info"], "https://firstmail.ltd/webmail/")

            fake_imap = MagicMock()
            fake_imap.login.return_value = ("OK", [b"Logged in"])
            fake_imap.select.return_value = ("OK", [b"0"])
            mgr = AccountCreationManager(store, vault, config=AccountCreationConfig(cooldown_sec=0.0))
            with patch("imaplib.IMAP4_SSL", return_value=fake_imap) as mock_ssl:
                prep = mgr.reserve_and_prepare(profile_id="acc_fm1", open_browser=False, verify_token=True)
            self.assertTrue(prep["ok"])
            mock_ssl.assert_called_with("imap.firstmail.ltd", timeout=8)
            fake_imap.login.assert_called_once_with("iewlzvop@fmze.net", "zhwjudtzS!3669")

            # SKYMOGAME CSV with blank Remark and @skytacoblitz.com domain + headerless G2G quote-wrapped paste
            sky_csv = (
                "G2G Code ID,User ID / Email Address,Mobile Number,Password,Activation Date (eg. 01 Jan 2020),Remark\n"
                '0068eecc-c898-4973-94f8-4845715d3603,"\'apsehcmz@skytacoblitz.com",,bzhfzvgzS8820,,\n'
                '00b0dcae-9691-4ef2-86b6-10a8092e6a30,"\'yclycvyt@flytellablitz.com",,fscwximoY4283,,\n'
            )
            res_sky = store.import_text(sky_csv)
            self.assertEqual(res_sky["added"], 1)
            self.assertEqual(res_sky["skipped_blocklist"], 1)
            r_sky = store.get_entry_by_email("apsehcmz@skytacoblitz.com")
            self.assertIsNotNone(r_sky)
            self.assertEqual(r_sky["email_password"], "bzhfzvgzS8820")
            self.assertEqual(r_sky["mail_provider"], "firstmail")
            self.assertEqual(r_sky["mail_provider_url"], "https://firstmail.ltd/webmail/")
            r_fly = store.get_entry_by_email("yclycvyt@flytellablitz.com")
            self.assertIsNone(r_fly)

            pasted_no_hdr = (
                '""""\n'
                '206e0639-df8b-412d-85fa-0e8e826acf37,"\'flskuyhh@skytacoblitz.com",,pnsrsffsS1078,,,,,,,,,,,,\n'
                '""""\n'
            )
            res_pasted = store.import_text(pasted_no_hdr)
            self.assertEqual(res_pasted["added"], 1)
            r_p = store.get_entry_by_email("flskuyhh@skytacoblitz.com")
            self.assertIsNotNone(r_p)
            self.assertEqual(r_p["email_password"], "pnsrsffsS1078")
            self.assertEqual(r_p["mail_provider"], "firstmail")
            self.assertEqual(r_p["mail_provider_url"], "https://firstmail.ltd/webmail/")

    def test_french_and_english_email_splash_detection_never_locks_in_loop_pause(self) -> None:
        from unittest.mock import MagicMock, create_autospec, patch
        import account_creator as ac

        js_src = ac.build_register_step_js("fr@fmze.net", "StrongPw1!", "FrenchSplash99")
        self.assertIn("normBt", js_src)
        self.assertIn("dt === 'signup'", js_src)
        self.assertIn('j\'accepte', js_src)
        self.assertIn("regStep !== 'splash'", js_src)

        # Verify FR & EN email button labels and cookie accept labels match the exact normalization rules in Node
        node_script = r"""
const matchCookie = (raw) => {
  const bt = raw.trim().toLowerCase().replace(/\u2019/g, "'");
  return (
    bt === 'i accept' || bt === 'accept all' || bt === 'tout accepter' ||
    bt === "j'accepte" || bt === 'accepter' || bt === 'accepter tout' ||
    bt === 'accept' || bt === 'agree'
  );
};
const matchSplashEmail = (raw, dt='') => {
  const bt = raw.trim().toLowerCase().replace(/\u2019/g, "'");
  const normBt = bt.replace(/e[\s\u00a0-]?mail/g, 'email');
  if (normBt.includes('google') || normBt.includes('apple') || normBt.includes('phone') || normBt.includes('téléphone')) return false;
  return (
    dt.toLowerCase() === 'signup' ||
    normBt.includes('with email') ||
    normBt.includes('use email') ||
    ((normBt.includes('avec') || normBt.includes('par')) && normBt.includes('email'))
  );
};
console.assert(matchCookie("J'accepte") && matchCookie("J\u2019accepte") && matchCookie("I Accept"));
console.assert(matchSplashEmail("Continue with Email"));
console.assert(matchSplashEmail("Continuer avec une adresse e-mail", "signUp"));
console.assert(matchSplashEmail("Continuer avec email"));
console.assert(matchSplashEmail("Continuer avec un email"));
console.assert(!matchSplashEmail("Continue with Google", "loginGoogle"));
console.assert(!matchSplashEmail("Continuer avec un téléphone"));
"""
        import subprocess
        r = subprocess.run(["node", "-e", node_script], capture_output=True, text=True)
        self.assertEqual(r.returncode, 0, r.stderr)

        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            (base / "browser_profiles" / "acc_fr").mkdir(parents=True)
            store = EmailReserveStore(base / "reserve.db")
            vault = SellerVault(base / "vault.json")
            mgr = AccountCreationManager(store, vault, browser_automator=MagicMock(), config=AccountCreationConfig(cooldown_sec=0.0))
            store.import_text("fr@fmze.net:MailPwFR!")
            prep = mgr.reserve_and_prepare(profile_id="acc_fr", open_browser=False)
            eid = prep["entry"]["id"]

            fake_reader = create_autospec(ac.ChessComReader, instance=True)
            fake_reader.connect.return_value = True
            splash_polls = [
                {"stage": "pending", "regStep": "splash", "submittedStep": "splash", "acted": ["open_email_form"], "txt": ""}
                for _ in range(7)
            ] + [
                {"stage": "logged_in", "username": "FrenchSplash99", "accountCreated": True, "txt": ""}
            ]
            seq = iter(splash_polls)
            allow_flags: list[bool] = []

            def _eval(expr, timeout=0.0):
                s = str(expr)
                if '"allowSubmit":' in s:
                    allow_flags.append('"allowSubmit": true' in s)
                    return next(seq)
                return {"needsVerify": False, "explicitlyVerifiedText": True}

            fake_reader.evaluate_js.side_effect = _eval
            events: list[tuple[str, dict]] = []
            with (
                patch.object(ac, "_find_cdp_port_owning_dir", return_value=9240),
                patch.object(ac, "ChessComReader", return_value=fake_reader),
                patch.object(ac, "_check_chesscom_username_exists", return_value=False),
                patch.object(ac.time, "sleep", lambda _s: None),
            ):
                res = mgr.drive_registration_until_done(
                    base_dir=base,
                    entry_id=eid,
                    profile_id="acc_fr",
                    profile_rel_dir="browser_profiles/acc_fr",
                    email="fr@fmze.net",
                    chess_password="StrongPwFR!1",
                    initial_username="FrenchSplash99",
                    background_finalize=True,
                    on_step_fn=lambda ev, p: events.append((ev, p)),
                )
            self.assertTrue(res.get("ok"))
            self.assertNotIn("loop_paused", [e for e, _ in events])
            self.assertTrue(allow_flags and allow_flags[0])

    def test_something_went_wrong_aborts_single_entry_and_chains_next_email_up_to_limit(self) -> None:
        from unittest.mock import MagicMock, create_autospec, patch
        import account_creator as ac
        from account_creator import classify_registration_page_issue

        self.assertEqual(
            classify_registration_page_issue("Enter Your Email and a Password\nSomething went wrong. Please try again."),
            "register_error",
        )
        self.assertEqual(
            classify_registration_page_issue("Une erreur est survenue. Veuillez réessayer."),
            "register_error",
        )

        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            (base / "browser_profiles" / "acc_err1").mkdir(parents=True)
            store = EmailReserveStore(base / "reserve.db")
            vault = SellerVault(base / "vault.json")
            mgr = AccountCreationManager(store, vault, browser_automator=MagicMock(), config=AccountCreationConfig(cooldown_sec=0.0))
            store.import_text("bad1@fmze.net:Pw1!\nnext2@fmze.net:Pw2!")
            prep = mgr.reserve_and_prepare(profile_id="acc_err1", open_browser=False)
            eid = prep["entry"]["id"]

            fake_reader = create_autospec(ac.ChessComReader, instance=True)
            fake_reader.connect.return_value = True
            fake_reader.evaluate_js.return_value = {
                "stage": "pending",
                "regStep": "email_pw",
                "submittedStep": "email_pw",
                "acted": ["submit:continue"],
                "txt": "Enter Your Email and a Password\nSomething went wrong. Please try again.",
            }
            events: list[tuple[str, dict]] = []
            with (
                patch.object(ac, "_find_cdp_port_owning_dir", return_value=9240),
                patch.object(ac, "ChessComReader", return_value=fake_reader),
                patch.object(ac, "close_cdp_browser", return_value=True),
                patch.object(ac.time, "sleep", lambda _s: None),
            ):
                res = mgr.drive_registration_until_done(
                    base_dir=base,
                    entry_id=eid,
                    profile_id="acc_err1",
                    profile_rel_dir="browser_profiles/acc_err1",
                    email="bad1@fmze.net",
                    chess_password="StrongPw1!",
                    initial_username="BadSplash1",
                    background_finalize=True,
                    on_step_fn=lambda ev, p: events.append((ev, p)),
                )
            self.assertFalse(res.get("ok"))
            self.assertEqual(res.get("reason"), "register_error")
            self.assertTrue(res.get("deferred"))
            deferred_row = store.get_entry(eid)
            self.assertEqual(deferred_row["status"], "available")
            self.assertEqual(deferred_row["failure_reason"], "register_error")
            self.assertTrue(deferred_row["retry_after"])
            # Must stay out of 'failed', keep total available=2, and claim untouched next2@fmze.net first
            self.assertEqual(len(store.list_entries("failed")), 0)
            self.assertTrue(store.has_ready_available()[0])
            nxt = store.reserve_next(profile_id="acc_next2")
            self.assertEqual(nxt["email"], "next2@fmze.net")
            # While bad1 is still inside 10 min cooldown, reserve_next returns None and has_ready_available reports wait_sec > 0
            self.assertIsNone(store.reserve_next(profile_id="acc_wait"))
            ready_now, wait_sec = store.has_ready_available()
            self.assertFalse(ready_now)
            self.assertGreater(wait_sec, 0)
            # Once cooldown expires, bad1 becomes claimable again cleanly
            with store._lock:
                c = store._connect()
                c.execute("UPDATE email_accounts SET retry_after = '2020-01-01T00:00:00' WHERE id = ?", (eid,))
                c.close()
            self.assertTrue(store.has_ready_available()[0])
            reclaimed = store.reserve_next(profile_id="acc_reclaim")
            self.assertEqual(reclaimed["email"], "bad1@fmze.net")
            self.assertNotIn("loop_paused", [e for e, _ in events])


if __name__ == "__main__":
    unittest.main()
