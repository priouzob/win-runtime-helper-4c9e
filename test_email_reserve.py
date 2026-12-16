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
            store = EmailReserveStore(base / "reserve.db")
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
        self.assertEqual(classify_registration_page_issue("Please verify you are human (hCaptcha)"), "captcha_required")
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


if __name__ == "__main__":
    unittest.main()
