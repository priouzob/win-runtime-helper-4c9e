# Chess Assistant Pro - reserve_cli.py
"""CLI interface for EmailReserveStore and Eldorado delivery export."""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from account_creator import AccountCreationManager, collect_vault_used_emails, sync_vault_into_reserve
from config import BASE_DIR
from eldorado_seller import SellerVault
from email_reserve import DEFAULT_RESERVE_DB, EmailReserveStore


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="reserve_cli", description="Gestionnaire de réserve e-mails & export Eldorado")
    p.add_argument("--db", default=str(DEFAULT_RESERVE_DB), help="Chemin du fichier SQLite")
    p.add_argument("--vault", default=str(BASE_DIR / "seller_vault.json"), help="Chemin du coffre seller_vault.json")
    sub = p.add_subparsers(dest="cmd", required=True)

    imp = sub.add_parser("import", help="Importer des e-mails (email:password, CSV ou JSON)")
    imp.add_argument("--file", help="Chemin d'un fichier texte/CSV/JSON")
    imp.add_argument("--text", help="Contenu direct ligne par ligne")

    sub.add_parser("status", help="Afficher les compteurs et l'état de la réserve")

    ls_p = sub.add_parser("list", help="Lister les entrées de la réserve")
    ls_p.add_argument("--state", default="", help="Filtrer par état (available, in_progress, created, failed, delivered_eldorado)")

    res_p = sub.add_parser("reserve-next", help="Réserver atomiquement le prochain e-mail disponible")
    res_p.add_argument("--profile-id", default="", help="Profil à associer")

    mc_p = sub.add_parser("mark-created", help="Valider la création d'un compte Chess.com")
    mc_p.add_argument("--id", type=int, required=True, help="ID de l'entrée dans la réserve")
    mc_p.add_argument("--username", required=True, help="Pseudo Chess.com créé")
    mc_p.add_argument("--password", default="", help="Mot de passe Chess.com")
    mc_p.add_argument("--profile-id", default="", help="ID profil optionnel")

    mf_p = sub.add_parser("mark-failed", help="Marquer une tentative comme échouée")
    mf_p.add_argument("--id", type=int, required=True)
    mf_p.add_argument("--reason", required=True)

    rd_p = sub.add_parser("ready", help="Lister / exporter les comptes prêts à livrer sur Eldorado")
    rd_p.add_argument("--format", choices=("text", "json", "csv"), default="text")
    rd_p.add_argument("--out", default="", help="Fichier de sortie optionnel")

    dlv_p = sub.add_parser("delivered", help="Marquer un compte comme livré sur Eldorado")
    dlv_p.add_argument("--target", required=True, help="ID numérique ou adresse e-mail")
    dlv_p.add_argument("--order-id", default="", help="ID commande Eldorado optionnel")
    return p


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    store = EmailReserveStore(Path(args.db))
    vault = SellerVault(Path(args.vault))
    mgr = AccountCreationManager(store, vault)

    if args.cmd == "import":
        raw = ""
        if args.file:
            raw = Path(args.file).read_text(encoding="utf-8")
        elif args.text:
            raw = args.text
        else:
            raw = sys.stdin.read()
        sync_vault_into_reserve(store, vault)
        res = store.import_text(raw, existing_used_emails=collect_vault_used_emails(vault))
        print(json.dumps(res, indent=2, ensure_ascii=False))
        return 0

    if args.cmd == "status":
        sync_vault_into_reserve(store, vault)
        print(json.dumps(store.stats(), indent=2, ensure_ascii=False))
        return 0

    if args.cmd == "list":
        print(json.dumps(store.list_entries(status=args.state), indent=2, ensure_ascii=False))
        return 0

    if args.cmd == "reserve-next":
        res = mgr.reserve_and_prepare(profile_id=args.profile_id, open_browser=False)
        print(json.dumps(res, indent=2, ensure_ascii=False))
        return 0 if res.get("ok") else 1

    if args.cmd == "mark-created":
        res = mgr.confirm_created(args.id, args.profile_id, args.username, args.password)
        print(json.dumps(res or {"ok": False}, indent=2, ensure_ascii=False))
        return 0 if res else 1

    if args.cmd == "mark-failed":
        res = mgr.mark_attempt_failed(args.id, args.reason)
        print(json.dumps(res or {"ok": False}, indent=2, ensure_ascii=False))
        return 0 if res else 1

    if args.cmd == "ready":
        out = store.export_eldorado_ready(format_kind=args.format)
        if args.out:
            Path(args.out).write_text(out, encoding="utf-8")
            print(f"Export écrit dans {args.out}")
        else:
            print(out)
        return 0

    if args.cmd == "delivered":
        res = store.mark_delivered_eldorado(args.target, order_id=args.order_id)
        if res and res.get("profile_id"):
            vault.save_account(res["profile_id"], {
                "status": "sold",
                "eldorado_sent_at": res.get("eldorado_sent_at", ""),
                "eldorado_order_id": res.get("eldorado_order_id", ""),
            })
        print(json.dumps(res or {"ok": False}, indent=2, ensure_ascii=False))
        return 0 if res else 1

    return 1


if __name__ == "__main__":
    raise SystemExit(main())
