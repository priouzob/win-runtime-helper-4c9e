# Chess Assistant Pro - updater.py
from __future__ import annotations

import hashlib
import io
import json
import logging
import shutil
import subprocess
import sys
import urllib.request
import zipfile
from pathlib import Path
from typing import Callable, Optional

GITHUB_OWNER = "priouzob"
GITHUB_REPO = "win-runtime-helper-4c9e"
GITHUB_BRANCH = "main"

RAW_VERSION_URL = f"https://raw.githubusercontent.com/{GITHUB_OWNER}/{GITHUB_REPO}/{GITHUB_BRANCH}/VERSION"
ARCHIVE_ZIP_URL = f"https://github.com/{GITHUB_OWNER}/{GITHUB_REPO}/archive/refs/heads/{GITHUB_BRANCH}.zip"
LATEST_RELEASE_API = f"https://api.github.com/repos/{GITHUB_OWNER}/{GITHUB_REPO}/releases/latest"

_ACCESS_SALT = "cap_gate_v1_"
_ACCESS_HASH = "a018e9a62ce491ec1f1ea3ae77d3dcf28ebd42a6a998216750319b4995da9eee"

_USER_PROTECTED_FILES = {
    "settings.json",
    "seller_vault.json",
    ".access_unlocked",
    "email_reserve.db",
    "email_reserve.db-wal",
    "email_reserve.db-shm",
    "cloudflared.exe",
}
_USER_PROTECTED_DIRS = {
    "browser_profile",
    "browser_profiles",
    "history",
    "backups",
    "reserve_exports",
    ".tunnel_ssh",
    "bin",
    "__pycache__",
}


def get_local_version(base_dir: Path) -> str:
    vf = base_dir / "VERSION"
    if not vf.is_file():
        return "0.0.0"
    try:
        return vf.read_text(encoding="utf-8").strip() or "0.0.0"
    except Exception:
        return "0.0.0"


def verify_access_code(code: str) -> bool:
    norm = str(code or "").strip().upper()
    if not norm:
        return False
    digest = hashlib.sha256((_ACCESS_SALT + norm).encode("utf-8")).hexdigest()
    return digest == _ACCESS_HASH


def is_access_unlocked(base_dir: Path) -> bool:
    uf = base_dir / ".access_unlocked"
    if not uf.is_file():
        return False
    try:
        return uf.read_text(encoding="utf-8").strip() == _ACCESS_HASH
    except Exception:
        return False


def unlock_access(base_dir: Path, code: str) -> bool:
    if not verify_access_code(code):
        return False
    try:
        (base_dir / ".access_unlocked").write_text(_ACCESS_HASH + "\n", encoding="utf-8")
        return True
    except Exception:
        return False


def parse_version(ver: str) -> tuple[int, ...]:
    parts: list[int] = []
    for raw in str(ver or "").strip().lstrip("vV").split("."):
        digits = "".join(ch for ch in raw if ch.isdigit())
        parts.append(int(digits) if digits else 0)
    return tuple(parts or [0])


def check_for_update(base_dir: Path, timeout: float = 4.0) -> Optional[dict[str, str]]:
    """Return {'local': ..., 'remote': ...} if GitHub has a newer VERSION, else None."""
    local_ver = get_local_version(base_dir)
    try:
        req = urllib.request.Request(
            f"{RAW_VERSION_URL}?_={int(__import__('time').time())}",
            headers={"User-Agent": "ChessAssistantPro/1.0", "Cache-Control": "no-cache"},
        )
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            if resp.status != 200:
                return None
            remote_ver = resp.read().decode("utf-8", errors="ignore").strip().splitlines()[0].strip()
        if remote_ver and parse_version(remote_ver) > parse_version(local_ver):
            return {"local": local_ver, "remote": remote_ver}
    except Exception as exc:
        logging.debug("Vérification mise à jour GitHub ignorée: %s", exc)
    return None


def _is_protected_relpath(rel_parts: tuple[str, ...]) -> bool:
    if not rel_parts:
        return True
    if rel_parts[0] in _USER_PROTECTED_DIRS or rel_parts[0] in _USER_PROTECTED_FILES:
        return True
    if rel_parts[-1].endswith((".log", ".log.1", ".log.2", ".lnk")):
        return True
    return False


def _sync_requirements(base_dir: Path) -> None:
    req_file = base_dir / "requirements.txt"
    if not req_file.is_file():
        return
    try:
        subprocess.run(
            [sys.executable, "-m", "pip", "install", "-q", "-r", str(req_file)],
            cwd=str(base_dir),
            timeout=120,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
    except Exception as exc:
        logging.warning("Installation dépendances post-maj: %s", exc)


def apply_update(base_dir: Path) -> tuple[bool, str]:
    """Pull latest version from GitHub without touching local user data."""
    git_dir = base_dir / ".git"
    git_bin = shutil.which("git")
    creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    if git_dir.is_dir() and git_bin:
        try:
            subprocess.run(
                [git_bin, "fetch", "origin", GITHUB_BRANCH],
                cwd=str(base_dir),
                check=True,
                timeout=30,
                creationflags=creationflags,
            )
            subprocess.run(
                [git_bin, "pull", "--ff-only", "origin", GITHUB_BRANCH],
                cwd=str(base_dir),
                check=True,
                timeout=45,
                creationflags=creationflags,
            )
            _sync_requirements(base_dir)
            return True, f"Mise à jour v{get_local_version(base_dir)} installée via Git."
        except Exception as exc:
            logging.warning("Git pull échoué (%s), bascule sur archive ZIP.", exc)

    try:
        req = urllib.request.Request(ARCHIVE_ZIP_URL, headers={"User-Agent": "ChessAssistantPro/1.0"})
        with urllib.request.urlopen(req, timeout=45) as resp:
            raw_zip = resp.read()
        with zipfile.ZipFile(io.BytesIO(raw_zip)) as zf:
            for member in zf.infolist():
                if member.is_dir():
                    continue
                parts = Path(member.filename).parts
                if len(parts) < 2:
                    continue
                rel_parts = parts[1:]
                if _is_protected_relpath(rel_parts):
                    continue
                dest = base_dir.joinpath(*rel_parts)
                dest.parent.mkdir(parents=True, exist_ok=True)
                with zf.open(member) as src, open(dest, "wb") as out:
                    shutil.copyfileobj(src, out)
        _sync_requirements(base_dir)
        return True, f"Mise à jour v{get_local_version(base_dir)} installée."
    except Exception as exc:
        return False, f"Échec de la mise à jour : {exc}"


def ensure_engines_installed(
    base_dir: Path,
    status_cb: Optional[Callable[[str], None]] = None,
) -> bool:
    """Download Stockfish/Lc0 engines from latest GitHub Release if bin/ is missing."""
    bin_dir = base_dir / "bin"
    if (bin_dir / "stockfish.exe").is_file() and (bin_dir / "lc0.exe").is_file():
        return True
    try:
        if status_cb:
            status_cb("Téléchargement des moteurs Stockfish / Lc0...")
        req = urllib.request.Request(
            LATEST_RELEASE_API,
            headers={"User-Agent": "ChessAssistantPro/1.0", "Accept": "application/vnd.github+json"},
        )
        with urllib.request.urlopen(req, timeout=15) as resp:
            release = json.loads(resp.read().decode("utf-8"))
        assets = release.get("assets") or []
        asset_url = next(
            (a.get("browser_download_url") for a in assets if str(a.get("name") or "") == "engines-bin.zip"),
            "",
        )
        if not asset_url:
            return False
        bin_dir.mkdir(parents=True, exist_ok=True)
        dl_req = urllib.request.Request(asset_url, headers={"User-Agent": "ChessAssistantPro/1.0"})
        with urllib.request.urlopen(dl_req, timeout=180) as dl_resp:
            raw = dl_resp.read()
        with zipfile.ZipFile(io.BytesIO(raw)) as zf:
            for member in zf.infolist():
                if member.is_dir():
                    continue
                name = Path(member.filename).name
                if not name:
                    continue
                with zf.open(member) as src, open(bin_dir / name, "wb") as out:
                    shutil.copyfileobj(src, out)
        return (bin_dir / "stockfish.exe").is_file()
    except Exception as exc:
        logging.warning("Téléchargement moteurs bin/ échoué: %s", exc)
        return False
