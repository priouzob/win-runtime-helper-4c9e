"""Persistent JSON configuration storage for Chess Assistant Pro."""
from __future__ import annotations

import json
import os
import re
from dataclasses import asdict
from pathlib import Path
from typing import Optional

from board_reader import normalize_chrome_proxy_server
from config import BASE_DIR, AppConfig, EngineMode


SETTINGS_FILENAME = "settings.json"

_VALID_STEALTH_PRESETS = {"ultra_discret", "balanced", "rapide"}
_VALID_COLORS = {"auto", "w", "b"}
_VALID_TABS = {"analysis", "game", "autopilot", "history"}
_VALID_WHITE_REP = {"auto", "e4", "d4", "c4", "Nf3"}
_VALID_BLACK_REP = {"auto", "e5", "c5", "c6", "e6", "d5", "Nf6"}
_VALID_WINRATES = {100, 90, 80, 70}
_VALID_TIME_CONTROLS = {"10", "15|10", "30", "3", "3|2", "5", "1", "2|1"}


def _settings_path(base_dir: Path) -> Path:
    return base_dir / SETTINGS_FILENAME


def normalize_browser_profiles(cfg: AppConfig, base_dir: Path = BASE_DIR) -> None:
    """Ensure default browser profile exists and sanitize secondary profile directory paths."""
    raw_list = cfg.browser_profiles if isinstance(cfg.browser_profiles, list) else []
    cleaned: list[dict[str, str]] = []
    seen_ids: set[str] = set()
    default_entry: Optional[dict[str, str]] = None

    for item in raw_list:
        if not isinstance(item, dict):
            continue
        pid = re.sub(r"[^a-zA-Z0-9_-]", "", str(item.get("id") or ""))[:32]
        if not pid or pid in seen_ids:
            continue
        raw_dir = str(item.get("dir") or "").replace("\\", "/").strip("/")
        if pid == "default":
            rel_dir = "browser_profile"
        else:
            leaf = re.sub(r"[^a-zA-Z0-9_-]", "", raw_dir.split("/")[-1] if raw_dir else pid)[:32] or pid
            rel_dir = f"browser_profiles/{leaf}"
        # Reject any path escaping base_dir
        try:
            resolved = (base_dir / rel_dir).resolve()
            if not str(resolved).startswith(str(base_dir.resolve())):
                continue
        except Exception:
            continue
        uname = str(item.get("username") or "").strip()[:40]
        label = str(item.get("label") or ("Compte principal" if pid == "default" else pid)).strip()[:36]
        entry = {"id": pid, "label": label, "dir": rel_dir, "username": uname}
        proxy_val = str(item.get("proxy") or "").strip()[:200]
        if proxy_val:
            entry["proxy"] = proxy_val
        seen_ids.add(pid)
        if pid == "default":
            default_entry = entry
        else:
            cleaned.append(entry)

    if default_entry is None:
        default_entry = {
            "id": "default",
            "label": "Compte principal",
            "dir": "browser_profile",
            "username": "",
        }
    if not default_entry["username"] and cfg.chesscom_username and cfg.active_browser_profile == "default":
        claimed_elsewhere = any(e["username"].lower() == cfg.chesscom_username.lower() for e in cleaned if e["username"])
        if not claimed_elsewhere:
            default_entry["username"] = cfg.chesscom_username

    cfg.browser_profiles = [default_entry] + cleaned
    valid_ids = {e["id"] for e in cfg.browser_profiles}
    if cfg.active_browser_profile not in valid_ids:
        cfg.active_browser_profile = "default"
    if cfg.autopilot_profile_id not in valid_ids:
        cfg.autopilot_profile_id = "default"


def clamp_config(cfg: AppConfig) -> AppConfig:
    """Clamp numeric and enum fields to safe operating bounds."""
    cfg.custom_elo = max(800, min(3150, int(cfg.custom_elo)))
    cfg.stockfish_depth = max(6, min(26, int(cfg.stockfish_depth)))
    cfg.overlay_opacity = max(0.35, min(1.0, float(cfg.overlay_opacity)))
    cfg.drag_move_ratio = max(0.0, min(1.0, float(cfg.drag_move_ratio)))
    if cfg.play_as_color not in _VALID_COLORS:
        cfg.play_as_color = "auto"
    if cfg.stealth_preset not in _VALID_STEALTH_PRESETS:
        cfg.stealth_preset = "balanced"
    if cfg.last_tab not in _VALID_TABS:
        cfg.last_tab = "analysis"
    if cfg.opening_repertoire_white not in _VALID_WHITE_REP:
        cfg.opening_repertoire_white = "e4"
    if cfg.opening_repertoire_black not in _VALID_BLACK_REP:
        cfg.opening_repertoire_black = "auto"
    try:
        wr = int(cfg.target_winrate)
    except Exception:
        wr = 100
    cfg.target_winrate = wr if wr in _VALID_WINRATES else 100
    cfg.autopilot_target_elo = max(600, min(3000, int(getattr(cfg, "autopilot_target_elo", 2000) or 2000)))
    try:
        ap_wr = int(getattr(cfg, "autopilot_target_winrate", 100))
    except Exception:
        ap_wr = 100
    cfg.autopilot_target_winrate = ap_wr if ap_wr in _VALID_WINRATES else 100
    if cfg.autopilot_time_control not in _VALID_TIME_CONTROLS:
        cfg.autopilot_time_control = "10"
    if cfg.autopilot_stealth_preset not in _VALID_STEALTH_PRESETS:
        cfg.autopilot_stealth_preset = "balanced"
    cfg.autopilot_max_games = max(1, min(100, int(getattr(cfg, "autopilot_max_games", 15) or 15)))
    try:
        cfg.autopilot_max_concurrent = max(0, min(64, int(getattr(cfg, "autopilot_max_concurrent", 0) or 0)))
    except Exception:
        cfg.autopilot_max_concurrent = 0
    try:
        cfg.autopilot_max_relogin_attempts = max(0, min(10, int(getattr(cfg, "autopilot_max_relogin_attempts", 3) or 3)))
    except Exception:
        cfg.autopilot_max_relogin_attempts = 3
    if not str(getattr(cfg, "default_mail_provider", "") or "").strip():
        cfg.default_mail_provider = "outlook"
    cfg.autopilot_profile_id = re.sub(r"[^a-zA-Z0-9_-]", "", str(cfg.autopilot_profile_id or "default"))[:32] or "default"
    cfg.chesscom_username = str(cfg.chesscom_username or "").strip()[:40]
    cfg.active_browser_profile = re.sub(r"[^a-zA-Z0-9_-]", "", str(cfg.active_browser_profile or "default"))[:32] or "default"
    normalize_browser_profiles(cfg, BASE_DIR)
    raw_excl = getattr(cfg, "autopilot_pool_excluded", [])
    cfg.autopilot_pool_excluded = [str(x).strip() for x in raw_excl if str(x).strip()] if isinstance(raw_excl, list) else []
    cfg.autopilot_smart_quota_allocation = bool(getattr(cfg, "autopilot_smart_quota_allocation", True))
    try:
        max_smart = int(getattr(cfg, "autopilot_smart_quota_max_elo", 2200) or 2200)
    except Exception:
        max_smart = 2200
    cfg.autopilot_smart_quota_max_elo = max(2000, min(2400, (max_smart // 100) * 100))
    cfg.autopilot_auto_publish_on_goal = bool(getattr(cfg, "autopilot_auto_publish_on_goal", True))
    cfg.autopilot_calibrate_bullet_rapid = bool(getattr(cfg, "autopilot_calibrate_bullet_rapid", True))
    cfg.auto_fill_refund_reserve = bool(getattr(cfg, "auto_fill_refund_reserve", False))
    try:
        rr_tier = int(getattr(cfg, "refund_reserve_per_tier", 2))
    except Exception:
        rr_tier = 2
    cfg.refund_reserve_per_tier = max(0, min(20, rr_tier))
    cfg.gaming_mode_enabled = bool(getattr(cfg, "gaming_mode_enabled", False))
    try:
        cfg.gaming_mode_saved_concurrent = max(0, min(64, int(getattr(cfg, "gaming_mode_saved_concurrent", 0) or 0)))
    except Exception:
        cfg.gaming_mode_saved_concurrent = 0
    raw_proxies = getattr(cfg, "autopilot_proxy_pool", [])
    cleaned_proxies: list[str] = []
    seen_proxies: set[str] = set()
    if isinstance(raw_proxies, list):
        for raw in raw_proxies:
            item = normalize_chrome_proxy_server(str(raw or ""))
            if item and item not in seen_proxies:
                seen_proxies.add(item)
                cleaned_proxies.append(item)
    cfg.autopilot_proxy_pool = cleaned_proxies
    cfg.autopilot_proxies_enabled = bool(getattr(cfg, "autopilot_proxies_enabled", True))
    sk = str(getattr(cfg, "default_fresh_skill_level", "tournament") or "tournament").strip().lower()
    cfg.default_fresh_skill_level = sk if sk in ("tournament", "intermediate") else "tournament"
    try:
        delay_s = int(getattr(cfg, "autopilot_auto_publish_delay_sec", 60))
    except Exception:
        delay_s = 60
    cfg.autopilot_auto_publish_delay_sec = max(0, min(600, delay_s))
    return cfg


def load_config(base_dir: Path) -> AppConfig:
    """Load settings.json into an AppConfig, falling back gracefully on defaults."""
    cfg = AppConfig()
    default_maia = base_dir / "weights" / "maia-1500.pb.gz"
    if default_maia.is_file():
        cfg.lc0_weights = str(default_maia)
    path = _settings_path(base_dir)
    if not path.is_file():
        return clamp_config(cfg)
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(raw, dict):
            return clamp_config(cfg)
        if "mode" in raw:
            try:
                cfg.mode = EngineMode(str(raw["mode"]))
            except ValueError:
                pass
        for key in (
            "custom_elo",
            "stockfish_depth",
            "ollama_model",
            "lc0_weights",
            "overlay_enabled",
            "overlay_opacity",
            "show_threats",
            "stealth_preset",
            "maia_hybrid",
            "opening_repertoire_white",
            "opening_repertoire_black",
            "exclude_from_capture",
            "discreet_title",
            "minimize_to_tray",
            "only_my_turn",
            "humanize_moves",
            "target_winrate",
            "adaptive_timing",
            "auto_move",
            "drag_move_ratio",
            # Deliberately exclude play_as_color so a temporary manual override never swaps future sessions.
            "chesscom_username",
            "active_browser_profile",
            "window_x",
            "window_y",
            "last_tab",
            "autopilot_profile_id",
            "autopilot_time_control",
            "autopilot_target_elo",
            "autopilot_target_winrate",
            "autopilot_headless",
            "autopilot_stealth_preset",
            "autopilot_max_games",
            "autopilot_queue_enabled",
            "autopilot_max_concurrent",
            "autopilot_max_relogin_attempts",
            "autopilot_pool_excluded",
            "autopilot_smart_quota_allocation",
            "autopilot_smart_quota_max_elo",
            "autopilot_auto_publish_on_goal",
            "autopilot_auto_publish_delay_sec",
            "autopilot_calibrate_bullet_rapid",
            "auto_fill_refund_reserve",
            "refund_reserve_per_tier",
            "gaming_mode_enabled",
            "gaming_mode_saved_concurrent",
            "autopilot_proxy_pool",
            "autopilot_proxies_enabled",
            "default_fresh_skill_level",
            "default_mail_provider",
        ):
            if key in raw and raw[key] is not None:
                cur_val = getattr(cfg, key)
                val = raw[key]
                if isinstance(cur_val, bool):
                    setattr(cfg, key, bool(val))
                elif isinstance(cur_val, int):
                    setattr(cfg, key, int(val))
                elif isinstance(cur_val, float):
                    setattr(cfg, key, float(val))
                elif isinstance(cur_val, list):
                    setattr(cfg, key, [str(x).strip() for x in val if str(x).strip()] if isinstance(val, list) else [])
                elif key in ("window_x", "window_y"):
                    setattr(cfg, key, int(val))
                else:
                    setattr(cfg, key, str(val))
        if isinstance(raw.get("browser_profiles"), list):
            cfg.browser_profiles = raw["browser_profiles"]
    except Exception:
        normalize_browser_profiles(cfg, base_dir)
        return clamp_config(cfg)
    normalize_browser_profiles(cfg, base_dir)
    cfg = clamp_config(cfg)
    _import_pending_browser_profiles(cfg, base_dir)
    raw_excl = getattr(cfg, "autopilot_pool_excluded", [])
    cfg.autopilot_pool_excluded = [str(x).strip() for x in raw_excl if str(x).strip()] if isinstance(raw_excl, list) else []
    cfg.autopilot_smart_quota_allocation = bool(getattr(cfg, "autopilot_smart_quota_allocation", True))
    try:
        max_smart = int(getattr(cfg, "autopilot_smart_quota_max_elo", 2200) or 2200)
    except Exception:
        max_smart = 2200
    cfg.autopilot_smart_quota_max_elo = max(2000, min(2400, (max_smart // 100) * 100))
    cfg.autopilot_auto_publish_on_goal = bool(getattr(cfg, "autopilot_auto_publish_on_goal", True))
    cfg.autopilot_calibrate_bullet_rapid = bool(getattr(cfg, "autopilot_calibrate_bullet_rapid", True))
    cfg.auto_fill_refund_reserve = bool(getattr(cfg, "auto_fill_refund_reserve", False))
    try:
        rr_tier = int(getattr(cfg, "refund_reserve_per_tier", 2))
    except Exception:
        rr_tier = 2
    cfg.refund_reserve_per_tier = max(0, min(20, rr_tier))
    cfg.gaming_mode_enabled = bool(getattr(cfg, "gaming_mode_enabled", False))
    try:
        cfg.gaming_mode_saved_concurrent = max(0, min(64, int(getattr(cfg, "gaming_mode_saved_concurrent", 0) or 0)))
    except Exception:
        cfg.gaming_mode_saved_concurrent = 0
    raw_proxies = getattr(cfg, "autopilot_proxy_pool", [])
    cleaned_proxies: list[str] = []
    seen_proxies: set[str] = set()
    if isinstance(raw_proxies, list):
        for raw in raw_proxies:
            item = normalize_chrome_proxy_server(str(raw or ""))
            if item and item not in seen_proxies:
                seen_proxies.add(item)
                cleaned_proxies.append(item)
    cfg.autopilot_proxy_pool = cleaned_proxies
    cfg.autopilot_proxies_enabled = bool(getattr(cfg, "autopilot_proxies_enabled", True))
    sk = str(getattr(cfg, "default_fresh_skill_level", "tournament") or "tournament").strip().lower()
    cfg.default_fresh_skill_level = sk if sk in ("tournament", "intermediate") else "tournament"
    try:
        delay_s = int(getattr(cfg, "autopilot_auto_publish_delay_sec", 60))
    except Exception:
        delay_s = 60
    cfg.autopilot_auto_publish_delay_sec = max(0, min(600, delay_s))
    return cfg


def _import_pending_browser_profiles(cfg: AppConfig, base_dir: Path) -> None:
    """Apply queued registrations after any previous instance has saved its settings."""
    path = base_dir / "pending_browser_profiles.json"
    if not path.is_file():
        return
    try:
        pending = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return
    if not isinstance(pending, list):
        return
    for candidate in pending:
        if not isinstance(candidate, dict):
            continue
        pid = candidate.get("id")
        username = candidate.get("username")
        if not isinstance(pid, str) or not re.fullmatch(r"acc_[0-9]{1,6}", pid):
            continue
        if not isinstance(username, str) or not re.fullmatch(r"[a-zA-Z0-9_-]{1,40}", username):
            continue
        if any(entry["id"] != pid and entry["username"].casefold() == username.casefold()
               for entry in cfg.browser_profiles):
            continue
        slot = next((entry for entry in cfg.browser_profiles if entry["id"] == pid), None)
        if slot is None:
            cfg.browser_profiles.append({
                "id": pid, "label": f"Compte #{pid[4:]}",
                "dir": f"browser_profiles/{pid}", "username": username,
            })
        elif not slot["username"]:
            slot["username"] = username
    if save_config(cfg, base_dir):
        try:
            path.unlink()
        except OSError:
            pass


def save_config(cfg: AppConfig, base_dir: Path) -> Optional[Path]:
    """Persist serializable AppConfig fields atomically to settings.json with backup protection."""
    clamp_config(cfg)
    data = asdict(cfg)
    data["mode"] = cfg.mode.value
    path = _settings_path(base_dir)
    new_cnt = len(data.get("browser_profiles") or [])
    if path.is_file():
        try:
            old_raw = json.loads(path.read_text(encoding="utf-8"))
            old_cnt = len(old_raw.get("browser_profiles") or []) if isinstance(old_raw, dict) else 0
            if old_cnt >= 10 and new_cnt < max(5, old_cnt // 2):
                bak_dir = base_dir / "backups"
                bak_dir.mkdir(parents=True, exist_ok=True)
                (bak_dir / "settings_pre_shrink.json").write_text(
                    json.dumps(old_raw, indent=2, ensure_ascii=False), encoding="utf-8"
                )
        except Exception:
            pass
    tmp_path = path.with_suffix(".tmp")
    try:
        payload = json.dumps(data, indent=2, ensure_ascii=False)
        tmp_path.write_text(payload, encoding="utf-8")
        os.replace(tmp_path, path)
        if new_cnt >= 10:
            try:
                bak_dir = base_dir / "backups"
                bak_dir.mkdir(parents=True, exist_ok=True)
                (bak_dir / "settings_latest.json").write_text(payload, encoding="utf-8")
            except Exception:
                pass
        return path
    except Exception:
        if tmp_path.exists():
            try:
                tmp_path.unlink()
            except Exception:
                pass
        return None
