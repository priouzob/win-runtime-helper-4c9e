import csv
import io
import json
import tempfile
import unittest
import urllib.error
import urllib.request
import zipfile
from pathlib import Path

from eldorado_api import SellerVault
from g2g_browser import (
    G2G_BULK_CSV_DEFAULT_HEADERS,
    export_g2g_bulk_csvs,
    mark_g2g_batch_listed,
    parse_g2g_csv_headers,
)
from sale_server import LocalSaleServer


class G2GBulkCsvTests(unittest.TestCase):
    def _seed_vault(self, tmp: Path) -> tuple[SellerVault, list[dict]]:
        vault = SellerVault(tmp / "vault.json")
        vault.update_g2g({
            "tier_offers": {
                "fresh_800": "G1000000000800AA",
                "fresh_1500": "G1000000001500BB",
            }
        })
        profiles = []
        # 5 valid Fresh 800 reserved for G2G
        for i in range(1, 6):
            pid = f"acc_80{i}"
            profiles.append({"id": pid, "username": f"FreshEight{i}"})
            vault.save_account(pid, {
                "username": f"FreshEight{i}",
                "chess_login": f"eight{i}@example.org",
                "chess_email": f"eight{i}@example.org",
                "chess_password": f"PwChess8_{i}",
                "mail_password": f"PwMail8_{i}",
                "fresh_account": True,
                "initial_elo": 800,
                "g2g_reserved": True,
                "g2g_status": "ready",
                "g2g_tier": "fresh_800",
            })
        # 5 valid Fresh 1500 reserved for G2G
        for i in range(1, 6):
            pid = f"acc_150{i}"
            profiles.append({"id": pid, "username": f"FreshFifteen{i}"})
            vault.save_account(pid, {
                "username": f"FreshFifteen{i}",
                "chess_login": f"fifteen{i}@example.org",
                "chess_email": f"fifteen{i}@example.org",
                "chess_password": f"PwChess15_{i}",
                "mail_password": f"PwMail15_{i}",
                "fresh_account": True,
                "initial_elo": 1500,
                "g2g_reserved": True,
                "g2g_status": "ready",
                "g2g_tier": "fresh_1500",
            })
        # Excluded accounts: banned, Eldorado listed, duplicate email, missing password
        vault.save_account("acc_ban", {
            "username": "BanUser", "chess_email": "ban@example.org", "chess_password": "p", "mail_password": "mp",
            "banned": True, "g2g_reserved": True, "g2g_status": "ready", "g2g_tier": "fresh_800",
        })
        vault.save_account("acc_el", {
            "username": "ElUser", "chess_email": "el@example.org", "chess_password": "p", "mail_password": "mp",
            "status": "listed", "g2g_reserved": True, "g2g_status": "ready", "g2g_tier": "fresh_1500",
        })
        vault.save_account("acc_dup", {
            "username": "DupUser", "chess_login": "eight1@example.org", "chess_email": "eight1@example.org",
            "chess_password": "p", "mail_password": "mp", "g2g_reserved": True, "g2g_status": "ready", "g2g_tier": "fresh_800",
        })
        vault.save_account("acc_nopw", {
            "username": "NoPwUser", "chess_email": "nopw@example.org", "chess_password": "", "mail_password": "mp",
            "g2g_reserved": True, "g2g_status": "ready", "g2g_tier": "fresh_800",
        })
        return vault, profiles

    def test_parse_g2g_csv_headers_handles_delimiters_and_bom(self):
        self.assertEqual(parse_g2g_csv_headers("\ufeffAccount ID;Password;Account Email;Email Password"), ["Account ID", "Password", "Account Email", "Email Password"])
        self.assertEqual(parse_g2g_csv_headers("Account ID\tPassword\tAccount Email\tEmail Password"), ["Account ID", "Password", "Account Email", "Email Password"])
        self.assertEqual(parse_g2g_csv_headers(""), list(G2G_BULK_CSV_DEFAULT_HEADERS))

    def test_export_splits_by_tier_and_chunk_size_and_deduplicates(self):
        with tempfile.TemporaryDirectory() as tmp_s:
            tmp = Path(tmp_s)
            vault, profiles = self._seed_vault(tmp)

            # 1 file per tier
            res = export_g2g_bulk_csvs(vault, profiles, {}, tmp, scope="reserved", chunk_size=0)
            self.assertTrue(res["ok"])
            self.assertEqual(res["total_exported"], 10)
            self.assertEqual(res["counts_by_tier"]["fresh_800"], 5)
            self.assertEqual(res["counts_by_tier"]["fresh_1500"], 5)
            self.assertEqual(len(res["files"]), 2)
            f800 = next(f for f in res["files"] if f["tier"] == "fresh_800")
            f1500 = next(f for f in res["files"] if f["tier"] == "fresh_1500")
            self.assertEqual(f800["upload_url"], "https://www.g2g.com/offers/G1000000000800AA/stock/upload")
            self.assertEqual(f1500["upload_url"], "https://www.g2g.com/offers/G1000000001500BB/stock/upload")

            # Verify UTF-8 without BOM & exact rows
            raw_csv = (Path(res["folder"]) / f800["filename"]).read_bytes()
            self.assertFalse(raw_csv.startswith(b"\xef\xbb\xbf"))
            rows = list(csv.reader(io.StringIO(raw_csv.decode("utf-8"))))
            self.assertEqual(rows[0], list(G2G_BULK_CSV_DEFAULT_HEADERS))
            self.assertEqual(len(rows), 6)  # header + 5 accounts
            self.assertEqual(rows[1][0], "eight1@example.org")

            # Verify SUMMARY.txt leaks NO passwords
            summary = (Path(res["folder"]) / "SUMMARY.txt").read_text(encoding="utf-8")
            self.assertNotIn("PwChess", summary)
            self.assertNotIn("PwMail", summary)

            # Split chunk_size=3 -> 2 parts per tier (3 + 2) = 4 files
            res_chunk = export_g2g_bulk_csvs(vault, profiles, {}, tmp, scope="reserved", chunk_size=3)
            self.assertEqual(len(res_chunk["files"]), 4)
            self.assertEqual(sorted(f["count"] for f in res_chunk["files"]), [2, 2, 3, 3])

            # Mark fresh_800 batch as listed -> skips banned/Eldorado, locks out future export
            mk = mark_g2g_batch_listed(vault, f800["profile_ids"] + ["acc_ban", "acc_el"], offer_id="G1000000000800AA")
            self.assertEqual(mk["marked"], 5)
            self.assertEqual(len(mk["skipped"]), 2)
            # Re-export reserved -> only the 5 fresh_1500 remain!
            res_after = export_g2g_bulk_csvs(vault, profiles, {}, tmp, scope="reserved", chunk_size=0)
            self.assertEqual(res_after["total_exported"], 5)
            self.assertEqual(res_after["counts_by_tier"]["fresh_800"], 0)
            self.assertEqual(res_after["counts_by_tier"]["fresh_1500"], 5)

    def test_sale_server_bulk_endpoints_and_path_traversal_guard(self):
        with tempfile.TemporaryDirectory() as tmp_s:
            tmp = Path(tmp_s)
            vault, profiles = self._seed_vault(tmp)
            srv = LocalSaleServer(lambda: profiles, lambda: {}, base_dir=tmp)
            srv.vault = vault
            url = srv.start()
            base_url = url.split("?", 1)[0].rstrip("/")
            tok = srv._token
            try:
                req = urllib.request.Request(
                    f"{base_url}/api/g2g/bulk/export?token={tok}",
                    data=json.dumps({"scope": "reserved", "chunk_size": 5}).encode("utf-8"),
                    headers={"Content-Type": "application/json", "X-Sale-Token": tok},
                    method="POST",
                )
                with urllib.request.urlopen(req, timeout=5) as resp:
                    exp = json.loads(resp.read().decode("utf-8"))
                self.assertTrue(exp["ok"])
                self.assertEqual(exp["total_exported"], 10)
                bid = exp["batch_id"]
                fname = exp["files"][0]["filename"]

                # Download single CSV
                with urllib.request.urlopen(f"{base_url}/api/g2g/bulk/download?batch={bid}&file={fname}&token={tok}", timeout=5) as resp:
                    self.assertEqual(resp.status, 200)
                    self.assertIn(b"Account ID,Password,Account Email", resp.read())

                # Download ALL.zip
                with urllib.request.urlopen(f"{base_url}/api/g2g/bulk/download?batch={bid}&file=ALL.zip&token={tok}", timeout=5) as resp:
                    zbytes = resp.read()
                with zipfile.ZipFile(io.BytesIO(zbytes)) as zf:
                    self.assertEqual(len([n for n in zf.namelist() if n.endswith(".csv")]), 2)
                    self.assertIn("SUMMARY.txt", zf.namelist())

                # Path traversal must fail with 404
                with self.assertRaises(urllib.error.HTTPError) as ctx:
                    urllib.request.urlopen(f"{base_url}/api/g2g/bulk/download?batch={bid}&file=../../vault.json&token={tok}", timeout=5)
                self.assertEqual(ctx.exception.code, 404)
            finally:
                srv.stop()

    def test_creator_skill_queue_supports_50_800_plus_50_1500(self):
        from app import ChessAssistantWindow
        q = ChessAssistantWindow._build_creator_skill_queue({"count_800": 50, "count_1500": 50})
        self.assertEqual(len(q), 100)
        self.assertEqual(q.count("intermediate"), 50)
        self.assertEqual(q.count("tournament"), 50)
        self.assertEqual(q[:4], ["tournament", "intermediate", "tournament", "intermediate"])


if __name__ == "__main__":
    unittest.main()
