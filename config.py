# Chess Assistant Pro - config.py
from __future__ import annotations

import os
import subprocess
from dataclasses import dataclass, field
from enum import Enum
from pathlib import Path
from typing import Optional

BASE_DIR = Path(__file__).resolve().parent
BIN_DIR = BASE_DIR / "bin"
WEIGHTS_DIR = BASE_DIR / "weights"

DEFAULT_STOCKFISH_PATH = BIN_DIR / "stockfish.exe"
DEFAULT_LC0_PATH = BIN_DIR / "lc0.exe"
REFUND_RESERVE_PER_TIER: int = 2


class EngineMode(str, Enum):
    STOCKFISH_MAX = "stockfish_max"
    STOCKFISH_API = "stockfish_api"
    ELO_1500 = "elo_1500"
    ELO_2000 = "elo_2000"
    ELO_CUSTOM = "elo_custom"
    LLM_LOCAL = "llm_local"


@dataclass
class GPUInfo:
    name: str = "Non détecté"
    vram_mb: int = 0
    driver: str = ""
    available: bool = False


@dataclass
class AppConfig:
    mode: EngineMode = EngineMode.ELO_1500
    custom_elo: int = 1800
    stockfish_depth: int = 16
    stockfish_movetime_ms: int = 380
    threads: int = max(2, (os.cpu_count() or 4) // 2)
    hash_mb: int = 256
    multipv: int = 3
    use_api_fallback: bool = True

    # Local LLM / Neural GPU settings
    ollama_url: str = "http://localhost:11434"
    ollama_model: str = "qwen2.5:7b-instruct-q4_K_M"
    lc0_weights: str = ""

    # Anti-detection & stealth settings
    overlay_enabled: bool = True
    overlay_opacity: float = 0.90
    show_threats: bool = True
    stealth_preset: str = "balanced"  # "ultra_discret", "balanced", "rapide"
    maia_hybrid: bool = True
    opening_repertoire_white: str = "e4"  # "auto", "e4", "d4", "c4", "Nf3"
    opening_repertoire_black: str = "auto"  # "auto", "e5", "c5", "c6", "e6", "d5", "Nf6"
    exclude_from_capture: bool = True
    discreet_title: bool = False
    minimize_to_tray: bool = False
    only_my_turn: bool = False
    humanize_moves: bool = True
    target_winrate: int = 100  # 100, 90, 80, 70
    result_based_strength: bool = False  # Internal: calibrate independently of account rating.
    adaptive_timing: bool = True
    auto_move: bool = False
    auto_move_jitter_px: int = 8
    drag_move_ratio: float = 0.25
    play_as_color: str = "auto"  # "auto", "w", "b"
    chesscom_username: str = ""
    active_browser_profile: str = "default"
    browser_profiles: list[dict[str, str]] = field(default_factory=list)
    cdp_url: str = "http://127.0.0.1:9229"
    window_x: Optional[int] = None
    window_y: Optional[int] = None
    last_tab: str = "analysis"

    # Autonomous grind / Autopilot settings
    autopilot_profile_id: str = "default"
    autopilot_time_control: str = "3|2"  # "10", "15|10", "30", "3", "3|2", "5", "1", "2|1"
    autopilot_target_elo: int = 2000
    autopilot_target_winrate: int = 100
    autopilot_headless: bool = True
    autopilot_stealth_preset: str = "balanced"
    autopilot_max_games: int = 15
    autopilot_queue_enabled: bool = False
    autopilot_max_concurrent: int = int(os.environ.get("MAX_CONCURRENT_ACCOUNTS", "0") or 0)  # 0 = illimité
    autopilot_max_relogin_attempts: int = int(os.environ.get("MAX_RELOGIN_ATTEMPTS", "3") or 3)
    autopilot_pool_excluded: list[str] = field(default_factory=list)
    autopilot_smart_quota_allocation: bool = True
    autopilot_smart_quota_max_elo: int = 2200
    autopilot_auto_publish_on_goal: bool = True
    autopilot_auto_publish_delay_sec: int = 60
    autopilot_g2g_reserve_enabled: bool = True
    autopilot_g2g_reserve_pct: int = 20
    autopilot_g2g_split_since: str = "2026-12-29T06:56:00"
    autopilot_calibrate_bullet_rapid: bool = True
    autopilot_sell_on_opening_loss: bool = True
    auto_fill_refund_reserve: bool = False
    refund_reserve_per_tier: int = int(os.environ.get("REFUND_RESERVE_PER_TIER", str(REFUND_RESERVE_PER_TIER)) or REFUND_RESERVE_PER_TIER)
    gaming_mode_enabled: bool = False
    gaming_mode_saved_concurrent: int = 0
    autopilot_proxy_pool: list[str] = field(default_factory=list)
    autopilot_proxies_enabled: bool = True
    default_fresh_skill_level: str = "tournament"
    default_mail_provider: str = "outlook"


def detect_nvidia_gpu() -> GPUInfo:
    """Query local NVIDIA GPU via nvidia-smi without popping a console window."""
    try:
        creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        out = subprocess.check_output(
            [
                "nvidia-smi",
                "--query-gpu=name,memory.total,driver_version",
                "--format=csv,noheader,nounits",
            ],
            stderr=subprocess.DEVNULL,
            text=True,
            timeout=3,
            creationflags=creationflags,
        ).strip()
        if not out:
            return GPUInfo()
        line = out.splitlines()[0]
        parts = [p.strip() for p in line.split(",")]
        return GPUInfo(
            name=parts[0],
            vram_mb=int(float(parts[1])) if len(parts) > 1 else 0,
            driver=parts[2] if len(parts) > 2 else "",
            available=True,
        )
    except Exception:
        return GPUInfo()


def estimate_gpu_chess_elo(gpu: GPUInfo) -> list[dict[str, str]]:
    """Return realistic local model & Elo estimates calibrated to detected VRAM."""
    vram = gpu.vram_mb
    if not gpu.available or vram <= 0:
        return [
            {
                "backend": "CPU Stockfish",
                "model": "Stockfish 17 (CPU)",
                "vram": "0 Mo",
                "elo": "~3500+ ELO",
                "notes": "Optimal sur CPU sans GPU requis.",
            }
        ]

    profiles = [
        {
            "backend": "Lc0 + Maia (GPU)",
            "model": "maia-1500 / maia-1900 (.pb.gz, nodes=1)",
            "vram": "< 500 Mo",
            "elo": "1100 – 1900 ELO (style humain)",
            "notes": "Recommandé anti-ban : imite de vrais joueurs humains.",
        },
        {
            "backend": "Lc0 Standard (GPU)",
            "model": "Leela T1-256x10 / BT4",
            "vram": "~1.8 – 2.8 Go",
            "elo": "~3000 – 3250 ELO",
            "notes": "Très fluide sur 6 Go VRAM (plusieurs milliers de nps).",
        },
    ]

    if vram >= 5500:
        profiles.append(
            {
                "backend": "LLM Local (Ollama)",
                "model": "qwen2.5:7b-instruct-q4_K_M / llama3.1:8b-q4_0",
                "vram": "~4.7 Go",
                "elo": "~850 – 1150 ELO",
                "notes": "Tient en VRAM 6 Go (GTX 1660 Super), jeu créatif mais faiblesses tactiques.",
            }
        )
    elif vram >= 3500:
        profiles.append(
            {
                "backend": "LLM Local (Ollama)",
                "model": "qwen2.5:3b-instruct-q4_K_M",
                "vram": "~2.2 Go",
                "elo": "~650 – 900 ELO",
                "notes": "Adapté aux GPU 4 Go.",
            }
        )
    return profiles
