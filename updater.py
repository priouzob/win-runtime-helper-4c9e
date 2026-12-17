# Chess Assistant Pro - updater.py
from __future__ import annotations

import hashlib
import io
import json
import logging
import os
import shutil
import ssl
import subprocess
import sys
import time
import urllib.request
import zipfile
from pathlib import Path
from typing import Any, Callable, Optional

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


def _load_windows_root_certs_into_context(ctx: ssl.SSLContext) -> int:
    """Load Windows system ROOT & CA certificates (strictly verified) into an SSLContext."""
    if sys.platform != "win32" or not hasattr(ssl, "enum_certificates"):
        return 0
    pem_blocks: list[str] = []
    for store_name in ("ROOT", "CA"):
        try:
            for cert_bytes, encoding_type, _trust in ssl.enum_certificates(store_name):
                if encoding_type == "x509_asn" and cert_bytes:
                    try:
                        pem_blocks.append(ssl.DER_cert_to_PEM_cert(cert_bytes))
                    except Exception:
                        pass
        except Exception:
            pass
    if not pem_blocks:
        return 0
    try:
        ctx.load_verify_locations(cadata="\n".join(pem_blocks))
        return len(pem_blocks)
    except Exception:
        return 0


def _build_ssl_context() -> ssl.SSLContext:
    """
    Build a verified TLS client SSLContext resilient on Windows Python builds where
    ssl.get_default_verify_paths() has cafile=None / capath=None.
    Never disables certificate verification.
    """
    try:
        import truststore  # type: ignore

        return truststore.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    except Exception:
        pass

    cafile: Optional[str] = None
    try:
        import certifi

        cand = certifi.where()
        if cand and Path(cand).is_file():
            cafile = cand
    except Exception:
        cafile = None

    ctx = ssl.create_default_context(cafile=cafile) if cafile else ssl.create_default_context()
    _load_windows_root_certs_into_context(ctx)
    return ctx


def _http_get_bytes(url: str, timeout: float = 20.0, headers: Optional[dict[str, str]] = None) -> bytes:
    """Fetch HTTPS bytes strictly verifying certificates via certifi+Windows stores, requests, or Schannel curl."""
    hdrs = {"User-Agent": "ChessAssistantPro/1.0"}
    if headers:
        hdrs.update(headers)
    ssl_ctx = _build_ssl_context()
    last_exc: Optional[Exception] = None

    try:
        req = urllib.request.Request(url, headers=hdrs)
        with urllib.request.urlopen(req, timeout=timeout, context=ssl_ctx) as resp:
            if getattr(resp, "status", 200) != 200:
                raise RuntimeError(f"HTTP {resp.status}")
            return resp.read()
    except Exception as exc:
        last_exc = exc

    try:
        import requests

        verify_arg: Any = True
        try:
            import certifi

            cand = certifi.where()
            if cand and Path(cand).is_file():
                verify_arg = cand
        except Exception:
            pass
        resp = requests.get(url, headers=hdrs, timeout=timeout, verify=verify_arg)
        resp.raise_for_status()
        return resp.content
    except Exception as exc:
        last_exc = exc

    curl_bin = shutil.which("curl.exe") or shutil.which("curl")
    if curl_bin:
        try:
            cmd = [curl_bin, "-fsSL", "--max-time", str(max(5, int(timeout)))]
            if sys.platform == "win32":
                cmd.append("--ssl-no-revoke")
            for k, v in hdrs.items():
                cmd.extend(["-H", f"{k}: {v}"])
            cmd.append(url)
            proc = subprocess.run(
                cmd,
                capture_output=True,
                timeout=max(8, int(timeout) + 5),
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
            if proc.returncode == 0 and proc.stdout is not None:
                return proc.stdout
            err_msg = (proc.stderr or b"").decode("utf-8", errors="ignore").strip()
            if err_msg:
                last_exc = RuntimeError(f"curl TLS/HTTP failed: {err_msg[:240]}")
        except Exception as exc:
            last_exc = exc

    raise RuntimeError(str(last_exc or "HTTPS request failed"))


def check_for_update(base_dir: Path, timeout: float = 4.0) -> Optional[dict[str, str]]:
    """Return {'local': ..., 'remote': ...} if GitHub has a newer VERSION, else None."""
    local_ver = get_local_version(base_dir)
    try:
        raw = _http_get_bytes(
            f"{RAW_VERSION_URL}?_={int(time.time())}",
            timeout=timeout,
            headers={"Cache-Control": "no-cache"},
        )
        remote_ver = raw.decode("utf-8", errors="ignore").strip().splitlines()[0].strip()
        if remote_ver and parse_version(remote_ver) > parse_version(local_ver):
            return {"local": local_ver, "remote": remote_ver}
    except Exception as exc:
        logging.warning("Vérification mise à jour GitHub ignorée: %s", exc)
    return None


def _is_protected_relpath(rel_parts: tuple[str, ...]) -> bool:
    if not rel_parts:
        return True
    if rel_parts[0] in _USER_PROTECTED_DIRS or rel_parts[0] in _USER_PROTECTED_FILES:
        return True
    if rel_parts[-1].endswith((".log", ".log.1", ".log.2", ".lnk")):
        return True
    return False


def _sync_requirements(base_dir: Path) -> tuple[bool, str]:
    req_file = base_dir / "requirements.txt"
    if not req_file.is_file():
        return True, ""
    try:
        proc = subprocess.run(
            [sys.executable, "-m", "pip", "install", "-q", "-r", str(req_file)],
            cwd=str(base_dir),
            capture_output=True,
            text=True,
            timeout=120,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        if proc.returncode != 0:
            err_txt = (proc.stderr or proc.stdout or f"exit {proc.returncode}").strip()[:300]
            logging.warning("Installation dépendances post-maj échouée: %s", err_txt)
            return False, err_txt
        return True, ""
    except Exception as exc:
        logging.warning("Installation dépendances post-maj: %s", exc)
        return False, str(exc)


def _apply_zip_bytes_atomically(base_dir: Path, raw_zip: bytes) -> None:
    """Extract release ZIP via staging + backup directories and roll back if any file write fails."""
    staging_dir = base_dir / ".update_staging"
    backup_dir = base_dir / ".update_backup"
    shutil.rmtree(staging_dir, ignore_errors=True)
    shutil.rmtree(backup_dir, ignore_errors=True)
    staged_rel_paths: list[Path] = []
    copied_dests: list[Path] = []
    try:
        staging_dir.mkdir(parents=True, exist_ok=True)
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
                stage_dest = staging_dir.joinpath(*rel_parts)
                # Guard against zip-slip path traversal
                if not str(stage_dest.resolve()).startswith(str(staging_dir.resolve())):
                    continue
                stage_dest.parent.mkdir(parents=True, exist_ok=True)
                with zf.open(member) as src, open(stage_dest, "wb") as out:
                    shutil.copyfileobj(src, out)
                staged_rel_paths.append(Path(*rel_parts))

        if not (staging_dir / "VERSION").is_file():
            raise RuntimeError("Archive de mise à jour invalide (VERSION manquante).")

        backup_dir.mkdir(parents=True, exist_ok=True)
        for rel in staged_rel_paths:
            src = staging_dir / rel
            dest = base_dir / rel
            if dest.is_file():
                bkp = backup_dir / rel
                bkp.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(dest, bkp)
            dest.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(src, dest)
            copied_dests.append(dest)
    except Exception:
        # Roll back modified files from backup before propagating error
        for rel in staged_rel_paths:
            bkp = backup_dir / rel
            dest = base_dir / rel
            try:
                if bkp.is_file():
                    dest.parent.mkdir(parents=True, exist_ok=True)
                    shutil.copy2(bkp, dest)
                elif dest in copied_dests and dest.is_file():
                    dest.unlink()
            except Exception:
                pass
        raise
    finally:
        shutil.rmtree(staging_dir, ignore_errors=True)
        shutil.rmtree(backup_dir, ignore_errors=True)


def apply_update(base_dir: Path) -> tuple[bool, str]:
    """Pull latest version from GitHub atomically without touching local user data."""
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
            pip_ok, pip_err = _sync_requirements(base_dir)
            ver = get_local_version(base_dir)
            if not pip_ok:
                return True, f"Mise à jour v{ver} installée via Git (avertissement pip : {pip_err})."
            return True, f"Mise à jour v{ver} installée via Git."
        except Exception as exc:
            logging.warning("Git pull échoué (%s), bascule sur archive ZIP.", exc)

    try:
        raw_zip = _http_get_bytes(ARCHIVE_ZIP_URL, timeout=60.0)
        _apply_zip_bytes_atomically(base_dir, raw_zip)
        pip_ok, pip_err = _sync_requirements(base_dir)
        ver = get_local_version(base_dir)
        if not pip_ok:
            return True, f"Mise à jour v{ver} installée (avertissement pip : {pip_err})."
        return True, f"Mise à jour v{ver} installée."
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
        release_bytes = _http_get_bytes(
            LATEST_RELEASE_API,
            timeout=15.0,
            headers={"Accept": "application/vnd.github+json"},
        )
        release = json.loads(release_bytes.decode("utf-8"))
        assets = release.get("assets") or []
        asset_url = next(
            (a.get("browser_download_url") for a in assets if str(a.get("name") or "") == "engines-bin.zip"),
            "",
        )
        if not asset_url:
            return False
        bin_dir.mkdir(parents=True, exist_ok=True)
        raw = _http_get_bytes(asset_url, timeout=180.0)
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
