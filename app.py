# Chess Assistant Pro - app.py
from __future__ import annotations

import concurrent.futures
import copy
import ctypes
import ctypes.wintypes
import json
import logging
from logging.handlers import RotatingFileHandler
import os
import queue
import random
import re
import shutil
import socket
import subprocess
import sys
import threading
import time
import webbrowser
from pathlib import Path
from typing import Any, Callable, Optional

import chess
from PySide6.QtCore import QObject, QTimer, QUrl, Qt, Signal, Slot
from PySide6.QtGui import QAction, QColor, QIcon
from PySide6.QtWebChannel import QWebChannel
from PySide6.QtWebEngineWidgets import QWebEngineView
from PySide6.QtWidgets import QApplication, QFileDialog, QInputDialog, QLineEdit, QMainWindow, QMenu, QMessageBox, QSystemTrayIcon

from autopilot import AUTOPILOT_CDP_PORT, TIME_CONTROL_META, AutopilotState, AutopilotWorker, _ExecutionStateGuard
from board_reader import (
    BoardSnapshot,
    ChessComReader,
    _find_cdp_port_owning_dir,
    close_cdp_browser,
    get_running_cdp_user_data_dir,
    persist_chesscom_session_cookies,
    normalize_chrome_proxy_server,
)
from account_creator import (
    classify_registration_page_issue,
    collect_vault_used_emails,
    ensure_chesscom_email_verified,
    generate_available_chess_username,
    generate_chess_username,
    is_valid_chess_username,
    sync_vault_into_reserve,
)
from eldorado_seller import LocalSaleServer
try:
    from eldorado_api import (
        DEFAULT_MARKET_QUOTAS,
        MARKET_ELO_BRACKETS,
        NEAR_NEXT_BRACKET_THRESHOLD,
        compute_market_quotas_snapshot,
        elo_to_bracket_key,
        extract_offer_id_from_response,
        find_near_next_bracket_target,
        format_refund_delivery_block,
        generate_offer_draft,
        normalize_market_quotas,
        pick_smart_quota_target_elo,
        suggest_price_for_elo,
        verify_account_mail_ready,
        verify_account_ranks_ready,
    )
except Exception:  # pragma: no cover - resilient fallback for partial test mocks
    DEFAULT_MARKET_QUOTAS = {"2000": 10, "2100": 10, "2200": 10, "2300": 10, "2400": 10}
    MARKET_ELO_BRACKETS = ()
    NEAR_NEXT_BRACKET_THRESHOLD = 50

    def extract_offer_id_from_response(res=None):  # type: ignore[misc]
        return str((res or {}).get("offer_id") or "")

    def normalize_market_quotas(raw=None):  # type: ignore[misc]
        return dict(DEFAULT_MARKET_QUOTAS)

    def find_near_next_bracket_target(*args, **kwargs):  # type: ignore[misc]
        return None

    def suggest_price_for_elo(elo: int, fresh: bool = False, opening_loss: bool = False) -> float:  # type: ignore[misc]
        return 0.08 if opening_loss else 1.98

    def elo_to_bracket_key(elo: int) -> str:  # type: ignore[misc]
        v = int(elo or 0)
        if v >= 2400:
            return "2400"
        if v >= 2000:
            return str((v // 100) * 100)
        return ""

    def format_refund_delivery_block(item: dict) -> str:  # type: ignore[misc]
        return ""

    def compute_market_quotas_snapshot(*args, **kwargs):  # type: ignore[misc]
        return {
            "quotas": dict(DEFAULT_MARKET_QUOTAS),
            "total_listed": 0,
            "total_listed_all": 0,
            "total_quota": 50,
            "total_ready": 0,
            "total_targeting": 0,
            "under_2000_listed": 0,
            "under_2000_ready": 0,
            "under_2000_accounts": [],
            "brackets": [],
            "stock_brackets": [],
        }

    def pick_smart_quota_target_elo(current_elo: int, quotas_snap=None, assigned_targets=None, base_target_elo: int = 2200):  # type: ignore[misc]
        return max(2000, int(base_target_elo or 2200)), "2200"

    def verify_account_mail_ready(*args, **kwargs):  # type: ignore[misc]
        return {"ok": False, "verified": False, "blocked": False, "method": "none", "message": "Vérification indisponible"}

    def generate_offer_draft(*args, **kwargs):  # type: ignore[misc]
        return {}
from email_reserve import (
    QUEUE_BANNED,
    QUEUE_COOLDOWN,
    QUEUE_FAILED,
    QUEUE_GOAL_REACHED,
    QUEUE_IDLE,
    QUEUE_QUEUED,
    QUEUE_REFUND_DELIVERED,
    QUEUE_REFUND_RESERVE,
    QUEUE_RELOGIN,
    QUEUE_RUNNING,
    STATUS_REFUND_DELIVERED,
    STATUS_REFUND_RESERVE,
)
from remote_stream import RemoteStreamServer
from updater import (
    apply_update,
    check_for_update,
    ensure_engines_installed,
    get_local_version,
    is_access_unlocked,
    unlock_access,
)
from config import (
    BASE_DIR,
    DEFAULT_LC0_PATH,
    DEFAULT_STOCKFISH_PATH,
    EngineMode,
    REFUND_RESERVE_PER_TIER,
    WEIGHTS_DIR,
    detect_nvidia_gpu,
    estimate_gpu_chess_elo,
)
from engines import EngineResult, UnifiedEngineService, apply_process_cpu_profile, install_maia_pack
from game_tracker import (
    GameTracker,
    aggregate_caps_accuracy,
    describe_eval_fr,
    detect_game_phase,
    enrich_badge_with_latest_game,
    explain_move_fr,
    fetch_chesscom_account_badge,
    fetch_chesscom_official_profile,
    material_delta_fr,
)
from overlay import BoardOverlay
from settings_store import load_config, normalize_browser_profiles, save_config
from stealth import compute_human_delay, human_click_xy, human_move_mouse

class _SafeRotatingFileHandler(RotatingFileHandler):
    def doRollover(self) -> None:
        try:
            super().doRollover()
        except PermissionError:
            # Another running instance holds chess_assistant.log open on Windows
            pass


_LOG_HANDLER = _SafeRotatingFileHandler(
    str(BASE_DIR / "chess_assistant.log"),
    maxBytes=512 * 1024,
    backupCount=2,
    encoding="utf-8",
)
logging.basicConfig(
    handlers=[_LOG_HANDLER],
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
)


class WorkerSignals(QObject):
    snapshot_ready = Signal(object, object, object)
    status_msg = Signal(str, str)  # text, kind ("connected" | "scanning" | "error" | "")
    username_detected = Signal(str)
    autopilot_state = Signal(str, dict)
    autopilot_log = Signal(str, str, str)
    autopilot_game_done = Signal(dict)
    remote_stream_info = Signal(dict)
    update_available = Signal(dict)
    update_finished = Signal(bool, str)
    reserve_state = Signal(dict)
    creator_progress = Signal(dict)
    sale_statuses = Signal(dict)
    ban_detected = Signal(str, str)
    profile_username_detected = Signal(str, str)
    auto_launch_profile = Signal(str)
    manual_login_verified = Signal(str, str)


def _read_win32_cpu_times() -> Optional[tuple[int, int, int]]:
    """Return raw Windows (idle, kernel, user) system time ticks, or None outside Windows."""
    if os.name != "nt":
        return None
    try:
        class _FILETIME(ctypes.Structure):
            _fields_ = [("dwLowDateTime", ctypes.c_uint32), ("dwHighDateTime", ctypes.c_uint32)]

        idle, kern, user = _FILETIME(), _FILETIME(), _FILETIME()
        if not ctypes.windll.kernel32.GetSystemTimes(ctypes.byref(idle), ctypes.byref(kern), ctypes.byref(user)):
            return None
        conv = lambda ft: (int(ft.dwHighDateTime) << 32) | int(ft.dwLowDateTime)
        return conv(idle), conv(kern), conv(user)
    except Exception:
        return None


def read_system_resource_usage(prev_times: Optional[tuple[int, int, int]] = None) -> tuple[dict, Optional[tuple[int, int, int]]]:
    """Read live overall PC CPU% (from prev_times delta) and physical RAM usage cleanly via Win32 APIs."""
    cpu_pct: Optional[float] = None
    cur_times = _read_win32_cpu_times()
    if cur_times is not None and prev_times is not None:
        di = max(0, cur_times[0] - prev_times[0])
        dk = max(0, cur_times[1] - prev_times[1])
        du = max(0, cur_times[2] - prev_times[2])
        tot = dk + du
        if tot > 0:
            cpu_pct = round(min(100.0, max(0.0, 100.0 * (tot - di) / tot)), 1)

    ram_pct: Optional[float] = None
    ram_used_gb: Optional[float] = None
    ram_total_gb: Optional[float] = None
    if os.name == "nt":
        try:
            class _MEMORYSTATUSEX(ctypes.Structure):
                _fields_ = [
                    ("dwLength", ctypes.c_uint32),
                    ("dwMemoryLoad", ctypes.c_uint32),
                    ("ullTotalPhys", ctypes.c_uint64),
                    ("ullAvailPhys", ctypes.c_uint64),
                    ("ullTotalPageFile", ctypes.c_uint64),
                    ("ullAvailPageFile", ctypes.c_uint64),
                    ("ullTotalVirtual", ctypes.c_uint64),
                    ("ullAvailVirtual", ctypes.c_uint64),
                    ("ullAvailExtendedVirtual", ctypes.c_uint64),
                ]

            ms = _MEMORYSTATUSEX()
            ms.dwLength = ctypes.sizeof(ms)
            if ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(ms)) and ms.ullTotalPhys > 0:
                tot_b = int(ms.ullTotalPhys)
                used_b = max(0, tot_b - int(ms.ullAvailPhys))
                ram_total_gb = round(tot_b / (1024 ** 3), 2)
                ram_used_gb = round(used_b / (1024 ** 3), 2)
                ram_pct = round(100.0 * used_b / tot_b, 1)
        except Exception:
            pass

    return {
        "cpu_pct": cpu_pct,
        "ram_pct": ram_pct,
        "ram_used_gb": ram_used_gb,
        "ram_total_gb": ram_total_gb,
    }, cur_times


def _build_app_icon() -> QIcon:
    icon = QIcon()
    for icon_name in ("taskbar-icon.ico", "icon.ico", "icon.png"):
        icon_p = BASE_DIR / icon_name
        if icon_p.is_file():
            icon.addFile(str(icon_p))
    return icon


def _apply_win_taskbar_identity(hwnd: int, discreet: bool = False) -> None:
    """Bind AUMID + relaunch command + icon.ico directly on the HWND so Windows taskbar pins Chess Assistant Pro, not generic Python."""
    try:
        import pythoncom
        from win32com.propsys import propsys, pscon

        exe = Path(sys.executable)
        if exe.name.lower() == "python.exe":
            pyw = exe.with_name("pythonw.exe")
            if pyw.is_file():
                exe = pyw
        relaunch_cmd = f'"{exe}" "{BASE_DIR / "app.py"}" --child'
        display_name = "Board Notes" if discreet else "Chess Assistant Pro"
        taskbar_icon = BASE_DIR / "taskbar-icon.ico"
        if not taskbar_icon.is_file():
            taskbar_icon = BASE_DIR / "icon.ico"
        ico_res = f"{taskbar_icon},0"

        store = propsys.SHGetPropertyStoreForWindow(int(hwnd), propsys.IID_IPropertyStore)
        store.SetValue(pscon.PKEY_AppUserModel_ID, propsys.PROPVARIANTType("ChessAssistant.Pro.App", pythoncom.VT_LPWSTR))
        store.SetValue(pscon.PKEY_AppUserModel_RelaunchCommand, propsys.PROPVARIANTType(relaunch_cmd, pythoncom.VT_LPWSTR))
        store.SetValue(pscon.PKEY_AppUserModel_RelaunchDisplayNameResource, propsys.PROPVARIANTType(display_name, pythoncom.VT_LPWSTR))
        store.SetValue(pscon.PKEY_AppUserModel_RelaunchIconResource, propsys.PROPVARIANTType(ico_res, pythoncom.VT_LPWSTR))
        store.Commit()
    except Exception:
        pass


class UIBridge(QObject):
    stateChanged = Signal(str)

    def __init__(self, window: "ChessAssistantWindow") -> None:
        super().__init__()
        self._win = window

    @Slot()
    def request_init(self) -> None:
        self._win.send_init_state()

    @Slot()
    def launch_browser(self) -> None:
        self._win.launch_browser()

    @Slot(str)
    def select_browser_profile(self, profile_id: str) -> None:
        self._win.select_browser_profile(profile_id)

    @Slot(str)
    def launch_browser_profile(self, profile_id: str) -> None:
        self._win.launch_browser_profile(profile_id)

    @Slot()
    def create_browser_profile(self) -> None:
        self._win.create_browser_profile()

    @Slot(str)
    def delete_browser_profile(self, profile_id: str) -> None:
        self._win.delete_browser_profile(profile_id)

    @Slot()
    def attach_cdp(self) -> None:
        self._win.attach_cdp()

    @Slot()
    def toggle_scan(self) -> None:
        self._win.toggle_scan()

    @Slot()
    def toggle_autopilot(self) -> None:
        self._win.toggle_autopilot()

    @Slot(str)
    def toggle_autopilot_for(self, profile_id: str) -> None:
        self._win.toggle_autopilot(profile_id)

    @Slot()
    def launch_autopilot_pool(self) -> None:
        self._win.launch_autopilot_pool()

    @Slot()
    def stop_autopilot_pool(self) -> None:
        self._win.stop_autopilot_pool()

    @Slot(str)
    def toggle_account_banned(self, profile_id: str) -> None:
        self._win.toggle_profile_banned(profile_id)

    @Slot(str)
    def open_autopilot_login(self, profile_id: str) -> None:
        self._win.open_autopilot_login(profile_id)

    @Slot()
    def toggle_remote_stream(self) -> None:
        self._win.toggle_remote_stream()

    @Slot()
    def open_sale_page(self) -> None:
        self._win.open_sale_page()

    @Slot()
    def browse_weights(self) -> None:
        self._win.browse_weights()

    @Slot()
    def reset_game_stats(self) -> None:
        self._win.reset_game_stats()

    @Slot()
    def export_pgn(self) -> None:
        self._win.export_pgn()

    @Slot()
    def copy_fen(self) -> None:
        self._win.copy_fen()

    @Slot(str)
    def preview_move(self, uci: str) -> None:
        self._win.preview_move(uci)

    @Slot(str)
    def install_maia(self, model_name: str) -> None:
        self._win.install_maia_async(model_name)

    @Slot(str)
    def fetch_chesscom_stats(self, username: str) -> None:
        self._win.fetch_chesscom_stats_async(username)

    @Slot()
    def restart_app(self) -> None:
        self._win.restart_app()

    @Slot(str)
    def copy_archived_pgn(self, game_file: str) -> None:
        self._win.copy_archived_pgn(game_file)

    @Slot(str)
    def update_config(self, raw_json: str) -> None:
        self._win.apply_config_json(raw_json)

    @Slot()
    def request_reserve_state(self) -> None:
        self._win.emit_reserve_state()

    @Slot(int)
    def get_reserve_entry(self, entry_id: int) -> None:
        self._win.emit_reserve_entry(int(entry_id or 0))

    @Slot(str)
    def import_reserve_emails(self, raw_text: str) -> None:
        self._win.import_reserve_emails(raw_text)

    @Slot(str)
    def create_account_from_reserve(self, options_json: str) -> None:
        self._win.create_account_from_reserve(options_json)

    @Slot(int, str)
    def confirm_reserve_created(self, entry_id: int, username: str) -> None:
        self._win.confirm_reserve_created(entry_id, username)

    @Slot(int, str)
    def mark_reserve_failed(self, entry_id: int, reason: str) -> None:
        self._win.mark_reserve_failed(entry_id, reason)

    @Slot()
    def cancel_reserve_creation(self) -> None:
        self._win.cancel_reserve_creation()

    @Slot()
    def refresh_account_badges(self) -> None:
        self._win.refresh_account_badges_async(force=True)

    @Slot()
    def sync_eldorado_orders(self) -> None:
        self._win.sync_eldorado_orders_async(manual=True)

    @Slot(str)
    def open_member_profile(self, username: str) -> None:
        clean = re.sub(r"[^a-zA-Z0-9_-]", "", str(username or "").strip())
        if clean:
            webbrowser.open(f"https://www.chess.com/member/{clean}")

    @Slot(str, str)
    def copy_text(self, text: str, label: str = "Texte") -> None:
        self._win.copy_text_to_clipboard(text, label)

    @Slot(str)
    def open_external_url(self, url: str) -> None:
        u = str(url or "").strip()
        if u.startswith(("https://", "http://")):
            webbrowser.open(u)

    @Slot(int)
    def fetch_reserve_verification_code(self, entry_id: int) -> None:
        self._win.fetch_reserve_verification_code_async(entry_id)

    @Slot(int)
    def open_reserve_webmail(self, entry_id: int) -> None:
        self._win.open_reserve_webmail(entry_id)

    @Slot()
    def verify_reserve_tokens(self) -> None:
        self._win.verify_reserve_tokens_async()

    @Slot()
    def recheck_blocked_tokens(self) -> None:
        self._win.recheck_blocked_reserve_tokens_async()

    @Slot(str)
    def save_market_quotas(self, quotas_json: str) -> None:
        self._win.save_market_quotas(quotas_json)

    @Slot(str)
    def publish_accounts_batch(self, profile_ids_json: str) -> None:
        self._win.publish_accounts_batch_async(profile_ids_json)

    @Slot(str, int)
    def launch_accounts_to_target(self, profile_ids_json: str, target_elo: int = 0) -> None:
        self._win.launch_accounts_to_target(profile_ids_json, target_elo)

    @Slot()
    def fill_refund_reserve_pool(self) -> None:
        self._win.fill_refund_reserve_pool()

    @Slot(str, str)
    def use_account_for_refund(self, profile_id: str, note: str = "") -> None:
        self._win.use_account_for_refund(profile_id, note)

    @Slot(str)
    def get_account_delivery_preview(self, profile_id: str) -> None:
        self._win.get_account_delivery_preview(profile_id)

    @Slot(str, str)
    def mark_account_sold_and_copy(self, profile_id: str, note: str = "") -> None:
        self._win.mark_account_sold_and_copy(profile_id, note)

    @Slot(bool)
    def toggle_gaming_mode(self, enabled: bool) -> None:
        self._win.toggle_gaming_mode(bool(enabled))

    @Slot(str)
    def save_proxy_settings(self, raw_json: str) -> None:
        self._win.save_proxy_settings(raw_json)

    @Slot(str, str)
    def start_calibrate_1500(self, profile_id: str = "", time_control: str = "") -> None:
        self._win.start_calibrate_1500(profile_id, time_control)


def _persist_win_config(win) -> None:
    """Persist window config via debounced scheduler when available; ignore bare test stubs."""
    fn = getattr(win, "_schedule_save_config", None)
    if callable(fn):
        fn()
    elif hasattr(win, "_config_dirty"):
        save_config(win.cfg, BASE_DIR)


class ChessAssistantWindow(QMainWindow):
    _PANIC_HOTKEY_ID = 0x51A1
    _WM_HOTKEY = 0x0312
    _VK_F9 = 0x78
    _WDA_NONE = 0x00000000
    _WDA_EXCLUDEFROMCAPTURE = 0x00000011

    def __init__(self) -> None:
        super().__init__()
        self.cfg = load_config(BASE_DIR)
        self._apply_window_title()
        scr = QApplication.primaryScreen()
        avail = scr.availableGeometry() if scr is not None else None
        init_w = min(1240, avail.width() - 28) if avail else 1240
        init_h = min(960, avail.height() - 28) if avail else 960
        self.resize(max(780, init_w), max(720, init_h))
        self.setMinimumSize(520, 620)
        self.setStyleSheet("background-color: #0b111e;")
        app_ico = _build_app_icon()
        if not app_ico.isNull():
            self.setWindowIcon(app_ico)

        if self.cfg.window_x is not None and self.cfg.window_y is not None:
            for scr in QApplication.screens():
                if scr.availableGeometry().contains(self.cfg.window_x + 40, self.cfg.window_y + 40):
                    self.move(self.cfg.window_x, self.cfg.window_y)
                    break
        self.gpu = detect_nvidia_gpu()
        self.engines = UnifiedEngineService()
        self.overlay = BoardOverlay()
        self.tracker = GameTracker(history_dir=BASE_DIR / "history")
        self._archive_accuracy_lock = threading.Lock()
        self._last_archive_sync: dict[str, float] = {}
        self._sync_tracker_context()
        self.signals = WorkerSignals()

        self._running = False
        self._panic_hidden = False
        self._force_quit = False
        self._cleaned_up = False
        self._cancel_delay_event = threading.Event()
        self._cmd_queue: queue.Queue[tuple[str, str]] = queue.Queue()
        self._stop_worker = False
        self._last_fen_key: str = ""
        self._game_winrate_roll: int = random.randint(0, 99)
        self._game_category: str = ""
        self._last_placement: str = ""
        self._last_ply: int = -1
        self._last_turn_polled: Optional[chess.Color] = None
        self._last_board_polled: Optional[chess.Board] = None
        self._desync_retries: int = 0
        self._snap_miss_streak: int = 0
        self._last_result: Optional[EngineResult] = None
        self._last_timing = None
        self._last_emitted_sig = None
        self._last_auto_moved_fen: str = ""
        self._last_my_color: chess.Color = chess.WHITE
        self._recent_delays: list[float] = []
        self._prev_eval_cp_for_surprise: Optional[int] = None
        self._auto_fetched_chesscom: bool = False
        self._autopilot_workers: dict[str, AutopilotWorker] = {}
        self._pool_lock = threading.RLock()
        self._pending_queue_launches: set[str] = set()
        self._pool_active = False
        self._pool_stopping = False
        self._pool_manual_stopped: set[str] = set()
        self._queued_profiles: list[str] = []
        self._pool_assigned_targets: dict[str, int] = {}
        self._auto_publish_timers: dict[str, threading.Timer] = {}
        self._auto_publish_inflight: set[str] = set()
        self._publish_lock = threading.RLock()
        self._publish_exec_inflight: set[str] = set()
        self._live_rating_hints: dict[str, dict[str, tuple[int, float]]] = {}
        self._shutting_down: bool = False
        self._ap_logs: dict[str, list[dict]] = {}
        self._manual_guard_lock = threading.Lock()
        self._manual_guard_state: dict = {
            "connected": False,
            "searching": False,
            "in_game": False,
            "selected_time": "",
            "username": "",
            "search_ended_at": 0.0,
            "updated_at": 0.0,
        }
        self._last_ap_state: dict = AutopilotState(
            profile_id=self.cfg.autopilot_profile_id,
            headless=bool(self.cfg.autopilot_headless),
            time_control=self.cfg.autopilot_time_control,
            target_elo=int(self.cfg.autopilot_target_elo),
            target_winrate=int(self.cfg.autopilot_target_winrate),
            max_games=int(self.cfg.autopilot_max_games),
        ).to_dict()
        self._ap_states: dict[str, dict] = {self.cfg.autopilot_profile_id: dict(self._last_ap_state)}
        self._account_badges: dict[str, dict] = {}
        self._badges_fetched_at: dict[str, float] = {}
        self._badges_lock = threading.Lock()
        self._last_stream_url = ""
        self._remote_stream = RemoteStreamServer(
            get_status_fn=self._get_remote_stream_status,
            get_cdp_ports_fn=self._get_remote_stream_ports,
            on_update_fn=lambda info: self._safe_emit(self.signals.remote_stream_info, info),
        )
        self._profile_alloc_lock = threading.Lock()
        self._sale_server = LocalSaleServer(
            get_profiles_fn=lambda: list(self.cfg.browser_profiles),
            get_badges_fn=self._get_badges_snapshot,
            base_dir=BASE_DIR,
            on_vault_change=lambda: self._safe_emit(self.signals.sale_statuses, self._build_sale_statuses()),
            set_ban_fn=self.set_profile_banned,
            allocate_profile_fn=self._allocate_new_profile_entry,
            on_reserve_created_fn=lambda pid, uname: self._safe_emit(
                self.signals.creator_progress,
                {"stage": "created", "profile_id": pid, "username": uname},
            ),
        )

        self._apply_capture_affinity()
        try:
            ctypes.windll.user32.RegisterHotKey(int(self.winId()), self._PANIC_HOTKEY_ID, 0, self._VK_F9)
        except Exception:
            pass

        self.webview = QWebEngineView(self)
        self.webview.page().setBackgroundColor(QColor("#0b111e"))
        self.webview.setContextMenuPolicy(Qt.ContextMenuPolicy.NoContextMenu)

        self.bridge = UIBridge(self)
        self.channel = QWebChannel(self.webview.page())
        self.channel.registerObject("bridge", self.bridge)
        self.webview.page().setWebChannel(self.channel)

        ui_path = (BASE_DIR / "ui" / "index.html").resolve()
        self.webview.setUrl(QUrl.fromLocalFile(str(ui_path)))
        self.setCentralWidget(self.webview)

        self.signals.snapshot_ready.connect(self._on_snapshot_ready)
        self.signals.status_msg.connect(self._emit_status)
        self.signals.username_detected.connect(self._on_username_detected)
        self.signals.autopilot_state.connect(self._on_autopilot_state)
        self.signals.autopilot_log.connect(self._on_autopilot_log)
        self.signals.autopilot_game_done.connect(self._on_autopilot_game_done)
        self.signals.remote_stream_info.connect(self._on_remote_stream_info)
        self.signals.update_available.connect(self._on_update_available)
        self.signals.update_finished.connect(self._on_update_finished)
        self.signals.reserve_state.connect(self._on_reserve_state)
        self.signals.creator_progress.connect(self._on_creator_progress)
        self.signals.sale_statuses.connect(self._on_sale_statuses)
        self.signals.ban_detected.connect(self._on_worker_ban_detected)
        self.signals.profile_username_detected.connect(self._on_username_detected_for_profile)
        self.signals.auto_launch_profile.connect(self._on_auto_launch_profile)
        self.signals.manual_login_verified.connect(self._on_manual_login_verified)
        self._pending_manual_login_pid: str = ""
        self._pool_cooldown_until: dict[str, float] = {}
        self._pool_cooldown_reasons: dict[str, str] = {}
        self._pool_cooldown_duration: dict[str, float] = {}
        self._pool_cooldown_released_at: dict[str, float] = {}
        self._pool_rotation_cycles: dict[str, int] = {}
        self._pool_error_blocked: set[str] = set()
        self._pool_refund_targets: dict[str, int] = {}
        self._gaming_yielded_pids: set[str] = set()
        self._fresh_pending_map: dict[str, dict] = {}
        self._hydrate_vault_bans_into_badges()
        self._creator_stop_event = threading.Event()
        self._creator_busy = False
        self._creator_auto_ap = False
        self._creator_batch_remaining = 0
        self._creator_batch_opts: dict = {}
        self._creator_consec_reg_errors = 0
        self._bg_verify_sem = threading.Semaphore(2)
        self._queue_advanced_for: set[str] = set()
        self._creator_status: dict = {"stage": "idle", "message": "Prêt"}

        self._engines_warmed_up = False
        self._save_io_lock = threading.Lock()
        self._config_dirty = False
        self._save_config_timer = QTimer(self)
        self._save_config_timer.setSingleShot(True)
        self._save_config_timer.timeout.connect(lambda: self._flush_save_config(sync=False))
        self._worker_thread = threading.Thread(target=self._browser_and_poll_loop, daemon=True)
        self._worker_thread.start()
        self._cmd_queue.put(("auto_attach", self.cfg.cdp_url))
        self._setup_tray()
        self._archive_accuracy_timer = QTimer(self)
        self._archive_accuracy_timer.setInterval(15000)
        self._archive_accuracy_timer.timeout.connect(self._score_finished_archives)
        self._archive_accuracy_timer.start()
        self._eldorado_orders_timer = QTimer(self)
        self._eldorado_orders_timer.setInterval(120000)
        self._eldorado_orders_timer.timeout.connect(lambda: self.sync_eldorado_orders_async(manual=False))
        self._eldorado_orders_timer.start()
        self._eldorado_online_busy = False
        self._eldorado_online_timer = QTimer(self)
        self._eldorado_online_timer.setInterval(600000)
        self._eldorado_online_timer.timeout.connect(self.ensure_eldorado_online_async)
        self._eldorado_online_timer.start()
        QTimer.singleShot(4000, self.ensure_eldorado_online_async)
        self._listed_ban_busy = False
        self._listed_ban_timer = QTimer(self)
        self._listed_ban_timer.setInterval(45000)
        self._listed_ban_timer.timeout.connect(self.check_listed_bans_async)
        self._listed_ban_timer.start()
        self._keep_awake_guard = _ExecutionStateGuard("Chess Assistant Pro - bots actifs")
        self._keep_awake_timer = QTimer(self)
        self._keep_awake_timer.setInterval(25000)
        self._keep_awake_timer.timeout.connect(self._sync_keep_awake_state)
        self._keep_awake_timer.start()
        self._pool_cooldown_timer = QTimer(self)
        self._pool_cooldown_timer.setInterval(5000)
        self._pool_cooldown_timer.timeout.connect(self._check_pool_cooldowns)
        self._pool_cooldown_timer.start()
        self._vault_watch_timer = QTimer(self)
        self._vault_watch_timer.setInterval(2500)
        self._vault_watch_timer.timeout.connect(self._poll_external_vault_changes)
        self._vault_watch_timer.start()
        self._sys_cpu_prev_times = _read_win32_cpu_times()
        self._sys_metrics_timer = QTimer(self)
        self._sys_metrics_timer.setInterval(3000)
        self._sys_metrics_timer.timeout.connect(self._emit_system_metrics)
        self._sys_metrics_timer.start()
        QTimer.singleShot(5000, self.check_listed_bans_async)
        QTimer.singleShot(2000, self._start_github_checks)

    def _poll_external_vault_changes(self) -> None:
        """Detect external disk updates to seller_vault.json and push live UI updates immediately."""
        sale_server = getattr(self, "_sale_server", None)
        vault = getattr(sale_server, "vault", None)
        if vault is None or not hasattr(vault, "sync_if_changed"):
            return
        try:
            changed = bool(vault.sync_if_changed())
        except Exception:
            changed = False
        if not changed:
            return
        if hasattr(self, "_on_sale_statuses"):
            self._on_sale_statuses(self._build_sale_statuses())
        if hasattr(self, "_emit_pool_state"):
            self._emit_pool_state()
        if hasattr(self, "emit_reserve_state"):
            self.emit_reserve_state()

    def _setup_tray(self) -> None:
        if not QSystemTrayIcon.isSystemTrayAvailable():
            return
        tray = QSystemTrayIcon(self.windowIcon(), self)
        tray.setToolTip("Board Notes" if self.cfg.discreet_title else "Chess Assistant Pro")
        menu = QMenu(self)
        act_toggle_win = QAction("Afficher / Masquer la fenêtre", self)
        act_toggle_win.triggered.connect(self._toggle_window_visibility)
        act_toggle_scan = QAction("Analyse : Pause / Reprendre (F8)", self)
        act_toggle_scan.triggered.connect(self.toggle_scan)
        act_panic = QAction("Mode Panique (F9)", self)
        act_panic.triggered.connect(self._toggle_panic_hide)
        act_quit = QAction("Quitter proprement", self)
        act_quit.triggered.connect(self.quit_app)
        menu.addAction(act_toggle_win)
        menu.addAction(act_toggle_scan)
        menu.addAction(act_panic)
        menu.addSeparator()
        menu.addAction(act_quit)
        tray.setContextMenu(menu)
        tray.activated.connect(
            lambda reason: self._toggle_window_visibility()
            if reason == QSystemTrayIcon.ActivationReason.DoubleClick
            else None
        )
        tray.messageClicked.connect(self._on_tray_message_clicked)
        tray.show()
        self.tray = tray

    def _on_tray_message_clicked(self) -> None:
        self.showNormal()
        self.raise_()
        self.activateWindow()
        pid = getattr(self, "_last_captcha_pid", "")
        if pid and hasattr(self, "launch_browser_profile"):
            self._last_captcha_pid = ""
            self.launch_browser_profile(pid)

    def _toggle_window_visibility(self) -> None:
        if self.isVisible():
            self.hide()
        else:
            self.showNormal()
            self.raise_()
            self.activateWindow()

    def _confirm_stop_active_workers(self) -> bool:
        """Ask user before terminating running Autopilot or account creation workers."""
        if self._force_quit or self.testAttribute(Qt.WidgetAttribute.WA_DontShowOnScreen):
            return True
        running_cnt = sum(1 for w in self._autopilot_workers.values() if w.state.running)
        if not running_cnt and not self._creator_busy:
            return True
        details = []
        if running_cnt:
            details.append(f"{running_cnt} bot(s) Autopilot actif(s)")
        if self._creator_busy:
            details.append("création de compte en cours")
        ans = QMessageBox.question(
            self,
            "Bots actifs en cours",
            f"Attention : {' et '.join(details)}.\n\n"
            "Veux-tu tout arrêter proprement et quitter le logiciel ?",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        return ans == QMessageBox.StandardButton.Yes

    def quit_app(self) -> None:
        if not self._confirm_stop_active_workers():
            return
        self._force_quit = True
        self._shutdown_cleanly()
        QApplication.quit()

    def _apply_window_title(self) -> None:
        self.setWindowTitle("Board Notes" if self.cfg.discreet_title else "Chess Assistant Pro")
        try:
            _apply_win_taskbar_identity(int(self.winId()), discreet=bool(self.cfg.discreet_title))
        except Exception:
            pass

    def _apply_capture_affinity(self) -> None:
        try:
            flag = self._WDA_EXCLUDEFROMCAPTURE if self.cfg.exclude_from_capture else self._WDA_NONE
            ctypes.windll.user32.SetWindowDisplayAffinity(int(self.winId()), flag)
        except Exception:
            pass
        if hasattr(self, "overlay"):
            self.overlay.set_capture_excluded(self.cfg.exclude_from_capture)

    def nativeEvent(self, eventType, message):
        try:
            if eventType in (b"windows_generic_MSG", b"windows_dispatcher_MSG"):
                msg = ctypes.wintypes.MSG.from_address(int(message))
                if msg.message == self._WM_HOTKEY and msg.wParam == self._PANIC_HOTKEY_ID:
                    self._toggle_panic_hide()
                    return True, 0
        except Exception:
            pass
        return super().nativeEvent(eventType, message)

    def _toggle_panic_hide(self) -> None:
        self._panic_hidden = not self._panic_hidden
        if self._panic_hidden:
            self._cancel_delay_event.set()
            self.overlay.hide()
            self._emit_js({"type": "panic", "active": True})
            self._emit_js({"type": "toast", "text": "Mode Panique (F9) : overlay masqué", "kind": "warn"})
        else:
            self._emit_js({"type": "panic", "active": False})
            self._emit_js({"type": "toast", "text": "Mode Panique désactivé : overlay actif", "kind": "ok"})
            self.overlay.update_overlay(
                self.overlay._snapshot,
                self.overlay._result,
                self.cfg.overlay_enabled and self._running,
                our_turn=self.overlay._our_turn,
                opacity=self.cfg.overlay_opacity,
                show_threats=self.cfg.show_threats,
            )

    def _emit_js(self, payload: dict) -> None:
        if getattr(self, "_stop_worker", False):
            return
        try:
            self.bridge.stateChanged.emit(json.dumps(payload))
        except RuntimeError:
            pass

    def _safe_emit(self, signal_obj, *args) -> None:
        if getattr(self, "_stop_worker", False):
            return
        try:
            signal_obj.emit(*args)
        except RuntimeError:
            pass

    def _emit_status(self, text: str, kind: str) -> None:
        self._emit_js({"type": "status", "text": text, "kind": kind})

    def send_init_state(self) -> None:
        headline = (
            f"{self.gpu.name} · {self.gpu.vram_mb} Mo VRAM"
            if self.gpu.available
            else "GPU NVIDIA non détecté (mode CPU Stockfish actif)"
        )
        sf_status = "Stockfish local prêt" if self.engines.sf.is_available() else "Stockfish local absent (mode API)"
        self._emit_js(
            {
                "type": "init",
                "version": get_local_version(BASE_DIR),
                "status": sf_status,
                "lc0_ready": DEFAULT_LC0_PATH.is_file(),
                "reserve": self._build_reserve_snapshot(),
                "config": {
                    "mode": self.cfg.mode.value,
                    "custom_elo": self.cfg.custom_elo,
                    "stockfish_depth": self.cfg.stockfish_depth,
                    "play_as_color": self.cfg.play_as_color,
                    "chesscom_username": self.cfg.chesscom_username,
                    "active_browser_profile": self.cfg.active_browser_profile,
                    "browser_profiles": self.cfg.browser_profiles,
                    "ollama_model": self.cfg.ollama_model,
                    "lc0_weights": self.cfg.lc0_weights,
                    "overlay_enabled": self.cfg.overlay_enabled,
                    "overlay_opacity": self.cfg.overlay_opacity,
                    "show_threats": self.cfg.show_threats,
                    "stealth_preset": self.cfg.stealth_preset,
                    "maia_hybrid": self.cfg.maia_hybrid,
                    "opening_repertoire_white": self.cfg.opening_repertoire_white,
                    "opening_repertoire_black": self.cfg.opening_repertoire_black,
                    "exclude_from_capture": self.cfg.exclude_from_capture,
                    "discreet_title": self.cfg.discreet_title,
                    "minimize_to_tray": self.cfg.minimize_to_tray,
                    "only_my_turn": self.cfg.only_my_turn,
                    "humanize_moves": self.cfg.humanize_moves,
                    "target_winrate": self.cfg.target_winrate,
                    "adaptive_timing": self.cfg.adaptive_timing,
                    "auto_move": self.cfg.auto_move,
                    "last_tab": self.cfg.last_tab,
                    "autopilot_profile_id": self.cfg.autopilot_profile_id,
                    "autopilot_time_control": self.cfg.autopilot_time_control,
                    "autopilot_target_elo": self.cfg.autopilot_target_elo,
                    "autopilot_target_winrate": self.cfg.autopilot_target_winrate,
                    "autopilot_headless": self.cfg.autopilot_headless,
                    "autopilot_stealth_preset": self.cfg.autopilot_stealth_preset,
                    "autopilot_max_games": self.cfg.autopilot_max_games,
                    "autopilot_queue_enabled": bool(getattr(self.cfg, "autopilot_queue_enabled", False)),
                    "autopilot_max_concurrent": int(getattr(self.cfg, "autopilot_max_concurrent", 0) or 0),
                    "autopilot_max_relogin_attempts": int(getattr(self.cfg, "autopilot_max_relogin_attempts", 3) or 3),
                    "autopilot_pool_excluded": list(getattr(self.cfg, "autopilot_pool_excluded", []) or []),
                    "autopilot_smart_quota_allocation": bool(getattr(self.cfg, "autopilot_smart_quota_allocation", True)),
                    "autopilot_smart_quota_max_elo": ChessAssistantWindow._smart_quota_max_elo(self),
                    "autopilot_auto_publish_on_goal": bool(getattr(self.cfg, "autopilot_auto_publish_on_goal", True)),
                    "autopilot_auto_publish_delay_sec": int(getattr(self.cfg, "autopilot_auto_publish_delay_sec", 60) or 60),
                    "autopilot_g2g_reserve_enabled": bool(getattr(self.cfg, "autopilot_g2g_reserve_enabled", True)),
                    "autopilot_g2g_reserve_pct": max(0, min(100, int(getattr(self.cfg, "autopilot_g2g_reserve_pct", 20)))),
                    "autopilot_calibrate_bullet_rapid": bool(getattr(self.cfg, "autopilot_calibrate_bullet_rapid", True)),
                    "autopilot_sell_on_opening_loss": bool(getattr(self.cfg, "autopilot_sell_on_opening_loss", True)),
                    "auto_fill_refund_reserve": bool(getattr(self.cfg, "auto_fill_refund_reserve", False)),
                    "refund_reserve_per_tier": max(0, min(20, int(getattr(self.cfg, "refund_reserve_per_tier", REFUND_RESERVE_PER_TIER) or 0))),
                    "default_mail_provider": str(getattr(self.cfg, "default_mail_provider", "outlook") or "outlook"),
                    "gaming_mode_enabled": bool(getattr(self.cfg, "gaming_mode_enabled", False)),
                    "autopilot_proxy_pool": list(getattr(self.cfg, "autopilot_proxy_pool", []) or []),
                    "autopilot_proxies_enabled": bool(getattr(self.cfg, "autopilot_proxies_enabled", True)),
                    "default_fresh_skill_level": str(getattr(self.cfg, "default_fresh_skill_level", "tournament") or "tournament"),
                    "running": self._running,
                    "panic_hidden": self._panic_hidden,
                },
                "autopilot": self._ap_states.get(self.cfg.autopilot_profile_id, self._last_ap_state),
                "autopilot_states": dict(self._ap_states),
                "autopilot_logs": list(self._ap_logs.get(self.cfg.autopilot_profile_id, [])[-40:]),
                "autopilot_logs_by_profile": {k: v[-40:] for k, v in self._ap_logs.items()},
                "pool_state": self._build_pool_snapshot(),
                "market_quotas": self._build_market_quotas_snapshot(),
                "account_badges": dict(self._account_badges),
                "sale_statuses": self._build_sale_statuses(),
                "sale_details": self._build_sale_details(),
                "gpu": {
                    "headline": headline,
                    "profiles": estimate_gpu_chess_elo(self.gpu),
                },
                "system_metrics": self._sample_system_metrics(),
            }
        )

        self._on_autopilot_game_done({})
        self.refresh_account_badges_async(force=False)

    def _sample_system_metrics(self) -> dict:
        prev = getattr(self, "_sys_cpu_prev_times", None)
        metrics, cur_times = read_system_resource_usage(prev)
        if cur_times is not None:
            self._sys_cpu_prev_times = cur_times
        return metrics

    def _emit_system_metrics(self) -> None:
        if getattr(self, "_stop_worker", False):
            return
        self._emit_js({"type": "system_metrics", "metrics": self._sample_system_metrics()})

    def apply_config_json(self, raw_json: str) -> None:
        try:
            data = json.loads(raw_json)
        except Exception:
            return
        prev_target_elo = int(getattr(self.cfg, "autopilot_target_elo", 2000) or 2000)
        prev_max_games = int(getattr(self.cfg, "autopilot_max_games", 15) or 15)
        prev_max_conc = int(getattr(self.cfg, "autopilot_max_concurrent", 0) or 0)
        prev_smart = bool(getattr(self.cfg, "autopilot_smart_quota_allocation", True))
        prev_smart_max = ChessAssistantWindow._smart_quota_max_elo(self)
        prev_auto_pub = bool(getattr(self.cfg, "autopilot_auto_publish_on_goal", True))
        prev_winrate = int(getattr(self.cfg, "autopilot_target_winrate", 100) or 100)
        prev_queue_on = bool(getattr(self.cfg, "autopilot_queue_enabled", False))
        prev_gaming = bool(getattr(self.cfg, "gaming_mode_enabled", False))
        prev_excluded = {str(x).strip() for x in (getattr(self.cfg, "autopilot_pool_excluded", []) or []) if str(x).strip()}
        if "mode" in data and data["mode"]:
            self.cfg.mode = EngineMode(data["mode"])
        if "custom_elo" in data:
            self.cfg.custom_elo = int(data["custom_elo"])
        if "stockfish_depth" in data:
            self.cfg.stockfish_depth = int(data["stockfish_depth"])
        if "play_as_color" in data:
            self.cfg.play_as_color = str(data["play_as_color"])
        if "chesscom_username" in data:
            self.cfg.chesscom_username = str(data["chesscom_username"]).strip()[:40]
        if "ollama_model" in data:
            self.cfg.ollama_model = str(data["ollama_model"]).strip()
        if "lc0_weights" in data:
            self.cfg.lc0_weights = str(data["lc0_weights"]).strip()
        if "overlay_enabled" in data:
            self.cfg.overlay_enabled = bool(data["overlay_enabled"])
            if not self.cfg.overlay_enabled:
                self.overlay.hide()
        if "overlay_opacity" in data:
            self.cfg.overlay_opacity = max(0.35, min(1.0, float(data["overlay_opacity"])))
        if "show_threats" in data:
            self.cfg.show_threats = bool(data["show_threats"])
        if "stealth_preset" in data:
            self.cfg.stealth_preset = str(data["stealth_preset"])
        if "maia_hybrid" in data:
            self.cfg.maia_hybrid = bool(data["maia_hybrid"])
        if "opening_repertoire_white" in data:
            self.cfg.opening_repertoire_white = str(data["opening_repertoire_white"])
        if "opening_repertoire_black" in data:
            self.cfg.opening_repertoire_black = str(data["opening_repertoire_black"])
        if "exclude_from_capture" in data:
            self.cfg.exclude_from_capture = bool(data["exclude_from_capture"])
            self._apply_capture_affinity()
        if "discreet_title" in data:
            self.cfg.discreet_title = bool(data["discreet_title"])
            self._apply_window_title()
            if hasattr(self, "tray"):
                self.tray.setToolTip("Board Notes" if self.cfg.discreet_title else "Chess Assistant Pro")
        if "minimize_to_tray" in data:
            self.cfg.minimize_to_tray = bool(data["minimize_to_tray"])
        if "only_my_turn" in data:
            self.cfg.only_my_turn = bool(data["only_my_turn"])
        if "humanize_moves" in data:
            self.cfg.humanize_moves = bool(data["humanize_moves"])
        if "target_winrate" in data:
            try:
                wr = int(data["target_winrate"])
            except Exception:
                wr = 100
            self.cfg.target_winrate = wr if wr in (100, 90, 80, 70) else 100
        if "adaptive_timing" in data:
            self.cfg.adaptive_timing = bool(data["adaptive_timing"])
        if "auto_move" in data:
            self.cfg.auto_move = bool(data["auto_move"])
        if "last_tab" in data:
            self.cfg.last_tab = str(data["last_tab"])
        if "autopilot_profile_id" in data and data["autopilot_profile_id"]:
            self.cfg.autopilot_profile_id = str(data["autopilot_profile_id"])
        if "autopilot_time_control" in data and data["autopilot_time_control"]:
            self.cfg.autopilot_time_control = str(data["autopilot_time_control"])
        if "autopilot_target_elo" in data:
            try:
                self.cfg.autopilot_target_elo = max(600, min(3000, int(data["autopilot_target_elo"])))
            except Exception:
                pass
        if "autopilot_target_winrate" in data:
            try:
                ap_wr = int(data["autopilot_target_winrate"])
            except Exception:
                ap_wr = 100
            self.cfg.autopilot_target_winrate = ap_wr if ap_wr in (100, 90, 80, 70) else 100
        if "autopilot_headless" in data:
            self.cfg.autopilot_headless = bool(data["autopilot_headless"])
        if "autopilot_stealth_preset" in data and data["autopilot_stealth_preset"]:
            self.cfg.autopilot_stealth_preset = str(data["autopilot_stealth_preset"])
        if "autopilot_max_games" in data:
            try:
                self.cfg.autopilot_max_games = max(1, min(100, int(data["autopilot_max_games"])))
            except Exception:
                pass
        if "autopilot_queue_enabled" in data:
            self.cfg.autopilot_queue_enabled = bool(data["autopilot_queue_enabled"])
        if "autopilot_max_concurrent" in data:
            try:
                self.cfg.autopilot_max_concurrent = max(0, min(64, int(data["autopilot_max_concurrent"])))
            except Exception:
                pass
        if "autopilot_max_relogin_attempts" in data:
            try:
                self.cfg.autopilot_max_relogin_attempts = max(0, min(10, int(data["autopilot_max_relogin_attempts"])))
            except Exception:
                pass
        if "autopilot_pool_excluded" in data and isinstance(data["autopilot_pool_excluded"], list):
            self.cfg.autopilot_pool_excluded = [str(x).strip() for x in data["autopilot_pool_excluded"] if str(x).strip()]
        if "autopilot_smart_quota_allocation" in data:
            self.cfg.autopilot_smart_quota_allocation = bool(data["autopilot_smart_quota_allocation"])
        if "autopilot_smart_quota_max_elo" in data:
            try:
                raw_max = int(data["autopilot_smart_quota_max_elo"] or 2200)
                self.cfg.autopilot_smart_quota_max_elo = max(2000, min(2400, (raw_max // 100) * 100))
            except Exception:
                pass
        if "autopilot_auto_publish_on_goal" in data:
            self.cfg.autopilot_auto_publish_on_goal = bool(data["autopilot_auto_publish_on_goal"])
        if "autopilot_g2g_reserve_enabled" in data:
            self.cfg.autopilot_g2g_reserve_enabled = bool(data["autopilot_g2g_reserve_enabled"])
        if "autopilot_g2g_reserve_pct" in data:
            try:
                self.cfg.autopilot_g2g_reserve_pct = max(0, min(100, int(data["autopilot_g2g_reserve_pct"])))
            except Exception:
                pass
        if "autopilot_calibrate_bullet_rapid" in data:
            self.cfg.autopilot_calibrate_bullet_rapid = bool(data["autopilot_calibrate_bullet_rapid"])
        if "autopilot_sell_on_opening_loss" in data:
            self.cfg.autopilot_sell_on_opening_loss = bool(data["autopilot_sell_on_opening_loss"])
        if "auto_fill_refund_reserve" in data:
            self.cfg.auto_fill_refund_reserve = bool(data["auto_fill_refund_reserve"])
        if "refund_reserve_per_tier" in data:
            try:
                self.cfg.refund_reserve_per_tier = max(0, min(20, int(data["refund_reserve_per_tier"])))
            except Exception:
                pass
        if "autopilot_auto_publish_delay_sec" in data:
            try:
                self.cfg.autopilot_auto_publish_delay_sec = max(0, min(600, int(data["autopilot_auto_publish_delay_sec"])))
            except Exception:
                pass
        if "default_mail_provider" in data and data["default_mail_provider"]:
            self.cfg.default_mail_provider = str(data["default_mail_provider"]).strip()
        if "gaming_mode_enabled" in data:
            self.cfg.gaming_mode_enabled = bool(data["gaming_mode_enabled"])
        if "autopilot_proxy_pool" in data:
            raw_pool = data["autopilot_proxy_pool"]
            if isinstance(raw_pool, str):
                raw_pool = [line.strip() for line in raw_pool.splitlines() if line.strip()]
            if isinstance(raw_pool, list):
                self.cfg.autopilot_proxy_pool = [
                    item for item in (normalize_chrome_proxy_server(str(x or "")) for x in raw_pool) if item
                ]
        if "autopilot_proxies_enabled" in data:
            self.cfg.autopilot_proxies_enabled = bool(data["autopilot_proxies_enabled"])
        if "default_fresh_skill_level" in data and data["default_fresh_skill_level"]:
            sk = str(data["default_fresh_skill_level"]).strip().lower()
            if sk in ("tournament", "intermediate"):
                self.cfg.default_fresh_skill_level = sk
        ChessAssistantWindow._apply_live_pool_and_worker_updates(
            self,
            prev_target_elo=prev_target_elo,
            prev_max_games=prev_max_games,
            prev_max_conc=prev_max_conc,
            prev_smart=prev_smart,
            prev_smart_max=prev_smart_max,
            prev_auto_pub=prev_auto_pub,
            prev_winrate=prev_winrate,
            prev_queue_on=prev_queue_on,
            prev_excluded=prev_excluded,
        )
        if bool(getattr(self.cfg, "gaming_mode_enabled", False)) != prev_gaming:
            ChessAssistantWindow._handle_live_gaming_mode_change(self, prev_gaming)
        _persist_win_config(self)
        self._emit_pool_state()
        if hasattr(self, "_sync_tracker_context"):
            self._sync_tracker_context()
        if hasattr(self, "overlay"):
            self.overlay.update_overlay(
                self.overlay._snapshot,
                self.overlay._result,
                self.cfg.overlay_enabled and self._running and not self._panic_hidden,
                our_turn=self.overlay._our_turn,
                opacity=self.cfg.overlay_opacity,
                show_threats=self.cfg.show_threats,
            )

    def _effective_max_concurrent(self) -> int:
        base = max(0, int(getattr(self.cfg, "autopilot_max_concurrent", 0) or 0))
        if bool(getattr(self.cfg, "gaming_mode_enabled", False)):
            return 2 if base == 0 else min(2, base)
        return base

    def _sync_live_cpu_profiles(self) -> None:
        """Apply Gaming Mode priority & 5800X3D core affinity live across Stockfish and Chrome workers."""
        gaming_on = bool(getattr(self.cfg, "gaming_mode_enabled", False))
        base_thr = int(getattr(self.cfg, "threads", 2) or 2)
        if hasattr(self, "engines") and hasattr(self.engines, "apply_live_gaming_mode"):
            try:
                self.engines.apply_live_gaming_mode(gaming_on, normal_threads=base_thr)
            except Exception:
                pass
        workers = getattr(self, "_autopilot_workers", None) or {}
        for w in list(workers.values()):
            eng = getattr(w, "engines", None)
            if eng is not None and hasattr(eng, "apply_live_gaming_mode"):
                try:
                    w_thr = int(getattr(getattr(w, "cfg", None), "threads", base_thr) or base_thr)
                    eng.apply_live_gaming_mode(gaming_on, normal_threads=w_thr)
                except Exception:
                    pass
            b_pid = int(getattr(getattr(w, "reader", None), "_browser_pid", 0) or 0)
            if b_pid > 0:
                try:
                    apply_process_cpu_profile(b_pid, gaming_mode=gaming_on)
                except Exception:
                    pass

    def _claim_gaming_yield_slot(self, pid: str) -> bool:
        """When Gaming Mode is active and >2 workers run, let the first finishing ones pause cleanly."""
        if not bool(getattr(self.cfg, "gaming_mode_enabled", False)):
            return False
        cap = ChessAssistantWindow._effective_max_concurrent(self)
        lock = getattr(self, "_pool_lock", None)
        def _decide() -> bool:
            yielded = getattr(self, "_gaming_yielded_pids", None)
            if not isinstance(yielded, set):
                yielded = set()
                self._gaming_yielded_pids = yielded
            workers = getattr(self, "_autopilot_workers", None) or {}
            active_non_yielded = sum(
                1 for k, w in workers.items()
                if getattr(getattr(w, "state", None), "running", False) and k not in yielded
            )
            if active_non_yielded > cap:
                yielded.add(pid)
                return True
            return False
        if lock is not None:
            with lock:
                return _decide()
        return _decide()

    def _handle_live_gaming_mode_change(self, prev_gaming: bool) -> None:
        now_gaming = bool(getattr(self.cfg, "gaming_mode_enabled", False))
        if now_gaming == bool(prev_gaming):
            return
        ChessAssistantWindow._sync_live_cpu_profiles(self)
        lock = getattr(self, "_pool_lock", None)
        yielded = getattr(self, "_gaming_yielded_pids", None)
        if not isinstance(yielded, set):
            yielded = set()
            self._gaming_yielded_pids = yielded
        pending = getattr(self, "_pending_queue_launches", None)
        workers = getattr(self, "_autopilot_workers", None) or {}
        if now_gaming:
            yielded.clear()
            base_c = max(0, int(getattr(self.cfg, "autopilot_max_concurrent", 0) or 0))
            self.cfg.gaming_mode_saved_concurrent = base_c
            if isinstance(pending, set):
                running_cnt = sum(1 for w in workers.values() if getattr(getattr(w, "state", None), "running", False))
                keep = max(0, 2 - running_cnt)
                while len(pending) > keep:
                    pending.pop()
            if hasattr(self, "_emit_js"):
                self._emit_js({
                    "type": "toast",
                    "text": "Mode Gaming ON (≤ 2 comptes, affinité CPU allégée) — les 2 premiers comptes finissant leur partie ne seront pas relancés.",
                    "kind": "info",
                })
        else:
            prev_yielded = set(yielded)
            yielded.clear()
            adv = getattr(self, "_queue_advanced_for", None)
            for ypid in prev_yielded:
                if isinstance(adv, set):
                    adv.discard(ypid)
                ChessAssistantWindow._clear_pool_cooldown(self, ypid)
            if hasattr(self, "_fill_pool_slots_if_active"):
                self._fill_pool_slots_if_active()
            if hasattr(self, "_emit_js"):
                self._emit_js({
                    "type": "toast",
                    "text": "Mode Gaming OFF — CPU & pool rétablis à la normale.",
                    "kind": "ok",
                })
        if hasattr(self, "_emit_pool_state"):
            self._emit_pool_state()

    def toggle_gaming_mode(self, enabled: bool) -> None:
        prev = bool(getattr(self.cfg, "gaming_mode_enabled", False))
        self.cfg.gaming_mode_enabled = bool(enabled)
        if hasattr(self, "_emit_js"):
            self._emit_js({
                "type": "gaming_mode_state",
                "enabled": bool(self.cfg.gaming_mode_enabled),
                "effective_max_concurrent": ChessAssistantWindow._effective_max_concurrent(self),
            })
        ChessAssistantWindow._handle_live_gaming_mode_change(self, prev)
        _persist_win_config(self)

    def save_proxy_settings(self, raw_json: str) -> None:
        try:
            data = json.loads(raw_json) if raw_json else {}
        except Exception:
            data = {}
        raw_pool = data.get("autopilot_proxy_pool", [])
        if isinstance(raw_pool, str):
            raw_pool = [line.strip() for line in raw_pool.splitlines() if line.strip()]
        if isinstance(raw_pool, list):
            self.cfg.autopilot_proxy_pool = [
                item for item in (normalize_chrome_proxy_server(str(x or "")) for x in raw_pool) if item
            ]
        if "autopilot_proxies_enabled" in data:
            self.cfg.autopilot_proxies_enabled = bool(data["autopilot_proxies_enabled"])
        if isinstance(data.get("profile_proxies"), dict):
            normalize_browser_profiles(self.cfg, BASE_DIR)
            for pid_k, p_val in data["profile_proxies"].items():
                entry = next((p for p in self.cfg.browser_profiles if p.get("id") == pid_k), None)
                if entry is not None:
                    entry["proxy"] = str(p_val or "").strip()
            self._emit_browser_profiles()
        _persist_win_config(self)
        if hasattr(self, "_emit_js"):
            cnt = len(getattr(self.cfg, "autopilot_proxy_pool", []) or [])
            enabled = bool(getattr(self.cfg, "autopilot_proxies_enabled", True))
            if enabled:
                text = f"Proxies enregistrés ({cnt} dans le pool, création uniquement)."
            else:
                text = f"Proxies enregistrés ({cnt} dans le pool) — création via ton IP, sans les utiliser."
            self._emit_js({"type": "toast", "text": text, "kind": "ok"})

    def _fill_pool_slots_if_active(self) -> int:
        """Start queued eligible accounts immediately if active Pool has open concurrency slots."""
        lock = getattr(self, "_pool_lock", None)
        launched = 0
        def _fill() -> int:
            if not getattr(self, "_pool_active", False) or getattr(self, "_pool_stopping", False):
                return 0
            if not bool(getattr(self.cfg, "autopilot_queue_enabled", False)):
                return 0
            workers = getattr(self, "_autopilot_workers", {}) or {}
            pending = getattr(self, "_pending_queue_launches", set())
            running_cnt = sum(1 for w in workers.values() if getattr(getattr(w, "state", None), "running", False)) + len(pending)
            max_conc = ChessAssistantWindow._effective_max_concurrent(self)
            open_needed = None if max_conc <= 0 else max(0, max_conc - running_cnt)
            ChessAssistantWindow._rebalance_pool_pauses_locked(self, open_slots=open_needed)
            if max_conc > 0 and running_cnt >= max_conc:
                return 0
            candidates = ChessAssistantWindow._get_eligible_queue_pids(self)
            slots = len(candidates) if max_conc <= 0 else max(0, max_conc - running_cnt)
            cnt = 0
            for pid in candidates:
                if max_conc > 0 and cnt >= slots:
                    break
                if self._start_autopilot_worker_locked(pid):
                    cnt += 1
            return cnt
        if lock is not None:
            with lock:
                launched = _fill()
        else:
            launched = _fill()
        if launched > 0 and hasattr(self, "_emit_js"):
            self._emit_js({"type": "toast", "text": f"Pool en direct : +{launched} compte(s) démarré(s).", "kind": "ok"})
        return launched

    def _apply_live_pool_and_worker_updates(
        self,
        *,
        prev_target_elo: int,
        prev_max_games: int,
        prev_max_conc: int,
        prev_smart: bool,
        prev_smart_max: Optional[int] = None,
        prev_auto_pub: bool,
        prev_winrate: int,
        prev_queue_on: bool,
        prev_excluded: set[str],
    ) -> None:
        """Apply target ELO, smart-quota mode, max games, concurrency, auto-publish, and pool exclusions live."""
        new_target_elo = int(getattr(self.cfg, "autopilot_target_elo", 2000) or 2000)
        new_max_games = int(getattr(self.cfg, "autopilot_max_games", 15) or 15)
        new_max_conc = max(0, int(getattr(self.cfg, "autopilot_max_concurrent", 0) or 0))
        new_smart = bool(getattr(self.cfg, "autopilot_smart_quota_allocation", True))
        new_smart_max = ChessAssistantWindow._smart_quota_max_elo(self)
        if prev_smart_max is None:
            prev_smart_max = new_smart_max
        new_auto_pub = bool(getattr(self.cfg, "autopilot_auto_publish_on_goal", True))
        new_winrate = int(getattr(self.cfg, "autopilot_target_winrate", 100) or 100)
        new_queue_on = bool(getattr(self.cfg, "autopilot_queue_enabled", False))
        new_excluded = {str(x).strip() for x in (getattr(self.cfg, "autopilot_pool_excluded", []) or []) if str(x).strip()}

        # 1. Auto-publish disabled live -> cancel pending 60s timers immediately
        if prev_auto_pub and not new_auto_pub:
            timers = getattr(self, "_auto_publish_timers", None)
            if isinstance(timers, dict) and timers:
                for tmr in list(timers.values()):
                    try:
                        tmr.cancel()
                    except Exception:
                        pass
                timers.clear()
                if hasattr(self, "_emit_js"):
                    self._emit_js({"type": "toast", "text": "Mise en vente auto désactivée (publications en attente annulées).", "kind": "info"})

        workers = getattr(self, "_autopilot_workers", {}) or {}
        pending = getattr(self, "_pending_queue_launches", None)
        manual_stopped = getattr(self, "_pool_manual_stopped", None)
        advanced = getattr(self, "_queue_advanced_for", None)
        ap_states = getattr(self, "_ap_states", None)
        assigned_map = getattr(self, "_pool_assigned_targets", None)

        # 2. Live pool exclusions / re-inclusions
        newly_excluded = new_excluded - prev_excluded
        newly_included = prev_excluded - new_excluded
        for pid in newly_excluded:
            if isinstance(pending, set):
                pending.discard(pid)
            w = workers.get(pid)
            if w is not None and getattr(getattr(w, "state", None), "running", False):
                if isinstance(manual_stopped, set):
                    manual_stopped.add(pid)
                phase = str(getattr(w.state, "phase", "") or "")
                in_live = phase in ("playing", "recovering")
                if in_live and hasattr(w, "request_stop_after_game"):
                    w.request_stop_after_game()
                    if hasattr(self, "_on_autopilot_log"):
                        self._on_autopilot_log(pid, "Retiré du Pool en direct : s'arrêtera après la partie en cours.", "warn")
                elif hasattr(w, "stop"):
                    w.stop()
                    if hasattr(self, "_on_autopilot_log"):
                        self._on_autopilot_log(pid, "Retiré du Pool en direct : arrêté immédiatement.", "warn")
                if isinstance(ap_states, dict):
                    ap_states[pid] = w.state.to_dict() if hasattr(w.state, "to_dict") else ap_states.get(pid, {})
        for pid in newly_included:
            if isinstance(manual_stopped, set):
                manual_stopped.discard(pid)
            if isinstance(advanced, set):
                advanced.discard(pid)

        # 3. Live updates on already-running workers (target ELO / smart quotas / max games / winrate)
        smart_max_changed = (new_smart_max != prev_smart_max)
        elo_or_mode_changed = (new_target_elo != prev_target_elo) or (new_smart != prev_smart) or smart_max_changed
        games_changed = (new_max_games != prev_max_games)
        winrate_changed = (new_winrate != prev_winrate)
        if elo_or_mode_changed:
            # Unlock any ready/done profiles that may now have a higher target (e.g., 2000 -> Auto <= 2400)
            pending_timers = set((getattr(self, "_auto_publish_timers", None) or {}).keys()) | set(getattr(self, "_auto_publish_inflight", None) or set())
            if isinstance(advanced, set):
                advanced.difference_update(set(advanced) - pending_timers)
            if isinstance(ap_states, dict):
                for pid_k, pst in list(ap_states.items()):
                    if not isinstance(pst, dict) or pst.get("running") or pid_k in pending_timers:
                        continue
                    if str(pst.get("phase") or "") == "done":
                        pst["phase"] = "idle"
                        if isinstance(assigned_map, dict):
                            assigned_map.pop(pid_k, None)
                        if hasattr(self, "_emit_js"):
                            self._emit_js({"type": "autopilot_state", "profile_id": pid_k, "state": pst, "states": {pid_k: pst}})

        if elo_or_mode_changed or games_changed or winrate_changed:
            for pid, w in list(workers.items()):
                st = getattr(w, "state", None)
                if st is None or not getattr(st, "running", False):
                    continue
                wcfg = getattr(w, "cfg", None)
                changed_worker = False
                if elo_or_mode_changed:
                    if not new_smart:
                        eff_elo = int(new_target_elo)
                        if isinstance(assigned_map, dict):
                            assigned_map.pop(pid, None)
                        if hasattr(w, "set_primary_target_elo"):
                            w.set_primary_target_elo(eff_elo)
                        else:
                            st.target_elo = eff_elo
                            if wcfg is not None:
                                wcfg.autopilot_target_elo = eff_elo
                        if hasattr(self, "_on_autopilot_log"):
                            self._on_autopilot_log(pid, f"Objectif ELO mis à jour en direct : {eff_elo} ELO (manuel).", "info")
                        changed_worker = True
                    elif (
                        (not prev_smart)
                        or (not isinstance(assigned_map, dict))
                        or (pid not in assigned_map)
                        or (smart_max_changed and int((assigned_map or {}).get(pid) or st.target_elo or 0) > new_smart_max)
                    ):
                        uname = str(getattr(st, "username", "") or "").strip()
                        assigned_elo, br_key = ChessAssistantWindow._assign_smart_target_for_profile(self, pid, uname)
                        if assigned_map is None:
                            self._pool_assigned_targets = {}
                            assigned_map = self._pool_assigned_targets
                        assigned_map[pid] = int(assigned_elo)
                        if hasattr(w, "set_primary_target_elo"):
                            w.set_primary_target_elo(int(assigned_elo))
                        else:
                            st.target_elo = int(assigned_elo)
                            if wcfg is not None:
                                wcfg.autopilot_target_elo = int(assigned_elo)
                        br_lbl = f"{br_key}+" if int(br_key or 0) >= 2400 else f"{br_key}–{int(br_key) + 99}"
                        if hasattr(self, "_on_autopilot_log"):
                            self._on_autopilot_log(pid, f"Objectif ELO basculé en direct (quotas) : {assigned_elo} ELO — tranche {br_lbl}", "info")
                        changed_worker = True
                if games_changed:
                    st.max_games = int(new_max_games)
                    if wcfg is not None:
                        wcfg.autopilot_max_games = int(new_max_games)
                    if hasattr(self, "_on_autopilot_log"):
                        self._on_autopilot_log(pid, f"Max parties mis à jour en direct : {new_max_games}.", "info")
                    changed_worker = True
                if winrate_changed:
                    st.target_winrate = int(new_winrate)
                    if wcfg is not None:
                        wcfg.autopilot_target_winrate = int(new_winrate)
                    changed_worker = True
                if changed_worker:
                    if hasattr(w, "_emit_state"):
                        try:
                            w._emit_state()
                        except Exception:
                            pass
                    if isinstance(ap_states, dict) and hasattr(st, "to_dict"):
                        st_dict = st.to_dict()
                        ap_states[pid] = st_dict
                        if hasattr(self, "_emit_js"):
                            self._emit_js({"type": "autopilot_state", "profile_id": pid, "state": st_dict, "states": {pid: st_dict}})

        # 4. Live concurrency changes
        pool_live = bool(getattr(self, "_pool_active", False))
        eff_conc = ChessAssistantWindow._effective_max_concurrent(self)
        if new_max_conc != prev_max_conc and eff_conc > 0 and prev_max_conc != eff_conc:
            running_cnt = sum(1 for w in workers.values() if getattr(getattr(w, "state", None), "running", False))
            if isinstance(pending, set):
                while len(pending) > max(0, eff_conc - running_cnt):
                    pending.pop()
            if pool_live and (prev_max_conc == 0 or eff_conc < prev_max_conc) and running_cnt > eff_conc:
                if hasattr(self, "_emit_js"):
                    self._emit_js({
                        "type": "toast",
                        "text": f"Simultanés réduit à {eff_conc} : les parties en cours finiront sans être renouvelées.",
                        "kind": "info",
                    })
        if pool_live and new_queue_on and not getattr(self, "_pool_stopping", False):
            need_fill = bool(
                newly_included
                or (new_max_conc != prev_max_conc and (new_max_conc == 0 or new_max_conc > prev_max_conc))
                or (new_queue_on and not prev_queue_on)
            )
            if need_fill:
                ChessAssistantWindow._fill_pool_slots_if_active(self)

    def reset_game_stats(self) -> None:
        self.tracker.reset()
        self._last_emitted_sig = None
        self._emit_js(
            {
                "type": "game_state",
                "payload": {
                    "side_label": "Historique réinitialisé",
                    "opening_eco": "",
                    "opening_name": "",
                    "opening_label": "Ouverture non identifiée",
                    "my_clock_str": "",
                    "opp_clock_str": "",
                    "current_meaning": "En attente",
                    "current_class": "",
                    "current_eval_str": "0.00",
                    "my_moves_count": 0,
                    "accuracy_pct": None,
                    "opp_accuracy_pct": None,
                    "avg_note_10": None,
                    "verdict_global": "Nouvelle analyse prête",
                    "breakdown": {"best": 0, "good": 0, "inacc": 0, "err": 0},
                    "history": [],
                },
            }
        )
        self._emit_js({"type": "toast", "text": "Historique réinitialisé", "kind": "info"})

    def export_pgn(self) -> None:
        if not self.tracker.game_history and not self.tracker.last_san_moves:
            self._emit_js({"type": "toast", "text": "Aucun coup à exporter pour l'instant", "kind": "warn"})
            return
        pgn_text = self.tracker.export_pgn(self._last_my_color)
        cb = QApplication.clipboard()
        if cb is not None:
            cb.setText(pgn_text)
        self._emit_js({"type": "toast", "text": "PGN annoté copié dans le presse-papiers", "kind": "ok"})

    def copy_fen(self) -> None:
        board = self._last_board_polled or self.tracker.prev_board
        if board is None:
            self._emit_js({"type": "toast", "text": "Aucune position active à copier", "kind": "warn"})
            return
        cb = QApplication.clipboard()
        if cb is not None:
            cb.setText(board.fen())
        self._emit_js({"type": "toast", "text": "FEN copié dans le presse-papiers", "kind": "ok"})

    def copy_archived_pgn(self, game_file: str) -> None:
        rel = (game_file or "").strip().lstrip("/\\")
        games_dir = (BASE_DIR / "history" / "games").resolve()
        target = (BASE_DIR / "history" / rel).resolve()
        if not rel or not str(target).startswith(str(games_dir)) or not target.is_file():
            self._emit_js({"type": "toast", "text": "Archive introuvable", "kind": "warn"})
            return
        try:
            rec = json.loads(target.read_text(encoding="utf-8"))
            pgn = str(rec.get("pgn") or "").strip()
            if not pgn:
                self._emit_js({"type": "toast", "text": "Aucun PGN enregistré", "kind": "warn"})
                return
            cb = QApplication.clipboard()
            if cb is not None:
                cb.setText(pgn)
            self._emit_js({"type": "toast", "text": "PGN de la partie copié dans le presse-papiers", "kind": "ok"})
        except Exception:
            self._emit_js({"type": "toast", "text": "Lecture PGN impossible", "kind": "error"})

    def preview_move(self, uci: str) -> None:
        self.overlay.set_preview_move(uci)

    def install_maia_async(self, model_name: str) -> None:
        def _run() -> None:
            try:
                _, w_path = install_maia_pack(
                    model_name,
                    lambda msg: self._safe_emit(self.signals.status_msg, msg, "scanning"),
                )
                self.cfg.lc0_weights = str(w_path)
                _persist_win_config(self)
                self._emit_js({"type": "maia_installed", "path": str(w_path), "model": model_name})
                self._safe_emit(self.signals.status_msg, f"Lc0 + {model_name} GPU prêts", "connected")
            except Exception as exc:
                self._emit_js({"type": "toast", "text": f"Échec installation Maia : {exc}", "kind": "error"})
                self._safe_emit(self.signals.status_msg, "Installation Maia échouée", "error")

        threading.Thread(target=_run, daemon=True).start()

    def _reconcile_history_bg(self, username: str = "") -> None:
        uname = (username or self.cfg.chesscom_username or "").strip()
        if not uname or getattr(self, "_stop_worker", False):
            return
        try:
            if self.tracker.reconcile_with_chesscom(uname) > 0:
                self._last_emitted_sig = None
        except Exception:
            pass

    def refresh_account_badges_async(self, force: bool = False, target_username: str = "") -> None:
        sale_map = self._build_sale_statuses()
        if target_username.strip():
            work_items = [(target_username.strip(), False)]
        else:
            normalize_browser_profiles(self.cfg, BASE_DIR)
            raw_items: list[tuple[str, bool, int]] = []
            for p in self.cfg.browser_profiles:
                uname = str(p.get("username") or "").strip()
                if not uname:
                    continue
                pid = str(p.get("id") or "default")
                st = str(sale_map.get(pid) or "")
                is_low_prio = st == "sold"
                ttl_override = 60.0 if st == "listed" else (600.0 if is_low_prio else 120.0)
                with self._badges_lock:
                    cached = self._account_badges.get(uname.lower())
                    if cached and cached.get("banned"):
                        is_low_prio = True
                        ttl_override = 600.0
                raw_items.append((uname, ttl_override, 1 if is_low_prio else 0))
            raw_items.sort(key=lambda x: x[2])
            work_items = [(u, ttl) for (u, ttl, _) in raw_items]
        if not work_items:
            return

        def _fetch_one(item: tuple[str, float | bool]) -> bool:
            uname, ttl_arg = item
            key = uname.lower()
            ttl = 120.0 if isinstance(ttl_arg, bool) and not ttl_arg else (600.0 if isinstance(ttl_arg, bool) else float(ttl_arg))
            now = time.monotonic()
            with self._badges_lock:
                last_ts = self._badges_fetched_at.get(key, 0.0)
                if not force and (now - last_ts) < ttl and key in self._account_badges:
                    return False

            known_ratings: dict[str, int] = {}
            live_hints = getattr(self, "_live_rating_hints", None) or {}
            for m_cat in ("blitz", "bullet", "rapid"):
                h_val = ChessAssistantWindow._extract_live_rating_hint(live_hints, key, m_cat, max_age_s=3600.0)
                if h_val > 0:
                    known_ratings[m_cat] = max(known_ratings.get(m_cat, 0), h_val)
            matching_pids: list[str] = []
            for p_item in getattr(self.cfg, "browser_profiles", []) or []:
                if str(p_item.get("username") or "").strip().lower() == key:
                    pid_m = str(p_item.get("id") or "")
                    if pid_m:
                        matching_pids.append(pid_m)
                    ap_s = (getattr(self, "_ap_states", None) or {}).get(pid_m) or {}
                    v_map = ap_s.get("verified_ratings") if isinstance(ap_s.get("verified_ratings"), dict) else {}
                    for m_cat in ("blitz", "bullet", "rapid"):
                        vr = v_map.get(m_cat)
                        if isinstance(vr, int) and vr > 0:
                            known_ratings[m_cat] = max(known_ratings.get(m_cat, 0), vr)
                    if ap_s.get("phase") == "done" and not ap_s.get("running"):
                        ap_tc = str(ap_s.get("time_control") or "")
                        ap_cat = TIME_CONTROL_META.get(ap_tc, {}).get("category", "blitz")
                        ap_r = int(ap_s.get("current_rating") or 0)
                        if ap_r > 0:
                            known_ratings[ap_cat] = max(known_ratings.get(ap_cat, 0), ap_r)
            vault_obj = getattr(getattr(self, "_sale_server", None), "vault", None)
            if vault_obj is not None and matching_pids:
                for pid_m in matching_pids:
                    try:
                        v_acc = vault_obj.get_account(pid_m) or {}
                    except Exception:
                        v_acc = {}
                    for m_cat, v_key in (("blitz", "blitz_elo"), ("bullet", "bullet_elo"), ("rapid", "rapid_elo")):
                        vr = v_acc.get(v_key)
                        if isinstance(vr, int) and vr > 0:
                            known_ratings[m_cat] = max(known_ratings.get(m_cat, 0), vr)

            prefer_web = bool(target_username.strip())
            try:
                badge = fetch_chesscom_account_badge(uname, include_web_stats=prefer_web)
            except TypeError:
                badge = fetch_chesscom_account_badge(uname)

            if (
                not prefer_web
                and not badge.get("banned")
                and known_ratings
                and any(int((badge.get("ratings") or {}).get(mc) or 0) < mv for mc, mv in known_ratings.items())
            ):
                try:
                    web_badge = fetch_chesscom_account_badge(uname, include_web_stats=True)
                    if isinstance(web_badge, dict) and (web_badge.get("banned") or web_badge.get("ratings")):
                        badge = web_badge
                except TypeError:
                    pass
                except Exception:
                    pass

            with self._badges_lock:
                prev = self._account_badges.get(key) or {}
                if prev.get("manual_ban"):
                    badge["banned"] = True
                    badge["manual_ban"] = True
                # Preserve last known ratings if a transient API timeout returned empty modes
                if not badge.get("banned") and not badge.get("modes") and prev.get("modes"):
                    badge["modes"] = list(prev.get("modes") or [])
                    badge["ratings"] = dict(prev.get("ratings") or {})
                    badge["cached"] = True
                # Protect all live/verified/vault mode ratings when /callback/member/stats did not verify live truth
                if not badge.get("banned") and known_ratings and not badge.get("profile_verified"):
                    cur_ratings = dict(badge.get("ratings") or {})
                    cur_counts = dict(badge.get("game_counts") or {})
                    protected = False
                    for m_cat, known_val in known_ratings.items():
                        api_val = cur_ratings.get(m_cat)
                        if known_val > 0 and (api_val is None or int(api_val or 0) < known_val):
                            cur_ratings[m_cat] = int(known_val)
                            if int(cur_counts.get(m_cat) or 0) <= 0:
                                cur_counts[m_cat] = 1
                            protected = True
                    if protected:
                        badge["ratings"] = cur_ratings
                        if cur_counts:
                            badge["game_counts"] = cur_counts
                        badge["modes"] = [
                            {"code": m_code, "label": m_lbl, "rating": int(cur_ratings[m_key])}
                            for m_key, m_code, m_lbl in (("blitz", "B", "Blitz"), ("bullet", "Bu", "Bullet"), ("rapid", "R", "Rapide"))
                            if isinstance(cur_ratings.get(m_key), int) and cur_ratings[m_key] > 0
                        ]
                        badge["live_protected"] = True
                self._account_badges[key] = badge
                self._badges_fetched_at[key] = time.monotonic()
            return True

        def _run() -> None:
            changed = False
            last_emit = 0.0
            newly_banned: list[tuple[str, str]] = []
            with concurrent.futures.ThreadPoolExecutor(max_workers=4) as pool:
                for ok, item in zip(pool.map(_fetch_one, work_items), work_items):
                    if ok:
                        changed = True
                        now_m = time.monotonic()
                        if (now_m - last_emit) >= 0.8:
                            with self._badges_lock:
                                payload = dict(self._account_badges)
                            self._emit_js({"type": "account_badges", "badges": payload})
                            last_emit = now_m
                    if getattr(self, "_stop_worker", False):
                        break
                    uname_chk = item[0].lower()
                    with self._badges_lock:
                        b_cur = self._account_badges.get(uname_chk) or {}
                    if b_cur.get("banned") and not b_cur.get("manual_ban"):
                        newly_banned.append((uname_chk, str(b_cur.get("status") or "chesscom_closed")))
            if changed:
                with self._badges_lock:
                    payload = dict(self._account_badges)
                self._emit_js({"type": "account_badges", "badges": payload})
            for uname_low, ban_reason in newly_banned:
                prof = next(
                    (p for p in self.cfg.browser_profiles if str(p.get("username") or "").strip().lower() == uname_low),
                    None,
                )
                if not prof:
                    continue
                pid = str(prof.get("id") or "")
                v_rec = self._sale_server.vault.get_account(pid, uname_low)
                w = self._autopilot_workers.get(pid)
                if (
                    not v_rec.get("banned")
                    or str(v_rec.get("status") or "").lower() == "listed"
                    or (w is not None and w.state.running)
                ):
                    self.signals.ban_detected.emit(pid, ban_reason)

        threading.Thread(target=_run, daemon=True).start()

    def check_listed_bans_async(self) -> None:
        """
        Lightweight periodic watchdog (every 45s) checking ONLY active Eldorado `listed` accounts
        on Chess.com so any newly banned listing is deleted/paused immediately.
        """
        if getattr(self, "_stop_worker", False) or getattr(self, "_listed_ban_busy", False):
            return
        sale_server = getattr(self, "_sale_server", None)
        if sale_server is None or not hasattr(sale_server, "vault"):
            return
        self._listed_ban_busy = True

        def _scan() -> None:
            try:
                vault_accs = sale_server.vault.snapshot().get("accounts") or {}
                prof_by_id = {str(p.get("id") or ""): p for p in (self.cfg.browser_profiles or []) if isinstance(p, dict)}
                targets: list[tuple[str, str]] = []
                for pid, rec in vault_accs.items():
                    if not isinstance(rec, dict):
                        continue
                    st = str(rec.get("status") or "").lower()
                    if st == "sold":
                        continue
                    if st != "listed" and not (rec.get("banned") and str(rec.get("offer_id") or "").strip()):
                        continue
                    if rec.get("banned"):
                        # Half-cleaned listed+banned or leftover offer_id -> trigger removal right away
                        self.signals.ban_detected.emit(str(pid), str(rec.get("banned_reason") or "chesscom_closed"))
                        continue
                    prof = prof_by_id.get(str(pid)) or {}
                    uname = str(prof.get("username") or rec.get("username") or "").strip()
                    if uname:
                        targets.append((str(pid), uname))
                if not targets:
                    return

                def _check_one(item: tuple[str, str]) -> tuple[str, str, dict]:
                    pid_i, uname_i = item
                    try:
                        b = fetch_chesscom_account_badge(uname_i, timeout=3.5) or {}
                    except Exception:
                        b = {}
                    return pid_i, uname_i, b

                changed = False
                banned_hits: list[tuple[str, str]] = []
                with concurrent.futures.ThreadPoolExecutor(max_workers=4) as pool:
                    for pid_i, uname_i, badge in pool.map(_check_one, targets):
                        if getattr(self, "_stop_worker", False):
                            break
                        if not isinstance(badge, dict) or not badge:
                            continue
                        key = uname_i.lower()
                        with self._badges_lock:
                            prev = self._account_badges.get(key) or {}
                            if prev.get("manual_ban"):
                                badge["banned"] = True
                                badge["manual_ban"] = True
                            self._account_badges[key] = badge
                            self._badges_fetched_at[key] = time.monotonic()
                            changed = True
                        if badge.get("banned"):
                            banned_hits.append((pid_i, str(badge.get("status") or "chesscom_closed")))

                if changed:
                    with self._badges_lock:
                        payload = dict(self._account_badges)
                    self._emit_js({"type": "account_badges", "badges": payload})
                for pid_hit, ban_reason in banned_hits:
                    self.signals.ban_detected.emit(pid_hit, ban_reason)
            finally:
                self._listed_ban_busy = False

        threading.Thread(target=_scan, daemon=True).start()

    def fetch_chesscom_stats_async(self, username: str = "") -> None:
        target_user = (username or self.cfg.chesscom_username or "").strip()[:40]
        if target_user and target_user != self.cfg.chesscom_username:
            self.cfg.chesscom_username = target_user
            _persist_win_config(self)

        def _run() -> None:
            data = fetch_chesscom_official_profile(target_user)
            self._emit_js({"type": "chesscom_profile", "payload": data})
            if target_user:
                self._reconcile_history_bg(target_user)

        threading.Thread(target=_run, daemon=True).start()

    def browse_weights(self) -> None:
        path, _ = QFileDialog.getOpenFileName(
            self,
            "Sélectionner un fichier de poids Lc0/Maia",
            str(WEIGHTS_DIR),
            "Weights (*.pb.gz *.gz);;All (*.*)",
        )
        if path:
            self._emit_js({"type": "weights_picked", "path": path})

    def _sync_tracker_context(self) -> None:
        m = self.cfg.mode.value if hasattr(self.cfg.mode, "value") else str(self.cfg.mode)
        self.tracker.set_engine_context(m, self.cfg.custom_elo, self.cfg.maia_hybrid, self.cfg.stealth_preset)
        self.tracker.play_mode = "auto_move_enabled" if self.cfg.auto_move else "manual_assisted"
        self.tracker.profile_id = self.cfg.active_browser_profile
        self.tracker.profile_username = self.cfg.chesscom_username

    def _schedule_save_config(self, delay_ms: int = 300) -> None:
        """Debounced, non-blocking settings persistence (falls back cleanly for test stubs)."""
        self._config_dirty = True
        tmr = getattr(self, "_save_config_timer", None)
        if tmr is not None and threading.current_thread() is threading.main_thread():
            tmr.start(max(50, int(delay_ms)))
        else:
            self._flush_save_config(sync=False)

    def _flush_save_config(self, sync: bool = False) -> None:
        """Write settings.json if dirty, either in a serialized background thread or synchronously."""
        if not getattr(self, "_config_dirty", False):
            return
        self._config_dirty = False
        cfg_snapshot = copy.deepcopy(self.cfg)
        lock = getattr(self, "_save_io_lock", None)

        def _write() -> None:
            if lock is not None:
                with lock:
                    save_config(cfg_snapshot, BASE_DIR)
            else:
                save_config(cfg_snapshot, BASE_DIR)

        if sync:
            _write()
        else:
            threading.Thread(target=_write, daemon=True).start()

    def _shutdown_cleanly(self) -> None:
        if self._cleaned_up:
            return
        self._cleaned_up = True
        self._running = False
        self._stop_worker = True
        self._creator_stop_event.set()
        self._cancel_delay_event.set()
        self._shutting_down = True
        for tmr in list(getattr(self, "_auto_publish_timers", {}).values()):
            try:
                tmr.cancel()
            except Exception:
                pass
        if hasattr(self, "_auto_publish_timers"):
            self._auto_publish_timers.clear()
        for tmr_attr in (
            "_archive_accuracy_timer",
            "_eldorado_orders_timer",
            "_save_config_timer",
            "_listed_ban_timer",
            "_keep_awake_timer",
        ):
            tmr = getattr(self, tmr_attr, None)
            if tmr is not None:
                try:
                    tmr.stop()
                except Exception:
                    pass
        guard = getattr(self, "_keep_awake_guard", None)
        if guard is not None:
            try:
                guard.release()
            except Exception:
                pass
        self._sync_tracker_context()
        self.tracker.archive_current_game()
        try:
            ctypes.windll.user32.UnregisterHotKey(int(self.winId()), self._PANIC_HOTKEY_ID)
        except Exception:
            pass
        if self.isVisible() and not self.isMinimized() and not self.testAttribute(Qt.WidgetAttribute.WA_DontShowOnScreen):
            pos = self.pos()
            self.cfg.window_x = pos.x()
            self.cfg.window_y = pos.y()
            self._config_dirty = True
        self._flush_save_config(sync=True)
        if hasattr(self, "tray"):
            self.tray.hide()
        if self._worker_thread.is_alive():
            self._worker_thread.join(timeout=0.6)
        for pid, w in list(self._autopilot_workers.items()):
            try:
                w.stop()
                w.join(timeout=1.5)
            except Exception:
                pass
            if w.state.headless:
                close_cdp_browser(f"http://127.0.0.1:{w._active_cdp_port}")
        try:
            self._remote_stream.stop()
        except Exception:
            pass
        try:
            self._sale_server.stop()
        except Exception:
            pass
        self.overlay.close()
        self.engines.close()
        try:
            _LOG_HANDLER.flush()
            _LOG_HANDLER.close()
        except Exception:
            pass

    def restart_app(self) -> None:
        self._force_quit = True
        self._shutdown_cleanly()

        exe = Path(sys.executable)
        if exe.name.lower() == "python.exe":
            pyw = exe.with_name("pythonw.exe")
            if pyw.is_file():
                exe = pyw
        flags = getattr(subprocess, "DETACHED_PROCESS", 0x8) | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0x200)
        subprocess.Popen(
            [str(exe), str(BASE_DIR / "app.py"), "--child", "--restarted"],
            cwd=str(BASE_DIR),
            creationflags=flags,
            close_fds=True,
        )
        QApplication.quit()

    def _start_github_checks(self) -> None:
        def _bg() -> None:
            try:
                had_sf = DEFAULT_STOCKFISH_PATH.is_file()
                if not had_sf or not DEFAULT_LC0_PATH.is_file():
                    ok_bin = ensure_engines_installed(
                        BASE_DIR,
                        status_cb=lambda txt: self._emit_js({"type": "toast", "text": txt, "kind": "info"}),
                    )
                    if ok_bin and not had_sf:
                        self._emit_js({"type": "toast", "text": "Moteurs Stockfish / Lc0 prêts !", "kind": "ok"})
            except Exception as exc:
                logging.warning("Vérification moteurs: %s", exc)
            try:
                upd = check_for_update(BASE_DIR)
                if upd:
                    self._safe_emit(self.signals.update_available, upd)
            except Exception as exc:
                logging.debug("Vérification mise à jour: %s", exc)

        threading.Thread(target=_bg, daemon=True).start()

    def _on_update_available(self, info: dict) -> None:
        remote = info.get("remote") or "?"
        local = info.get("local") or "?"
        self._emit_js({
            "type": "toast",
            "text": f"Mise à jour automatique v{local} → v{remote} en cours...",
            "kind": "info",
        })

        def _do_update() -> None:
            ok, msg = apply_update(BASE_DIR)
            self._safe_emit(self.signals.update_finished, ok, msg)

        threading.Thread(target=_do_update, daemon=True).start()

    def _on_update_finished(self, ok: bool, msg: str) -> None:
        if ok:
            self._emit_js({"type": "toast", "text": msg, "kind": "ok"})
            QTimer.singleShot(700, self.restart_app)
        else:
            QMessageBox.warning(self, "Mise à jour échouée", msg)

    def _get_profile_entry(self, profile_id: str) -> dict[str, str]:
        normalize_browser_profiles(self.cfg, BASE_DIR)
        for p in self.cfg.browser_profiles:
            if p.get("id") == profile_id:
                return p
        return self.cfg.browser_profiles[0]

    def _resolve_profile_dir(self, profile_id: str) -> Path:
        entry = self._get_profile_entry(profile_id)
        return (BASE_DIR / entry.get("dir", "browser_profile")).resolve()

    def _build_sale_statuses(self) -> dict[str, str]:
        out: dict[str, str] = {}
        try:
            accs = (self._sale_server.vault.snapshot() or {}).get("accounts", {})
            for pid, rec in accs.items():
                if isinstance(rec, dict) and rec.get("status"):
                    out[str(pid)] = str(rec["status"])
        except Exception:
            pass
        return out

    def _build_sale_details(self) -> dict[str, dict[str, str]]:
        out: dict[str, dict[str, str]] = {}
        try:
            accs = (self._sale_server.vault.snapshot() or {}).get("accounts", {})
            for pid, rec in accs.items():
                if not isinstance(rec, dict):
                    continue
                out[str(pid)] = {
                    "status": str(rec.get("status") or ""),
                    "order_id": str(rec.get("eldorado_order_id") or ""),
                    "sold_at": str(rec.get("sold_at") or rec.get("eldorado_sent_at") or ""),
                    "chess_email": str(rec.get("chess_email") or ""),
                    "listing_url": str(rec.get("last_listing_url") or ""),
                    "elo_tier": str(rec.get("elo_tier") or ""),
                    "refund_note": str(rec.get("refund_note") or ""),
                    "refund_delivered_at": str(rec.get("refund_delivered_at") or ""),
                    "banned": bool(rec.get("banned")),
                    "banned_reason": str(rec.get("banned_reason") or ""),
                    "g2g_status": str(rec.get("g2g_status") or "ready").strip().lower(),
                    "g2g_reserved": bool(rec.get("g2g_reserved")),
                    "g2g_tier": str(rec.get("g2g_tier") or ""),
                    "g2g_order_id": str(rec.get("g2g_order_id") or ""),
                    "g2g_listed_at": str(rec.get("g2g_listed_at") or ""),
                }
        except Exception:
            pass
        return out

    def _on_sale_statuses(self, statuses: dict) -> None:
        flat_statuses = statuses.get("statuses") if (isinstance(statuses, dict) and isinstance(statuses.get("statuses"), dict)) else (statuses or {})
        self._emit_js({
            "type": "sale_statuses",
            "statuses": flat_statuses,
            "details": self._build_sale_details(),
            "market_quotas": self._build_market_quotas_snapshot(),
        })
        self._emit_pool_state()
        self.emit_reserve_state()

    def ensure_eldorado_online_async(self) -> None:
        """Keep seller account switched Online on Eldorado while Chess Assistant Pro is running."""
        if getattr(self, "_shutting_down", False) or getattr(self, "_eldorado_online_busy", False):
            return
        sale_server = getattr(self, "_sale_server", None)
        api = getattr(sale_server, "api", None) if sale_server is not None else None
        if api is None or not hasattr(api, "switch_online"):
            return
        self._eldorado_online_busy = True

        def _run() -> None:
            try:
                res = api.switch_online()
                if res.get("ok") and not res.get("already_online"):
                    logging.info("Eldorado : compte passé En ligne automatiquement.")
                elif not res.get("ok") and not res.get("skipped"):
                    logging.debug("Eldorado switchOnline : %s", res.get("error"))
            except Exception as exc:
                logging.debug("Eldorado switchOnline exception : %s", exc)
            finally:
                self._eldorado_online_busy = False

        threading.Thread(target=_run, name="EldoradoKeepOnline", daemon=True).start()

    def sync_eldorado_orders_async(self, manual: bool = False) -> None:
        tok_st = self._sale_server.api.token_status()
        if not tok_st.get("has_credentials"):
            if manual:
                self._emit_js({"type": "toast", "text": "Renseigne d'abord tes clés API Eldorado dans Vente.", "kind": "warn"})
            return

        def _run() -> None:
            res = self._sale_server.sync_eldorado_orders()
            try:
                self.check_listed_bans_async()
            except Exception:
                pass
            if manual:
                if res.get("ok"):
                    cnt = int(res.get("updated_count") or 0)
                    txt = f"Commandes Eldorado : {cnt} nouveau(x) compte(s) vendu(s)." if cnt else "Commandes Eldorado à jour (aucune nouvelle vente)."
                    self._emit_js({"type": "toast", "text": txt, "kind": "ok" if cnt else "info"})
                else:
                    self._emit_js({"type": "toast", "text": f"Synchro commandes : {res.get('error') or 'erreur'}", "kind": "error"})

        threading.Thread(target=_run, daemon=True).start()

    def _emit_browser_profiles(self) -> None:
        self._emit_js(
            {
                "type": "browser_profiles",
                "active": self.cfg.active_browser_profile,
                "autopilot_profile_id": self.cfg.autopilot_profile_id,
                "profiles": self.cfg.browser_profiles,
                "chesscom_username": self.cfg.chesscom_username,
                "sale_statuses": self._build_sale_statuses(),
                "sale_details": self._build_sale_details(),
            }
        )

    def _on_username_detected_for_profile(self, profile_id_hint: str, detected_user: str) -> None:
        self._on_username_detected(detected_user, profile_id_hint=profile_id_hint)

    def _on_auto_launch_profile(self, profile_id: str) -> None:
        pid = str(profile_id or "").strip()
        if not pid:
            return
        w = self._autopilot_workers.get(pid)
        if w is not None and w.state.running:
            return
        self.toggle_autopilot(pid)

    def _on_manual_login_verified(self, profile_id: str, username: str) -> None:
        pid = str(profile_id or "").strip()
        uname = str(username or "").strip()
        if not pid:
            return
        if uname:
            self._on_username_detected(uname, profile_id_hint=pid)
        st = self._ap_states.get(pid)
        if isinstance(st, dict) and not st.get("running") and st.get("phase") == "error":
            st["phase"] = "idle"
            st["status"] = "Vérifié et connecté"
            self._emit_js({"type": "autopilot_state", "profile_id": pid, "state": dict(st), "states": {pid: dict(st)}})
        self._queue_advanced_for.discard(pid)
        try:
            self._sale_server.reserve.update_queue_progress(
                profile_id=pid,
                chess_username=uname,
                queue_state=QUEUE_IDLE,
            )
        except Exception:
            pass
        launched = False
        with self._pool_lock:
            self._pool_manual_stopped.discard(pid)
            self._pending_queue_launches.discard(pid)
            err_blk = getattr(self, "_pool_error_blocked", None)
            if isinstance(err_blk, set):
                err_blk.discard(pid)
            ChessAssistantWindow._clear_pool_cooldown(self, pid)
            pool_already_active = any(w.state.running for w in self._autopilot_workers.values())
            if (
                getattr(self.cfg, "autopilot_queue_enabled", False)
                and pool_already_active
                and not getattr(self, "_pool_stopping", False)
            ):
                running_cnt = sum(1 for w in self._autopilot_workers.values() if w.state.running) + len(self._pending_queue_launches)
                max_conc = ChessAssistantWindow._effective_max_concurrent(self)
                if (max_conc <= 0) or (running_cnt < max_conc):
                    existing = self._autopilot_workers.get(pid)
                    if existing is None or not existing.state.running:
                        launched = self._start_autopilot_worker_locked(pid)
        self._emit_pool_state()
        disp = uname or self._get_profile_entry(pid).get("label") or pid
        self._emit_js({
            "type": "toast",
            "text": f"✅ {disp} vérifié et connecté" + (" — Autopilot relancé !" if launched else " — prêt dans la file !"),
            "kind": "ok",
        })

    def _on_username_detected(self, detected_user: str, profile_id_hint: str = "") -> None:
        uname = (detected_user or "").strip()[:40]
        if not is_valid_chess_username(uname):
            return
        normalize_browser_profiles(self.cfg, BASE_DIR)
        target_entry = None
        hint_pid = str(profile_id_hint or "").strip()
        if hint_pid:
            target_entry = next((p for p in self.cfg.browser_profiles if p.get("id") == hint_pid), None)
        if target_entry is None:
            try:
                port = int(self.cfg.cdp_url.rsplit(":", 1)[-1].split("/")[0])
            except Exception:
                port = 9229
            running_dir = get_running_cdp_user_data_dir(port)
            if running_dir is not None:
                for p in self.cfg.browser_profiles:
                    if (BASE_DIR / p.get("dir", "")).resolve() == running_dir:
                        target_entry = p
                        break
        if target_entry is None:
            return

        pid = str(target_entry.get("id") or "")
        registered = target_entry.get("username") or ""
        if registered and registered.casefold() != uname.casefold():
            return
        if any(p["id"] != target_entry["id"] and (p.get("username") or "").casefold() == uname.casefold()
               for p in self.cfg.browser_profiles):
            return

        changed = False
        if (target_entry.get("username") or "").lower() != uname.lower():
            target_entry["username"] = uname
            changed = True
        if target_entry.get("id") == self.cfg.active_browser_profile and self.cfg.chesscom_username.lower() != uname.lower():
            self.cfg.chesscom_username = uname
            changed = True

        # Always keep SellerVault & EmailReserveStore linked when a profile's Chess.com username resolves
        vault_updated = False
        sale_srv = getattr(self, "_sale_server", None)
        if sale_srv is not None and pid:
            try:
                v_acc = sale_srv.vault.get_account(pid, uname)
                res_entry = sale_srv.reserve.get_entry_by_profile_or_username(pid, uname)
                if res_entry is None and v_acc.get("reserve_id"):
                    res_entry = sale_srv.reserve.get_entry(int(v_acc["reserve_id"]))
                if res_entry is None and v_acc.get("chess_email"):
                    res_entry = sale_srv.reserve.get_entry_by_email(str(v_acc["chess_email"]))
                if res_entry is not None:
                    linked_to_pid = (
                        str(res_entry.get("profile_id") or "") == pid
                        or int(v_acc.get("reserve_id") or 0) == int(res_entry.get("id") or 0)
                        or (
                            bool(v_acc.get("chess_email"))
                            and str(v_acc.get("chess_email") or "").strip().lower() == str(res_entry.get("email") or "").strip().lower()
                        )
                    )
                    recoverable = (
                        res_entry.get("status") in ("in_progress", "available")
                        or (
                            res_entry.get("status") == "failed"
                            and str(res_entry.get("failure_reason") or "") in (
                                "registration_timeout",
                                "cancelled_by_user",
                                "profile_deleted",
                                "stale_in_progress_timeout",
                            )
                        )
                        or not str(res_entry.get("chess_username") or "").strip()
                    )
                    if linked_to_pid and recoverable:
                        sale_srv.creator.confirm_created(
                            entry_id=int(res_entry["id"]),
                            profile_id=pid,
                            chess_username=uname,
                        )
                        vault_updated = True
                if not vault_updated and isinstance(v_acc, dict) and v_acc:
                    if str(v_acc.get("username") or "").strip().lower() != uname.lower():
                        sale_srv.vault.save_account(pid, {
                            "username": uname,
                            "status": v_acc.get("status") or "ready",
                        })
                        vault_updated = True
            except Exception:
                pass

        if changed or vault_updated:
            _persist_win_config(self)
            self._emit_browser_profiles()
            self._auto_fetched_chesscom = True
            self.fetch_chesscom_stats_async(uname)
            self.refresh_account_badges_async(force=True, target_username=uname)
            if vault_updated:
                self._emit_js({
                    "type": "sale_statuses",
                    "statuses": self._build_sale_statuses(),
                    "details": self._build_sale_details(),
                })
                self.emit_reserve_state()

    def select_browser_profile(self, profile_id: str) -> None:
        entry = self._get_profile_entry(profile_id)
        pid = entry["id"]
        self.cfg.active_browser_profile = pid
        self.cfg.autopilot_profile_id = pid
        uname = entry.get("username") or ""
        if uname:
            self.cfg.chesscom_username = uname
            self._auto_fetched_chesscom = False
            self.fetch_chesscom_stats_async(uname)
        else:
            self.cfg.chesscom_username = ""
            self._emit_js({"type": "chesscom_profile", "payload": {"ok": False, "username": "", "error": "Connecte un compte sur ce profil pour voir ses stats."}})
        _persist_win_config(self)
        self._emit_browser_profiles()

    def _ensure_worker_alive(self) -> None:
        if not self._worker_thread.is_alive() and not self._stop_worker:
            self._worker_thread = threading.Thread(target=self._browser_and_poll_loop, daemon=True)
            self._worker_thread.start()

    def launch_browser_profile(self, profile_id: str = "", url_override: str = "", manual_only: bool = False) -> None:
        self._ensure_worker_alive()
        target_id = profile_id or self.cfg.active_browser_profile
        self.select_browser_profile(target_id)
        entry = self._get_profile_entry(target_id)
        prof_dir = self._resolve_profile_dir(target_id)
        is_virgin = (target_id != "default" and not entry.get("username") and not (prof_dir / "Default").exists())
        ap_err = (self._ap_states.get(target_id) or {}).get("phase") == "error"
        should_auto_close = (not manual_only) and bool(is_virgin or ap_err)
        url = url_override or ("https://www.chess.com/login" if (is_virgin or ap_err) else "https://www.chess.com/play/online")
        creds = self._lookup_profile_credentials(target_id, str(entry.get("username") or "")) if target_id != "default" else {}
        login_id = str(creds.get("chess_login") or creds.get("chess_email") or creds.get("email") or "").strip()
        login_pw = str(creds.get("chess_password") or "")
        disp = entry.get("username") or entry.get("label") or target_id
        logging.info(
            "Ouverture manuelle Chrome demandée : profile=%s (%s) | url=%s | manual_only=%s | auto_close=%s",
            target_id, disp, url, manual_only, should_auto_close,
        )
        self._emit_status(f"Ouverture Chrome ({disp})...", "connected")
        self._pending_manual_login_pid = target_id if should_auto_close else ""
        self._cmd_queue.put(("launch_profile", json.dumps({
            "url": url,
            "dir": str(prof_dir),
            "profile_id": target_id,
            "login": login_id,
            "password": login_pw,
            "auto_close_on_login": should_auto_close,
        })))

    def create_browser_profile(self) -> None:
        normalize_browser_profiles(self.cfg, BASE_DIR)
        used = {p["id"] for p in self.cfg.browser_profiles}
        idx = 2
        while f"acc_{idx}" in used:
            idx += 1
        new_id = f"acc_{idx}"
        entry = {
            "id": new_id,
            "label": f"Compte #{idx}",
            "dir": f"browser_profiles/{new_id}",
            "username": "",
        }
        self.cfg.browser_profiles.append(entry)
        self.cfg.active_browser_profile = new_id
        _persist_win_config(self)
        self._emit_browser_profiles()
        self._emit_js({"type": "toast", "text": f"Nouveau profil créé ({entry['label']}) — connecte ton compte sur Chess.com", "kind": "ok"})
        self.launch_browser_profile(new_id, url_override="https://www.chess.com/login")

    def delete_browser_profile(self, profile_id: str) -> None:
        if not profile_id or profile_id == "default":
            self._emit_js({"type": "toast", "text": "Le compte principal ne peut pas être supprimé", "kind": "warn"})
            return
        normalize_browser_profiles(self.cfg, BASE_DIR)
        entry = next((p for p in self.cfg.browser_profiles if p.get("id") == profile_id), None)
        if entry is None:
            return
        target_dir = (BASE_DIR / entry.get("dir", "")).resolve()
        profiles_root = (BASE_DIR / "browser_profiles").resolve()

        # Stop active Autopilot worker and Chrome CDP owning this profile before deleting files
        worker = self._autopilot_workers.pop(profile_id, None)
        if worker is not None:
            try:
                if worker.state.running:
                    worker.stop()
                    worker.join(timeout=2.5)
            except Exception:
                pass
            if getattr(worker, "_active_cdp_port", 0):
                close_cdp_browser(f"http://127.0.0.1:{worker._active_cdp_port}")
        self._ap_states.pop(profile_id, None)
        self._ap_logs.pop(profile_id, None)
        self._queue_advanced_for.discard(profile_id)

        owning_port = _find_cdp_port_owning_dir(target_dir) if target_dir.is_dir() else None
        if owning_port:
            close_cdp_browser(f"http://127.0.0.1:{owning_port}")
            time.sleep(0.3)

        self.cfg.browser_profiles = [p for p in self.cfg.browser_profiles if p.get("id") != profile_id]
        if self.cfg.active_browser_profile == profile_id:
            self.select_browser_profile("default")
        else:
            _persist_win_config(self)
            self._emit_browser_profiles()

        try:
            self._sale_server.reserve.unlink_profile(profile_id)
            self._sale_server.vault.delete_profile(profile_id)
        except Exception:
            pass
        self._emit_js({
            "type": "sale_statuses",
            "statuses": self._build_sale_statuses(),
            "details": self._build_sale_details(),
        })
        self.emit_reserve_state()

        if str(target_dir).startswith(str(profiles_root)) and target_dir.is_dir():
            for _ in range(3):
                shutil.rmtree(target_dir, ignore_errors=True)
                if not target_dir.exists():
                    break
                time.sleep(0.25)
        self._emit_js({"type": "toast", "text": f"Profil {entry.get('username') or entry.get('label')} supprimé proprement", "kind": "info"})

    def _enrich_creator_status(self, raw_status: dict, entries: list[dict]) -> dict:
        creator = dict(raw_status or {})
        eid = int(creator.get("entry_id") or 0)
        matched = None
        if eid > 0:
            matched = next((e for e in entries if int(e.get("id") or 0) == eid), None)
            if matched is None:
                matched = self._sale_server.reserve.get_entry(eid)
        elif not self._creator_busy:
            matched = next((e for e in entries if e.get("status") == "in_progress"), None)
            if matched is not None and not creator.get("email"):
                creator["entry_id"] = int(matched.get("id") or 0)
                if not creator.get("stage") or creator.get("stage") == "idle":
                    creator["stage"] = "in_progress"
                if not creator.get("message"):
                    creator["message"] = f"Compte en cours de création pour {matched.get('email', '')}."
        if matched and eid > 0 and not (matched.get("email_password") or matched.get("chess_password")):
            full = self._sale_server.reserve.get_entry(eid)
            if isinstance(full, dict):
                matched = full
        if matched:
            creator.setdefault("entry_id", int(matched.get("id") or 0))
            for src_key, dst_key in (
                ("email", "email"),
                ("email_password", "email_password"),
                ("chess_password", "chess_password"),
                ("chess_username", "username"),
                ("mail_provider", "mail_provider"),
                ("mail_provider_url", "mail_provider_url"),
                ("profile_id", "profile_id"),
            ):
                if not creator.get(dst_key) and matched.get(src_key):
                    creator[dst_key] = matched.get(src_key)
        return creator

    def _build_reserve_snapshot(self, sync_vault: bool = True) -> dict:
        try:
            if sync_vault:
                sync_vault_into_reserve(self._sale_server.reserve, self._sale_server.vault)
            reserve = self._sale_server.reserve
            # Keep active, created, delivered & failed rows visible first even when 1000+ available rows exist,
            # followed by the next 80 available rows in reservation order (id ASC).
            if hasattr(reserve, "list_snapshot_entries"):
                entries = reserve.list_snapshot_entries(80, decrypt_secrets=False)
            else:
                all_entries = reserve.list_entries()
                in_prog = [r for r in all_entries if r.get("status") == "in_progress"]
                history_rows = [r for r in all_entries if r.get("status") not in ("available", "in_progress")]
                avail_rows = [r for r in all_entries if r.get("status") == "available"]
                avail_next = list(reversed(avail_rows[-80:]))
                entries = in_prog + history_rows + avail_next
            creator_eid = int((self._creator_status or {}).get("entry_id") or 0)
            reveal_ids = {
                int(row.get("id") or 0)
                for row in entries
                if str(row.get("status") or "") == "in_progress" and int(row.get("id") or 0) > 0
            }
            if creator_eid > 0:
                reveal_ids.add(creator_eid)
            if reveal_ids:
                revealed: dict[int, dict] = {}
                for eid in reveal_ids:
                    full = reserve.get_entry(eid)
                    if isinstance(full, dict):
                        revealed[int(full.get("id") or eid)] = full
                if revealed:
                    entries = [revealed.get(int(row.get("id") or 0), row) for row in entries]
            creator = self._enrich_creator_status(self._creator_status, entries)
            return {
                "stats": reserve.stats(),
                "entries": entries,
                "creator": creator,
                "busy": bool(self._creator_busy),
            }
        except Exception:
            return {"stats": {}, "entries": [], "creator": dict(self._creator_status), "busy": False}

    def emit_reserve_state(self) -> None:
        self._safe_emit(self.signals.reserve_state, self._build_reserve_snapshot())

    def emit_reserve_entry(self, entry_id: int) -> None:
        eid = int(entry_id or 0)
        if eid <= 0:
            return
        try:
            entry = self._sale_server.reserve.get_entry(eid)
        except Exception:
            entry = None
        if isinstance(entry, dict):
            self._emit_js({"type": "reserve_entry", "entry": entry})

    def _on_reserve_state(self, snap: dict) -> None:
        self._emit_js({"type": "reserve_state", "reserve": snap})

    def import_reserve_emails(self, raw_text: str) -> None:
        reserve = self._sale_server.reserve
        vault = self._sale_server.vault
        sync_vault_into_reserve(reserve, vault)
        payload_txt = str(raw_text or "")
        blocklist_txt = ""
        auto_verify = True
        if payload_txt.lstrip().startswith("{"):
            try:
                parsed = json.loads(payload_txt)
                if isinstance(parsed, dict) and ("raw_text" in parsed or "blocklist_text" in parsed):
                    payload_txt = str(parsed.get("raw_text") or "")
                    blocklist_txt = str(parsed.get("blocklist_text") or "")
                    if "auto_verify" in parsed:
                        auto_verify = bool(parsed.get("auto_verify"))
            except Exception:
                pass
        blk_res = {"quarantined_available": 0, "added": 0}
        if blocklist_txt.strip() and not payload_txt.strip():
            blk_res = reserve.add_blocklist(blocklist_txt)
            self._emit_js({
                "type": "toast",
                "text": (
                    f"Blocklist : +{blk_res['added']} règle(s), "
                    f"{blk_res['quarantined_available']} e-mail(s) dispo mis de côté."
                ),
                "kind": "ok",
            })
            self.emit_reserve_state()
            return
        res = reserve.import_text(
            payload_txt,
            existing_used_emails=collect_vault_used_emails(vault),
            blocklist_text=blocklist_txt,
        )
        parts = [
            f"+{res['added']} ajouté(s)",
            f"{res['skipped_duplicate']} doublon(s)",
            f"{res['skipped_invalid']} invalide(s)",
        ]
        if res.get("skipped_blocklist"):
            parts.append(f"{res['skipped_blocklist']} bloqué(s) par blocklist")
        has_unverified_tokens = bool(
            res.get("added", 0) > 0
            and any(
                self._sale_server.creator._is_verifiable_entry(e, include_password_only=False)
                for e in reserve.list_entries(status="available")
            )
        )
        summary = "Réserve : " + ", ".join(parts) + "."
        if auto_verify and has_unverified_tokens:
            summary += " Vérification auto des mails lancée…"
        self._emit_js({
            "type": "toast",
            "text": summary,
            "kind": "ok" if res["added"] > 0 else "info",
        })
        self.emit_reserve_state()
        if auto_verify and has_unverified_tokens:
            self.verify_reserve_tokens_async(auto_after_import=True)

    def _allocate_new_profile_entry(self) -> dict[str, str]:
        with self._profile_alloc_lock:
            normalize_browser_profiles(self.cfg, BASE_DIR)
            used = {p["id"] for p in self.cfg.browser_profiles}
            idx = 2
            while f"acc_{idx}" in used or (BASE_DIR / "browser_profiles" / f"acc_{idx}" / "Default").exists():
                idx += 1
            new_id = f"acc_{idx}"
            entry = {
                "id": new_id,
                "label": f"Compte #{idx}",
                "dir": f"browser_profiles/{new_id}",
                "username": "",
            }
            self.cfg.browser_profiles.append(entry)
            self.cfg.active_browser_profile = new_id
            self.cfg.autopilot_profile_id = new_id
            _persist_win_config(self)
            self._emit_browser_profiles()
            return entry

    def cancel_reserve_creation(self) -> None:
        self._creator_stop_event.set()
        self._creator_busy = False
        self._creator_batch_remaining = 0
        self._creator_auto_ap = False
        eid = int((self._creator_status or {}).get("entry_id") or 0)
        entry = self._sale_server.reserve.get_entry(eid) if eid > 0 else None
        if entry is None:
            in_prog = self._sale_server.reserve.list_entries(status="in_progress")
            entry = in_prog[0] if in_prog else None
        if entry and entry.get("status") == "in_progress":
            res = self._sale_server.creator.mark_attempt_failed(int(entry["id"]), "cancelled_by_user")
            pid = str((res or entry).get("profile_id") or "").strip()
            if pid and pid != "default":
                prof = next((p for p in self.cfg.browser_profiles if p.get("id") == pid), None)
                rel_dir = str((prof or {}).get("dir") or f"browser_profiles/{pid}")
                try:
                    port = _find_cdp_port_owning_dir((BASE_DIR / rel_dir).resolve())
                    if port:
                        close_cdp_browser(f"http://127.0.0.1:{port}")
                except Exception:
                    pass
                if prof and not prof.get("username"):
                    self.delete_browser_profile(pid)
        self._creator_status = {"stage": "idle", "message": "Création coupée par l'utilisateur."}
        self._emit_js({"type": "toast", "text": "Création de compte coupée.", "kind": "warn"})
        self.emit_reserve_state()

    def _resolve_proxy_for_profile(self, pid: str, explicit_proxy: str = "") -> str:
        if not bool(getattr(self.cfg, "autopilot_proxies_enabled", True)):
            return ""
        clean = normalize_chrome_proxy_server(str(explicit_proxy or ""))
        if clean:
            return clean
        entry = self._get_profile_entry(pid) if hasattr(self, "_get_profile_entry") else {}
        p_own = normalize_chrome_proxy_server(str((entry or {}).get("proxy") or ""))
        if p_own:
            return p_own
        pool = [
            normalize_chrome_proxy_server(str(x or ""))
            for x in (getattr(self.cfg, "autopilot_proxy_pool", []) or [])
        ]
        pool = [x for x in pool if x]
        if not pool:
            return ""
        digits = "".join(ch for ch in str(pid) if ch.isdigit())
        idx = int(digits) if digits else sum(ord(c) for c in str(pid))
        return pool[idx % len(pool)]

    @staticmethod
    def _creation_proxy_attempts(pool: list[str], first_proxy: str = "") -> list[str]:
        """Creation routes: first proxy, one other pool proxy, then the local IP."""
        cleaned: list[str] = []
        seen: set[str] = set()
        for raw in pool or []:
            item = normalize_chrome_proxy_server(str(raw or ""))
            if item and item not in seen:
                seen.add(item)
                cleaned.append(item)
        first = normalize_chrome_proxy_server(str(first_proxy or ""))
        attempts: list[str] = []
        if first:
            attempts.append(first)
            for item in cleaned:
                if item != first:
                    attempts.append(item)
                    break
        attempts.append("")
        return attempts

    @staticmethod
    def _close_profile_chrome(profile_dir: Path) -> None:
        try:
            port = _find_cdp_port_owning_dir(profile_dir)
            if port:
                close_cdp_browser(f"http://127.0.0.1:{int(port)}")
                time.sleep(0.25)
        except Exception:
            pass

    @staticmethod
    def _classify_register_probe(href: str, txt: str) -> str:
        """Classify a creation Chrome page as ready, failed, or still loading."""
        href = str(href or "").strip().lower()
        txt = str(txt or "")
        low_txt = txt.lower()
        if (
            not href
            or href in ("about:blank", "about:blank/")
            or href.startswith("chrome://")
            or href.startswith("devtools://")
            or href.startswith("chrome-search://")
        ):
            return "loading"
        if href.startswith("chrome-error://"):
            return "failed"
        if any(tok in low_txt for tok in ("err_proxy", "err_tunnel", "err_connection", "err_timed_out", "err_socks", "proxy error")):
            return "failed"
        if classify_registration_page_issue(txt) == "network_timeout":
            return "failed"
        if "chess.com" in href:
            return "ready" if txt.strip() else "loading"
        return "loading"

    @staticmethod
    def _chesscom_register_reachable(profile_dir: Path, timeout_sec: float = 16.0) -> bool:
        """Return True when Chess.com actually loaded through the current Chrome route."""
        deadline = time.monotonic() + max(3.0, float(timeout_sec))
        error_since = 0.0
        while time.monotonic() < deadline:
            port = _find_cdp_port_owning_dir(profile_dir)
            if not port:
                time.sleep(0.3)
                continue
            reader = ChessComReader()
            try:
                if not reader.connect(f"http://127.0.0.1:{int(port)}", prefer_chess_tab=True):
                    time.sleep(0.35)
                    continue
                info = reader.evaluate_js(
                    """(() => ({
                      href: String(window.location.href || ''),
                      txt: String(document.body ? document.body.innerText : '').slice(0, 2500)
                    }))()""",
                    timeout=2.5,
                ) or {}
                href = str((info or {}).get("href") or "").strip().lower()
                txt = str((info or {}).get("txt") or "")
                verdict = ChessAssistantWindow._classify_register_probe(href, txt)
                if verdict == "ready":
                    return True
                if verdict == "failed":
                    now_err = time.monotonic()
                    if error_since <= 0:
                        error_since = now_err
                    elif (now_err - error_since) >= 1.6:
                        return False
                else:
                    error_since = 0.0
            except Exception:
                pass
            finally:
                try:
                    reader.close()
                except Exception:
                    pass
            time.sleep(0.4)
        return False

    def _open_creation_browser_with_fallback(
        self,
        creator: Any,
        *,
        profile_rel_dir: str,
        email: str,
        password: str,
        username: str,
        skill_level: str,
        attempts: list[str],
        probe_fn: Optional[Callable[[], bool]] = None,
    ) -> dict[str, Any]:
        """Open Chess.com for creation: proxy 1, then proxy 2, then the local IP."""
        browser = getattr(creator, "browser", None)
        if browser is None or not hasattr(browser, "open_chesscom_for_account"):
            return {"ok": False, "proxy": "", "error": "browser_unavailable"}
        profile_dir = (BASE_DIR / profile_rel_dir).resolve()
        last_error = "proxy_unreachable"
        proxy_tries = [p for p in attempts if str(p or "").strip()]
        for idx, proxy in enumerate(attempts):
            if self._creator_stop_event.is_set():
                return {"ok": False, "proxy": "", "error": "cancelled"}
            ChessAssistantWindow._close_profile_chrome(profile_dir)
            route_lbl = "IP locale" if not str(proxy or "").strip() else f"proxy {min(idx + 1, max(1, len(proxy_tries)))}"
            self._safe_emit(self.signals.creator_progress, {
                "stage": "opening",
                "message": f"Ouverture Chess.com via {route_lbl}...",
            })
            try:
                browser_res = browser.open_chesscom_for_account(
                    profile_rel_dir=profile_rel_dir,
                    mode="register",
                    email=email,
                    password=password,
                    username=username,
                    proxy_server=str(proxy or "").strip(),
                    skill_level=skill_level,
                )
            except Exception as exc:
                browser_res = {"ok": False, "error": str(exc)}
            reachable = False
            if browser_res.get("ok"):
                reachable = bool(probe_fn()) if probe_fn is not None else ChessAssistantWindow._chesscom_register_reachable(profile_dir)
            if browser_res.get("ok") and reachable:
                if hasattr(creator, "_log"):
                    creator._log(f"Création Chess.com ouverte via {route_lbl}.", "ok")
                return {"ok": True, "proxy": str(proxy or "").strip(), "browser": browser_res}
            last_error = str(browser_res.get("error") or "chesscom_unreachable")
            if hasattr(creator, "_log"):
                creator._log(f"{route_lbl} inutilisable pour la création ({last_error}).", "warn")
            ChessAssistantWindow._close_profile_chrome(profile_dir)
        return {"ok": False, "proxy": "", "error": last_error}

    @staticmethod
    def _build_creator_skill_queue(opts: dict, default_skill: str = "tournament") -> list[str]:
        """Build an interleaved creation skill queue supporting mixed 800/1500 counts or legacy batch options."""
        raw_q = opts.get("plan_queue")
        if isinstance(raw_q, list) and raw_q:
            cleaned = [
                ("intermediate" if str(x).strip().lower() == "intermediate" else "tournament")
                for x in raw_q[:100]
            ]
            if cleaned:
                return cleaned
        if "count_800" in opts or "count_1500" in opts:
            try:
                c800 = max(0, min(100, int(opts.get("count_800") or 0)))
            except Exception:
                c800 = 0
            try:
                c1500 = max(0, min(100, int(opts.get("count_1500") or 0)))
            except Exception:
                c1500 = 0
            queue: list[str] = []
            # Interleave 1500 / 800 so both Fresh storefront listings start populating immediately
            while (c1500 > 0 or c800 > 0) and len(queue) < 100:
                if c1500 > 0:
                    queue.append("tournament")
                    c1500 -= 1
                if c800 > 0 and len(queue) < 100:
                    queue.append("intermediate")
                    c800 -= 1
            if queue:
                return queue
        sk = str(opts.get("skill_level") or default_skill or "tournament").strip().lower()
        if sk not in ("tournament", "intermediate"):
            sk = "tournament"
        try:
            cnt = max(1, min(100, int(opts.get("batch_count") or 1)))
        except Exception:
            cnt = 1
        return [sk] * cnt

    def create_account_from_reserve(self, options_json: str = "{}") -> None:
        if self._creator_busy:
            self._emit_js({"type": "toast", "text": "Une création de compte est déjà en cours.", "kind": "warn"})
            return
        try:
            opts = json.loads(options_json) if options_json else {}
        except Exception:
            opts = {}
        def_skill = str(getattr(self.cfg, "default_fresh_skill_level", "tournament") or "tournament").strip().lower()
        plan_queue = ChessAssistantWindow._build_creator_skill_queue(opts, default_skill=def_skill)
        skill_level = plan_queue[0] if plan_queue else "tournament"
        remaining_queue = plan_queue[1:]
        fresh_sell_only = bool(opts.get("fresh_sell_only", False))
        fresh_bundle = bool(opts.get("fresh_bundle", True))
        destination = str(opts.get("destination") or "eldorado").strip().lower()
        if destination not in ("eldorado", "g2g", "auto"):
            destination = "eldorado"
        try:
            g2g_chunk_size = max(0, min(500, int(opts.get("g2g_chunk_size") or 0)))
        except Exception:
            g2g_chunk_size = 0
        if not bool(opts.get("_is_continuation")):
            self._creator_g2g_batch_pids = []
        auto_ap = False if fresh_sell_only else bool(opts.get("auto_start_autopilot", False))
        reuse_pw = bool(opts.get("reuse_email_pw", False))
        prefix = str(opts.get("prefix") or "").strip()
        explicit_proxy = str(opts.get("proxy") or "").strip()
        self._creator_batch_remaining = len(remaining_queue)
        self._creator_batch_opts = {
            "auto_start_autopilot": auto_ap,
            "reuse_email_pw": reuse_pw,
            "prefix": prefix,
            "skill_level": skill_level,
            "plan_queue": remaining_queue,
            "fresh_sell_only": fresh_sell_only,
            "fresh_bundle": fresh_bundle,
            "destination": destination,
            "g2g_chunk_size": g2g_chunk_size,
            "proxy": explicit_proxy,
            "_is_continuation": True,
        }

        reserve = self._sale_server.reserve
        vault = self._sale_server.vault
        creator = self._sale_server.creator
        sync_vault_into_reserve(reserve, vault)
        if not reserve.list_entries("available"):
            self._creator_batch_remaining = 0
            self._emit_js({"type": "toast", "text": "Aucun e-mail disponible dans la réserve. Importe d'abord tes e-mails.", "kind": "warn"})
            return
        if hasattr(reserve, "has_ready_available"):
            has_ready_now, wait_sec = reserve.has_ready_available()
            if not has_ready_now and wait_sec > 0:
                wait_min = max(1, (int(wait_sec) + 59) // 60)
                self._creator_batch_remaining = 0
                self._emit_js({"type": "toast", "text": f"Tous les e-mails dispos sont en pause temporaire (réessai auto dans ~{wait_min} min).", "kind": "warn"})
                return

        entry = self._allocate_new_profile_entry()
        pid = entry["id"]
        rel_dir = entry["dir"]
        chosen_proxy = ChessAssistantWindow._resolve_proxy_for_profile(self, pid, explicit_proxy=explicit_proxy)
        if chosen_proxy and explicit_proxy:
            entry["proxy"] = chosen_proxy
            _persist_win_config(self)
        pending_fresh = getattr(self, "_fresh_pending_map", None)
        if not isinstance(pending_fresh, dict):
            pending_fresh = {}
            self._fresh_pending_map = pending_fresh
        init_elo_val = 800 if skill_level == "intermediate" else 1500
        pending_fresh[pid] = {
            "skill_level": skill_level,
            "initial_elo": init_elo_val,
            "fresh_sell_only": fresh_sell_only,
            "fresh_bundle": fresh_bundle if destination != "g2g" else False,
            "destination": destination,
            "g2g_chunk_size": g2g_chunk_size,
            "proxy": chosen_proxy,
        }

        self._creator_stop_event.clear()
        self._creator_busy = True
        self._creator_auto_ap = auto_ap
        self._sync_keep_awake_state()
        rem_txt = f" (reste {len(remaining_queue)} après)" if remaining_queue else ""
        self._creator_status = {
            "stage": "reserving",
            "profile_id": pid,
            "username": "",
            "message": f"Réservation d'un e-mail pour {entry['label']} · {init_elo_val} ELO{rem_txt}...",
        }
        self.emit_reserve_state()

        def _run() -> None:
            try:
                cand_user = generate_available_chess_username(prefix)
                prep = creator.reserve_and_prepare(
                    profile_id=pid,
                    profile_rel_dir=rel_dir,
                    username=cand_user,
                    reuse_email_password=reuse_pw,
                    open_browser=False,
                    verify_token=True,
                    proxy_server="",
                    skill_level=skill_level,
                )
                if not prep.get("ok"):
                    self._safe_emit(self.signals.creator_progress, {
                        "stage": "failed",
                        "profile_id": pid,
                        "entry_id": (prep.get("entry") or {}).get("id", 0),
                        "email": (prep.get("entry") or {}).get("email", ""),
                        "reason": prep.get("error", "reservation_failed"),
                        "message": f"Échec : {prep.get('error', 'impossible de réserver')}",
                    })
                    return

                res_entry = prep["entry"]
                eid = int(res_entry["id"])
                em = str(res_entry["email"])
                em_pw = str(res_entry.get("email_password") or "")
                chess_pw = str(prep.get("chess_password") or res_entry.get("chess_password") or em_pw)
                prov_name = str(res_entry.get("mail_provider") or "")
                prov_url = str(res_entry.get("mail_provider_url") or "")
                pool = []
                if bool(getattr(self.cfg, "autopilot_proxies_enabled", True)):
                    pool = [
                        item
                        for item in (
                            normalize_chrome_proxy_server(str(x or ""))
                            for x in (getattr(self.cfg, "autopilot_proxy_pool", []) or [])
                        )
                        if item
                    ]
                attempts = ChessAssistantWindow._creation_proxy_attempts(pool, chosen_proxy)
                opened = self._open_creation_browser_with_fallback(
                    creator,
                    profile_rel_dir=rel_dir,
                    email=em,
                    password=chess_pw,
                    username=cand_user,
                    skill_level=skill_level,
                    attempts=attempts,
                )
                if not opened.get("ok"):
                    err = str(opened.get("error") or "chesscom_unreachable")
                    try:
                        creator.mark_attempt_failed(eid, err)
                    except Exception:
                        pass
                    self._safe_emit(self.signals.creator_progress, {
                        "stage": "failed",
                        "profile_id": pid,
                        "entry_id": eid,
                        "email": em,
                        "reason": err,
                        "message": f"Échec : Chess.com injoignable après proxies et IP locale ({err})",
                    })
                    return
                working_proxy = str(opened.get("proxy") or "").strip()
                pending_map = getattr(self, "_fresh_pending_map", None)
                if isinstance(pending_map, dict) and isinstance(pending_map.get(pid), dict):
                    pending_map[pid]["proxy"] = working_proxy
                self._safe_emit(self.signals.creator_progress, {
                    "stage": "opening",
                    "profile_id": pid,
                    "entry_id": eid,
                    "email": em,
                    "email_password": em_pw,
                    "chess_password": chess_pw,
                    "mail_provider": prov_name,
                    "mail_provider_url": prov_url,
                    "username": cand_user,
                    "message": f"Inscription Chess.com ouverte pour {em} (remplissage auto en cours)...",
                })

                creator.drive_registration_until_done(
                    base_dir=BASE_DIR,
                    entry_id=eid,
                    profile_id=pid,
                    profile_rel_dir=rel_dir,
                    email=em,
                    chess_password=chess_pw,
                    initial_username=cand_user,
                    timeout_sec=420.0,
                    stop_event=self._creator_stop_event,
                    background_finalize=True,
                    skill_level=skill_level,
                    on_step_fn=lambda stg, payload: self._safe_emit(self.signals.creator_progress, {
                        "stage": stg,
                        "profile_id": pid,
                        "entry_id": eid,
                        "email": em,
                        "email_password": em_pw,
                        "chess_password": chess_pw,
                        "mail_provider": prov_name,
                        "mail_provider_url": prov_url,
                        **payload,
                    }),
                )
            except Exception as exc:
                self._safe_emit(self.signals.creator_progress, {
                    "stage": "failed",
                    "profile_id": pid,
                    "reason": str(exc),
                    "message": f"Erreur création : {exc}",
                })

        threading.Thread(target=_run, daemon=True).start()

    def _on_creator_progress(self, info: dict) -> None:
        stage = str(info.get("stage") or "")
        pid = str(info.get("profile_id") or "")
        em = str(info.get("email") or "")
        msg = str(info.get("message") or "")
        if stage in ("account_detected", "created") and pid:
            uname_enrich = str(info.get("username") or "").strip()
            if not info.get("entry_id") or not em:
                try:
                    matched_row = self._sale_server.reserve.get_entry_by_profile_or_username(pid, uname_enrich)
                    if matched_row:
                        info = dict(info)
                        info.setdefault("entry_id", int(matched_row.get("id") or 0))
                        info.setdefault("email", str(matched_row.get("email") or ""))
                        info.setdefault("email_password", str(matched_row.get("email_password") or ""))
                        info.setdefault("chess_password", str(matched_row.get("chess_password") or ""))
                        info.setdefault("mail_provider", str(matched_row.get("mail_provider") or ""))
                        info.setdefault("mail_provider_url", str(matched_row.get("mail_provider_url") or ""))
                        em = str(info.get("email") or em)
                except Exception:
                    pass
        if stage == "advancing":
            msg = f"Remplissage automatique Chess.com pour {em}..."
        elif stage == "username_retry":
            msg = f"Pseudo pris — nouveau pseudo tenté : {info.get('username')}"
        elif stage == "captcha_required":
            msg = f"Vérification humaine requise sur Chrome pour {em} — valide-la dans la fenêtre Chrome."
            self._emit_js({"type": "toast", "text": "Vérification humaine requise dans Chrome !", "kind": "warn"})
        elif stage == "loop_paused":
            msg = f"Boucle /register détectée pour {em} — soumission auto en pause ; termine dans Chrome ou clique Couper."
            self._emit_js({"type": "toast", "text": "Boucle /register stoppée : termine manuellement ou clique Couper.", "kind": "warn"})
        elif stage == "email_verify_required":
            msg = f"Confirmation e-mail demandée pour {em} — recherche automatique du code..."
        elif stage == "email_code_found":
            c = str(info.get("code") or "")
            msg = f"Code e-mail détecté ({c}) et saisi pour {em} !"
            self._emit_js({"type": "toast", "text": f"Code e-mail détecté : {c}", "kind": "ok"})
        elif stage == "verifying_chess_email":
            uname = str(info.get("username") or "").strip()
            msg = f"Validation de l'adresse e-mail directement sur Chess.com (@{uname or em})..."
        elif stage == "chess_email_verified":
            uname = str(info.get("username") or "").strip()
            msg = f"Adresse e-mail vérifiée sur Chess.com pour @{uname or em} !"
            self._emit_js({"type": "toast", "text": f"Mail vérifié sur Chess.com (@{uname or em}) !", "kind": "ok"})
        elif stage == "account_detected":
            uname = str(info.get("username") or "").strip()
            msg = f"Compte @{uname} créé (finalisation onboarding en cours)..."
            if pid and uname:
                normalize_browser_profiles(self.cfg, BASE_DIR)
                prof = next((p for p in self.cfg.browser_profiles if p.get("id") == pid), None)
                if prof is None:
                    lbl = f"Compte #{pid[4:]}" if pid.startswith("acc_") and pid[4:].isdigit() else pid
                    prof = {"id": pid, "label": lbl, "dir": f"browser_profiles/{pid}", "username": uname}
                    self.cfg.browser_profiles.append(prof)
                else:
                    prof["username"] = uname
                self.cfg.active_browser_profile = pid
                self.cfg.autopilot_profile_id = pid
                self.cfg.chesscom_username = uname
                _persist_win_config(self)
                self._emit_browser_profiles()
                self._emit_js({
                    "type": "sale_statuses",
                    "statuses": self._build_sale_statuses(),
                    "details": self._build_sale_details(),
                })
        elif stage == "created":
            uname = str(info.get("username") or "").strip()
            self._creator_busy = False
            self._creator_consec_reg_errors = 0
            msg = f"Compte @{uname} créé, lié à {em} et prêt !"
            normalize_browser_profiles(self.cfg, BASE_DIR)
            if pid:
                prof = next((p for p in self.cfg.browser_profiles if p.get("id") == pid), None)
                if prof is None:
                    lbl = f"Compte #{pid[4:]}" if pid.startswith("acc_") and pid[4:].isdigit() else pid
                    prof = {"id": pid, "label": lbl, "dir": f"browser_profiles/{pid}", "username": uname}
                    self.cfg.browser_profiles.append(prof)
                else:
                    prof["username"] = uname
                self.cfg.active_browser_profile = pid
                self.cfg.autopilot_profile_id = pid
            self.cfg.chesscom_username = uname
            _persist_win_config(self)
            self._emit_browser_profiles()
            self._emit_js({
                "type": "sale_statuses",
                "statuses": self._build_sale_statuses(),
                "details": self._build_sale_details(),
            })
            self.refresh_account_badges_async(force=True, target_username=uname)
            self._emit_js({"type": "toast", "text": f"Compte @{uname} créé et sélectionné !", "kind": "ok"})
            if pid:
                fresh_meta = (getattr(self, "_fresh_pending_map", None) or {}).pop(pid, {}) or {}
                is_fresh_sell = bool(fresh_meta.get("fresh_sell_only", False))
                is_fresh_bundle = bool(fresh_meta.get("fresh_bundle", True))
                fresh_dest = str(fresh_meta.get("destination") or "eldorado").strip().lower()
                fresh_g2g_chunk = int(fresh_meta.get("g2g_chunk_size") or 0)
                fresh_skill = str(fresh_meta.get("skill_level") or "tournament")
                fresh_init_elo = int(fresh_meta.get("initial_elo") or (800 if fresh_skill == "intermediate" else 1500))
                fresh_proxy = str(fresh_meta.get("proxy") or "")
                g2g_tier_auto = "fresh_1500" if fresh_init_elo >= 1200 else "fresh_800"
                try:
                    acc_save = {
                        "fresh_account": is_fresh_sell,
                        "fresh_bundle": bool(is_fresh_sell and is_fresh_bundle and fresh_dest != "g2g"),
                        "initial_elo": fresh_init_elo,
                    }
                    if fresh_dest == "g2g":
                        acc_save["g2g_force_dest"] = True
                        acc_save["g2g_reserved"] = True
                        acc_save["g2g_reserved_at"] = time.strftime("%Y-%m-%dT%H:%M:%S")
                        acc_save["g2g_status"] = "ready"
                        acc_save["g2g_tier"] = g2g_tier_auto
                    self._sale_server.vault.save_account(pid, acc_save)
                except Exception:
                    pass
                if fresh_dest == "g2g":
                    b_pids = list(getattr(self, "_creator_g2g_batch_pids", None) or [])
                    if pid not in b_pids:
                        b_pids.append(pid)
                    self._creator_g2g_batch_pids = b_pids
                launch_ap_after = bool(self._creator_auto_ap) and (not is_fresh_sell)
                defer_bg_verify = bool(info.get("deferred_verify"))
                bg_sem = getattr(self, "_bg_verify_sem", None)

                def _finalize_created_browser(
                    target_pid: str,
                    start_ap: bool,
                    do_bg_verify: bool,
                    target_uname: str,
                    publish_fresh: bool = False,
                    init_elo: int = 1500,
                    skill_lvl: str = "tournament",
                    proxy_srv: str = "",
                    use_bundle: bool = True,
                    dest_mode: str = "eldorado",
                ) -> None:
                    rel_dir = ""
                    pdir: Optional[Path] = None
                    try:
                        rel_dir = str((self._get_profile_entry(target_pid) or {}).get("dir") or f"browser_profiles/{target_pid}")
                        pdir = (BASE_DIR / rel_dir).resolve()
                        port = _find_cdp_port_owning_dir(pdir)
                        if port:
                            persist_chesscom_session_cookies(f"http://127.0.0.1:{port}", allow_phpsessid_only=True)
                            close_cdp_browser(f"http://127.0.0.1:{port}")
                            time.sleep(0.25)
                    except Exception:
                        pass
                    if do_bg_verify:
                        def _run_bg_verify() -> None:
                            try:
                                creator = self._sale_server.creator
                                res_v = creator.ensure_chesscom_email_verified(
                                    profile_id=target_pid,
                                    base_dir=BASE_DIR,
                                    profile_rel_dir=rel_dir,
                                    profile_dir=pdir,
                                    timeout_sec=45.0,
                                    launch_if_needed=True,
                                    headless=True,
                                    verify_mail_api=True,
                                    force_browser_check=True,
                                    require_active_confirmation=True,
                                    skill_level=skill_lvl,
                                    proxy_server=proxy_srv,
                                )
                                if res_v.get("ok") and res_v.get("verified"):
                                    creator._log(f"Vérif e-mail en arrière-plan OK pour @{target_uname or target_pid}.", "ok")
                                    self._safe_emit(self.signals.sale_statuses, self._build_sale_statuses())
                                else:
                                    creator._log(
                                        f"Vérif e-mail en arrière-plan différée pour @{target_uname or target_pid} ({res_v.get('error') or 'en attente'}) — sera revérifié à la vente.",
                                        "warn",
                                    )
                            except Exception:
                                pass
                        if bg_sem is not None:
                            with bg_sem:
                                _run_bg_verify()
                        else:
                            _run_bg_verify()
                    if publish_fresh and dest_mode != "g2g":
                        try:
                            pub_r = self._publish_profile_to_eldorado_impl(
                                target_pid,
                                target_elo=init_elo,
                                require_goal_elo=True,
                                fresh_bundle=use_bundle,
                            )
                            if pub_r.get("ok"):
                                msg_pub = (
                                    f"Fresh {init_elo} ELO ajouté au stock groupé Eldorado (${suggest_price_for_elo(init_elo):.2f}) !"
                                    if pub_r.get("bundled")
                                    else f"Compte Fresh {init_elo} ELO publié (${suggest_price_for_elo(init_elo):.2f}) !"
                                )
                                self._on_autopilot_log(target_pid, msg_pub, "ok")
                                self._emit_js({"type": "toast", "text": f"@{target_uname or target_pid} : {msg_pub}", "kind": "ok"})
                        except Exception:
                            pass
                    elif publish_fresh and dest_mode == "g2g":
                        t_lbl = "Fresh 1500" if init_elo >= 1200 else "Fresh 800"
                        self._on_autopilot_log(target_pid, f"Réservé pour G2G ({t_lbl}) — sera exporté en CSV groupé à la fin du lot.", "ok")
                        self._safe_emit(self.signals.sale_statuses, self._build_sale_statuses())
                    if start_ap:
                        self._safe_emit(self.signals.auto_launch_profile, target_pid)

                threading.Thread(
                    target=_finalize_created_browser,
                    args=(pid, launch_ap_after, defer_bg_verify, uname, is_fresh_sell, fresh_init_elo, fresh_skill, fresh_proxy, is_fresh_bundle, fresh_dest),
                    daemon=True,
                ).start()
            if self._creator_batch_remaining > 0 and self._sale_server.reserve.list_entries("available"):
                rem = self._creator_batch_remaining
                self._creator_batch_remaining = 0
                next_opts = dict(self._creator_batch_opts)
                next_opts["batch_count"] = rem
                QTimer.singleShot(350, lambda o=json.dumps(next_opts): self.create_account_from_reserve(o))
            else:
                self._creator_auto_ap = False
                g2g_batch_pids = list(getattr(self, "_creator_g2g_batch_pids", None) or [])
                batch_dest = str((getattr(self, "_creator_batch_opts", None) or {}).get("destination") or "eldorado").lower()
                batch_chunk = int((getattr(self, "_creator_batch_opts", None) or {}).get("g2g_chunk_size") or 0)
                if batch_dest == "g2g" and g2g_batch_pids:
                    self._creator_g2g_batch_pids = []
                    def _auto_export_g2g_batch(pids_to_export: list[str], cs: int) -> None:
                        try:
                            from g2g_browser import export_g2g_bulk_csvs
                            time.sleep(0.6)
                            exp = export_g2g_bulk_csvs(
                                self._sale_server.vault,
                                list(self.cfg.browser_profiles or []),
                                dict(getattr(self, "_account_badges", None) or {}),
                                BASE_DIR,
                                scope="reserved",
                                chunk_size=cs,
                                profile_ids=pids_to_export,
                            )
                            if exp.get("ok"):
                                fnames = ", ".join(f["filename"] for f in (exp.get("files") or []))
                                self._emit_js({
                                    "type": "toast",
                                    "text": f"CSV G2G prêts ({exp['total_exported']} compte(s)) : {fnames}",
                                    "kind": "ok",
                                })
                        except Exception:
                            pass
                    threading.Thread(target=_auto_export_g2g_batch, args=(g2g_batch_pids, batch_chunk), daemon=True).start()
        elif stage in ("failed", "timeout", "cancelled"):
            self._creator_busy = False
            reason = str(info.get("reason") or stage)
            if not msg:
                msg = f"Création arrêtée ({reason})"
            if stage in ("failed", "timeout"):
                consec_reg = getattr(self, "_creator_consec_reg_errors", 0)
                if reason == "register_error":
                    consec_reg += 1
                else:
                    consec_reg = 0
                self._creator_consec_reg_errors = consec_reg
                if reason == "register_error":
                    self._emit_js({"type": "toast", "text": f"Erreur Chess.com sur {em or 'cet e-mail'} — mis en attente 10 min (reste en Dispo), passage au suivant...", "kind": "warn"})
                elif reason == "cooldown_waiting":
                    self._emit_js({"type": "toast", "text": msg or "E-mails en attente temporaire (réessai plus tard).", "kind": "warn"})
                else:
                    self._emit_js({"type": "toast", "text": f"Création ignorée ({reason}) — passage au suivant si lot actif", "kind": "warn"})
                # Clean up blank profile ONLY when registration genuinely aborted before starting
                # and no browser / vault session exists (never wipe a profile while Chrome is still open on timeout).
                if pid and pid != "default":
                    prof = next((p for p in self.cfg.browser_profiles if p.get("id") == pid), None)
                    v_acc = self._sale_server.vault.get_account(pid)
                    rel_dir = str((prof or {}).get("dir") or f"browser_profiles/{pid}")
                    pdir = (BASE_DIR / rel_dir).resolve()
                    port_alive = bool(_find_cdp_port_owning_dir(pdir)) if pdir.exists() else False
                    has_browser_state = (pdir / "Default").exists()
                    safe_to_delete = (
                        prof is not None
                        and not str(prof.get("username") or "").strip()
                        and not str(v_acc.get("username") or "").strip()
                        and not port_alive
                        and (stage == "failed" and (not has_browser_state or reason in ("mail_token_blocked", "mail_web_login_blocked", "mail_imap_blocked", "email_already_used", "reservation_failed", "register_error", "invalid_password", "cooldown_waiting")))
                    )
                    if safe_to_delete:
                        self.delete_browser_profile(pid)
                has_ready_next = (
                    self._sale_server.reserve.has_ready_available()[0]
                    if hasattr(self._sale_server.reserve, "has_ready_available")
                    else bool(self._sale_server.reserve.list_entries("available"))
                )
                if consec_reg >= 3:
                    self._creator_batch_remaining = 0
                    self._creator_auto_ap = False
                    self._emit_js({
                        "type": "toast",
                        "text": "Chess.com bloque temporairement les inscriptions (3× 'Something went wrong') — pause du lot (e-mails remis en attente 10 min en Dispo).",
                        "kind": "warn",
                    })
                elif reason == "cooldown_waiting" or not has_ready_next:
                    self._creator_batch_remaining = 0
                    self._creator_auto_ap = False
                elif self._creator_batch_remaining > 0:
                    rem = self._creator_batch_remaining
                    self._creator_batch_remaining = 0
                    next_opts = dict(self._creator_batch_opts)
                    next_opts["batch_count"] = rem
                    next_delay_ms = 2200 if reason == "register_error" else 450
                    QTimer.singleShot(next_delay_ms, lambda o=json.dumps(next_opts): self.create_account_from_reserve(o))
                else:
                    self._creator_auto_ap = False
            else:
                self._creator_consec_reg_errors = 0
                self._creator_batch_remaining = 0
                self._creator_auto_ap = False

        prev = dict(self._creator_status or {})
        merged = {**info, "stage": stage, "message": msg}
        same_entry = (
            int(prev.get("entry_id") or 0) > 0
            and int(merged.get("entry_id") or 0) == int(prev.get("entry_id") or 0)
        )
        if same_entry or (prev.get("profile_id") and prev.get("profile_id") == merged.get("profile_id")):
            for keep_key in ("username", "chess_password", "email_password", "email", "mail_provider", "mail_provider_url", "code"):
                if not merged.get(keep_key) and prev.get(keep_key):
                    merged[keep_key] = prev[keep_key]
        self._creator_status = merged
        ChessAssistantWindow._sync_keep_awake_state(self)
        now_ui = time.monotonic()
        last_ui = float(getattr(self, "_creator_ui_emit_at", 0.0) or 0.0)
        if stage != "advancing" or (now_ui - last_ui) >= 0.8:
            self._creator_ui_emit_at = now_ui
            self._emit_js({
                "type": "reserve_state",
                "reserve": self._build_reserve_snapshot(sync_vault=False),
            })

    def copy_text_to_clipboard(self, text: str, label: str = "Texte") -> None:
        val = str(text or "")
        if not val:
            self._emit_js({"type": "toast", "text": f"Rien à copier ({label})", "kind": "warn"})
            return
        cb = QApplication.clipboard()
        if cb is not None:
            cb.setText(val)
        self._emit_js({"type": "toast", "text": f"{label} copié dans le presse-papiers", "kind": "ok"})

    def open_reserve_webmail(self, entry_id: int) -> None:
        entry = self._sale_server.reserve.get_entry(int(entry_id)) if int(entry_id or 0) > 0 else None
        if not entry:
            self._emit_js({"type": "toast", "text": "Entrée réserve introuvable.", "kind": "warn"})
            return
        def _open() -> None:
            try:
                self._sale_server.browser.open_webmail_helper(
                    email=str(entry.get("email") or ""),
                    password=str(entry.get("email_password") or ""),
                    mail_provider=str(entry.get("mail_provider") or ""),
                    provider_url=str(entry.get("mail_provider_url") or ""),
                )
            except Exception:
                url = str(entry.get("mail_provider_url") or "").strip()
                if url.startswith(("https://", "http://")):
                    webbrowser.open(url)
        threading.Thread(target=_open, daemon=True).start()

    def fetch_reserve_verification_code_async(self, entry_id: int) -> None:
        entry = self._sale_server.reserve.get_entry(int(entry_id)) if int(entry_id or 0) > 0 else None
        if not entry:
            self._emit_js({"type": "toast", "text": "Sélectionne d'abord une adresse e-mail.", "kind": "warn"})
            return
        email_addr = str(entry.get("email") or "")
        self._emit_js({"type": "toast", "text": f"Recherche du code mail pour {email_addr}...", "kind": "info"})

        def _fetch() -> None:
            try:
                res = self._sale_server.creator._try_auto_fetch_verification_code(email_addr)
                code_val = str((res or {}).get("code") or "").strip()
                link_val = str((res or {}).get("link") or "").strip()
                if code_val:
                    if int(self._creator_status.get("entry_id") or 0) == int(entry_id):
                        self._creator_status["code"] = code_val
                    self._safe_emit(self.signals.reserve_state, {
                        **self._build_reserve_snapshot(),
                        "fetched_code": {"entry_id": int(entry_id), "code": code_val, "link": link_val},
                    })
                    self._emit_js({"type": "toast", "text": f"Code reçu pour {email_addr} : {code_val}", "kind": "ok"})
                elif link_val.startswith("https://"):
                    webbrowser.open(link_val)
                    self._emit_js({"type": "toast", "text": "Lien de confirmation ouvert dans le navigateur.", "kind": "ok"})
                else:
                    self._emit_js({"type": "toast", "text": "Aucun code détecté pour l'instant (ouvre le webmail si besoin).", "kind": "warn"})
            except Exception as exc:
                self._emit_js({"type": "toast", "text": f"Erreur lecture mail : {exc}", "kind": "error"})

        threading.Thread(target=_fetch, daemon=True).start()

    def verify_reserve_tokens_async(self, auto_after_import: bool = False) -> None:
        if not auto_after_import:
            self._emit_js({"type": "toast", "text": "Vérification des mails Outlook (API + connexion web) en cours...", "kind": "info"})

        def _verify() -> None:
            try:
                def _on_prog(chk: int, tot: int, val: int, blk: int) -> None:
                    self._emit_js({
                        "type": "toast",
                        "text": f"Vérif mails en cours : {chk}/{tot} ({val} OK, {blk} bloqués)...",
                        "kind": "info",
                    })
                    self.emit_reserve_state()

                res = self._sale_server.creator.verify_available_tokens(
                    check_web_login=(not auto_after_import),
                    progress_cb=_on_prog,
                )
                chk = int(res.get("checked") or 0)
                val = int(res.get("valid") or 0)
                blk = int(res.get("blocked") or 0)
                net = int(res.get("network_errors") or 0)
                if auto_after_import and chk <= 0:
                    return
                prefix = "Tri auto OAuth2 terminé" if auto_after_import else "Mails vérifiés"
                msg = f"{prefix} : {val}/{chk} OK en Dispo"
                if blk:
                    msg += f", {blk} bloqué(s) mis de côté"
                if net:
                    msg += f", {net} erreur(s) réseau"
                if res.get("stopped_rate_limit"):
                    msg += " (pause anti-bot Microsoft — les mails restants seront vérifiés 1 par 1 à la création)"
                self._emit_js({"type": "toast", "text": msg, "kind": "warn" if (blk or res.get("stopped_rate_limit")) else "ok"})
                self.emit_reserve_state()
            except Exception as exc:
                self._emit_js({"type": "toast", "text": f"Erreur vérification tokens : {exc}", "kind": "error"})

        threading.Thread(target=_verify, daemon=True).start()

    def recheck_blocked_reserve_tokens_async(self) -> None:
        self._emit_js({"type": "toast", "text": "Re-vérification des e-mails mis de côté (API Outlook + connexion web)...", "kind": "info"})

        def _recheck() -> None:
            try:
                reserve = self._sale_server.reserve
                creator = self._sale_server.creator
                failed_rows = reserve.list_entries(status="failed")
                checked = 0
                restored = 0
                still_bad = 0
                for row in failed_rows:
                    reason = str(row.get("failure_reason") or "")
                    if row.get("chess_username"):
                        continue
                    if reason == "register_error":
                        reserve.restore_verified_entry(int(row["id"]))
                        checked += 1
                        restored += 1
                        continue
                    if not reason.startswith(("mail_token_blocked", "mail_web_login_blocked", "mail_imap_blocked")):
                        continue
                    if not creator._is_verifiable_entry(row):
                        continue
                    checked += 1
                    chk = creator._verify_entry_token(row)
                    if chk.get("ok"):
                        reserve.restore_verified_entry(int(row["id"]))
                        restored += 1
                    else:
                        still_bad += 1
                self._emit_js({
                    "type": "toast",
                    "text": f"Re-test mis de côté : {restored}/{checked} restauré(s) en Dispo ({still_bad} toujours bloqués).",
                    "kind": "ok" if restored > 0 else "info",
                })
                self.emit_reserve_state()
            except Exception as exc:
                self._emit_js({"type": "toast", "text": f"Erreur re-test mis de côté : {exc}", "kind": "error"})

        threading.Thread(target=_recheck, daemon=True).start()

    def confirm_reserve_created(self, entry_id: int, username: str) -> None:
        uname = str(username or "").strip()
        if not uname:
            self._emit_js({"type": "toast", "text": "Pseudo Chess.com requis.", "kind": "warn"})
            return
        entry = self._sale_server.reserve.get_entry(int(entry_id))
        pid = str(entry.get("profile_id") or "") if entry else ""
        res = self._sale_server.creator.confirm_created(int(entry_id), pid, uname)
        self._creator_busy = False
        if res and pid:
            normalize_browser_profiles(self.cfg, BASE_DIR)
            for p in self.cfg.browser_profiles:
                if p.get("id") == pid:
                    p["username"] = uname
                    break
            self.cfg.active_browser_profile = pid
            self.cfg.autopilot_profile_id = pid
            self.cfg.chesscom_username = uname
            _persist_win_config(self)
            self._emit_browser_profiles()
            self.refresh_account_badges_async(force=True, target_username=uname)
            self._emit_js({"type": "toast", "text": f"Compte @{uname} validé et prêt !", "kind": "ok"})
        self._creator_status = {"stage": "created", "message": f"@{uname} validé et prêt", "username": uname}
        self.emit_reserve_state()

    def mark_reserve_failed(self, entry_id: int, reason: str) -> None:
        self._creator_busy = False
        self._creator_stop_event.set()
        res = self._sale_server.creator.mark_attempt_failed(int(entry_id), reason or "manual_failure")
        if res:
            pid = str(res.get("profile_id") or "")
            if pid and pid != "default":
                prof = next((p for p in self.cfg.browser_profiles if p.get("id") == pid), None)
                if prof and not prof.get("username"):
                    self.delete_browser_profile(pid)
            self._emit_js({"type": "toast", "text": f"Entrée #{entry_id} marquée failed ({reason})", "kind": "warn"})
        self._creator_status = {"stage": "idle", "message": f"Entrée #{entry_id} échouée ({reason})"}
        self.emit_reserve_state()

    def launch_browser(self) -> None:
        pid = self.cfg.active_browser_profile
        logging.info("Clic UI 'Ouvrir [Compte]' -> ouverture visible indépendante pour %s", pid)
        self.launch_browser_profile(pid, manual_only=True)

    def _any_autopilot_running(self) -> bool:
        return any(w.state.running for w in self._autopilot_workers.values())

    def _has_active_keep_awake_work(self) -> bool:
        """Return True while any bot, pool rotation, creator, or auto-publish job needs Windows awake."""
        if getattr(self, "_shutting_down", False) or getattr(self, "_cleaned_up", False):
            return False
        return (
            ChessAssistantWindow._any_autopilot_running(self)
            or bool(getattr(self, "_creator_busy", False))
            or bool(getattr(self, "_pool_active", False))
            or bool(getattr(self, "_pending_queue_launches", None))
            or bool(getattr(self, "_auto_publish_timers", None))
        )

    def _sync_keep_awake_state(self) -> bool:
        """Acquire or release the Windows PowerCreateRequest keep-awake lock based on live activity."""
        guard = getattr(self, "_keep_awake_guard", None)
        if guard is None:
            return False
        active = ChessAssistantWindow._has_active_keep_awake_work(self)
        guard.set_active(active)
        return active

    def _get_remote_stream_ports(self) -> list[int]:
        ports = [w._active_cdp_port for w in self._autopilot_workers.values() if w.state.running]
        if AUTOPILOT_CDP_PORT not in ports:
            ports.append(AUTOPILOT_CDP_PORT)
        if 9229 not in ports:
            ports.append(9229)
        return ports

    def _get_remote_stream_status(self) -> dict:
        accounts = [
            {
                "profile_id": pid,
                "port": w._active_cdp_port,
                "state": dict(self._ap_states.get(pid, w.state.to_dict())),
            }
            for pid, w in self._autopilot_workers.items()
            if w.state.running
        ]
        sel_pid = self.cfg.autopilot_profile_id
        return {
            "state": dict(self._ap_states.get(sel_pid, self._last_ap_state)),
            "logs": list(self._ap_logs.get(sel_pid, [])[-14:]),
            "accounts": accounts,
        }

    @staticmethod
    def _extract_live_rating_hint(hints_obj: object, uname_lower: str, cat: str, max_age_s: float = 3600.0) -> int:
        if not isinstance(hints_obj, dict) or not uname_lower or not cat:
            return 0
        raw = hints_obj.get(uname_lower)
        now_m = time.monotonic()
        if isinstance(raw, dict):
            entry = raw.get(cat)
            if isinstance(entry, (tuple, list)) and len(entry) >= 2:
                try:
                    if (now_m - float(entry[1] or 0.0)) <= max_age_s:
                        return max(0, int(entry[0] or 0))
                except Exception:
                    return 0
        elif isinstance(raw, (tuple, list)) and len(raw) >= 3:
            try:
                if str(raw[0]) == cat and (now_m - float(raw[2] or 0.0)) <= max_age_s:
                    return max(0, int(raw[1] or 0))
            except Exception:
                return 0
        return 0

    def _update_live_account_badge(self, username: str, time_control: str, rating: int) -> None:
        key = (username or "").strip().lower()
        if not key or rating <= 0:
            return
        cat = TIME_CONTROL_META.get(str(time_control or ""), {}).get("category", "")
        meta = {
            "blitz": ("B", "Blitz"),
            "bullet": ("Bu", "Bullet"),
            "rapid": ("R", "Rapide"),
        }.get(cat)
        if not meta:
            return
        code, label = meta
        with self._badges_lock:
            hints = getattr(self, "_live_rating_hints", None)
            if isinstance(hints, dict):
                per_cat = hints.get(key)
                if isinstance(per_cat, tuple) and len(per_cat) >= 3:
                    per_cat = {str(per_cat[0]): (int(per_cat[1] or 0), float(per_cat[2] or 0.0))}
                elif not isinstance(per_cat, dict):
                    per_cat = {}
                per_cat[cat] = (int(rating), time.monotonic())
                hints[key] = per_cat
            cur = dict(self._account_badges.get(key) or {"username": key, "banned": False, "status": "basic", "ratings": {}, "modes": []})
            ratings = dict(cur.get("ratings") or {})
            if ratings.get(cat) == rating and not cur.get("banned"):
                return
            ratings[cat] = rating
            if not cur.get("manual_ban"):
                cur["banned"] = False
            cur["ratings"] = ratings
            cur["live_updated_at"] = time.time()
            modes = []
            for m_key, m_code, m_label in (("blitz", "B", "Blitz"), ("bullet", "Bu", "Bullet"), ("rapid", "R", "Rapide")):
                val = ratings.get(m_key)
                if isinstance(val, int) and val > 0:
                    modes.append({"code": m_code, "label": m_label, "rating": val})
            cur["modes"] = modes
            self._account_badges[key] = cur
            payload = dict(self._account_badges)
        self._emit_js({"type": "account_badges", "badges": payload})

    def _hydrate_vault_bans_into_badges(self) -> None:
        """Seed live badges immediately on startup from cached reserve Elos and SellerVault bans."""
        tc_cat = TIME_CONTROL_META.get(str(getattr(self.cfg, "autopilot_time_control", "3") or "3"), {}).get("category", "blitz")
        cat_meta = {"blitz": ("B", "Blitz"), "bullet": ("Bu", "Bullet"), "rapid": ("R", "Rapide")}
        m_code, m_label = cat_meta.get(tc_cat, ("B", "Blitz"))
        try:
            res_rows = self._sale_server.reserve.list_entries() or []
        except Exception:
            res_rows = []
        for row in res_rows:
            if not isinstance(row, dict):
                continue
            uname = str(row.get("chess_username") or "").strip()
            elo = int(row.get("current_elo") or 0)
            if not uname or elo <= 0:
                continue
            key = uname.lower()
            with self._badges_lock:
                cur = dict(self._account_badges.get(key) or {"username": key, "banned": False, "status": "basic", "ratings": {}, "modes": []})
                if not cur.get("banned") and not cur.get("modes"):
                    ratings = dict(cur.get("ratings") or {})
                    ratings[tc_cat] = elo
                    cur["ratings"] = ratings
                    cur["modes"] = [{"code": m_code, "label": m_label, "rating": elo}]
                    cur["cached"] = True
                    self._account_badges[key] = cur
        try:
            snap = self._sale_server.vault.snapshot() or {}
            accs = snap.get("accounts") or {}
        except Exception:
            accs = {}
        for pid, rec in accs.items():
            if not isinstance(rec, dict) or not rec.get("banned"):
                continue
            prof = next((p for p in self.cfg.browser_profiles if p.get("id") == pid), None)
            uname = str(rec.get("username") or (prof.get("username") if prof else "") or "").strip()
            key = (uname or pid).lower()
            with self._badges_lock:
                cur = dict(self._account_badges.get(key) or {"username": uname or pid, "modes": [], "ratings": {}})
                cur["banned"] = True
                cur["manual_ban"] = True
                cur["status"] = "closed"
                self._account_badges[key] = cur

    def set_profile_banned(self, profile_id: str, banned: bool = True, reason: str = "manual_ban") -> dict:
        """Mark/unmark a profile banned across SellerVault, EmailReserveStore, live badges, and active pool."""
        pid = str(profile_id or "").strip()
        if not pid:
            return {"ok": False, "error": "profile_id manquant"}
        prof = self._get_profile_entry(pid)
        uname = str(prof.get("username") or "").strip()
        saved = self._sale_server.vault.set_account_banned(pid, banned=bool(banned), reason=reason)
        if not uname:
            uname = str(saved.get("username") or "").strip()
        self._sale_server.reserve.mark_banned(profile_id=pid, chess_username=uname, banned=bool(banned), reason=reason)

        keys = [k.lower() for k in (uname, pid) if k]
        with self._badges_lock:
            for key in keys:
                cur = dict(self._account_badges.get(key) or {"username": uname or pid, "modes": [], "ratings": {}})
                if banned:
                    cur["banned"] = True
                    cur["manual_ban"] = True
                    cur["status"] = "closed"
                else:
                    cur["banned"] = False
                    cur.pop("manual_ban", None)
                    if cur.get("status") == "closed":
                        cur["status"] = "basic"
                self._account_badges[key] = cur
            badges_payload = dict(self._account_badges)

        if banned:
            w = self._autopilot_workers.get(pid)
            if w is not None and w.state.running:
                w.stop()
            # Automatically remove active Eldorado listing when a non-sold listed account is detected banned
            if str(saved.get("status") or "").lower() == "listed" or (
                str(saved.get("offer_id") or "").strip() and str(saved.get("status") or "").lower() != "sold"
            ):
                def _remove_listed_offer(target_pid: str, target_uname: str, rec_snap: dict) -> None:
                    try:
                        res_rm = self._sale_server.api.remove_active_offer_for_account(rec_snap)
                    except Exception as exc:
                        res_rm = {"ok": False, "error": str(exc)}
                    if res_rm.get("ok"):
                        clear_patch: dict = {"status": "ready"}
                        if res_rm.get("action") in ("deleted", "deleted_detail") or res_rm.get("reason") in (
                            "no_active_offer_found",
                            "bundle_detail_not_found",
                            "detail_already_reserved_or_sold",
                        ):
                            clear_patch["offer_id"] = ""
                            clear_patch["account_detail_id"] = ""
                            clear_patch["last_listing_url"] = ""
                        self._sale_server.vault.save_account(target_pid, clear_patch)
                        self._safe_emit(self.signals.sale_statuses, self._build_sale_statuses())
                        if res_rm.get("reason") == "detail_already_reserved_or_sold":
                            self._sale_server._add_log(
                                f"Compte banni ({target_uname or target_pid}) déjà réservé ou vendu sur Eldorado — retrait local & synchro commandes.",
                                "warn",
                            )
                            if hasattr(self, "sync_eldorado_orders_async"):
                                self.sync_eldorado_orders_async(manual=False)
                        elif res_rm.get("removed"):
                            act = str(res_rm.get("action") or "")
                            act_lbl = (
                                "supprimée"
                                if act == "deleted"
                                else ("retirée du stock" if act == "deleted_detail" else "mise en pause")
                            )
                            self._sale_server._add_log(
                                f"Offre Eldorado {act_lbl} automatiquement pour compte banni ({target_uname or target_pid}).",
                                "warn",
                            )
                            self._emit_js({
                                "type": "toast",
                                "text": f"Offre Eldorado {act_lbl} auto ({target_uname or target_pid} banni)",
                                "kind": "warn",
                            })
                    elif not res_rm.get("skipped"):
                        self._sale_server._add_log(
                            f"Échec retrait offre Eldorado ({target_uname or target_pid}) : {res_rm.get('error')}",
                            "error",
                        )
                threading.Thread(target=_remove_listed_offer, args=(pid, uname, dict(saved)), daemon=True).start()
            if uname:
                self.refresh_account_badges_async(force=True, target_username=uname)
        elif uname:
            self.refresh_account_badges_async(force=True, target_username=uname)

        self._emit_js({"type": "account_badges", "badges": badges_payload})
        self._emit_js({
            "type": "sale_statuses",
            "statuses": self._build_sale_statuses(),
            "details": self._build_sale_details(),
        })
        self._emit_pool_state()
        self.emit_reserve_state()
        self._emit_js({
            "type": "toast",
            "text": f"Compte {uname or prof.get('label', pid)} {'marqué BAN' if banned else 'retiré des BAN'}",
            "kind": "warn" if banned else "ok",
        })
        return {"ok": True, "profile_id": pid, "banned": bool(banned), "reason": reason}

    def toggle_profile_banned(self, profile_id: str) -> None:
        pid = str(profile_id or "").strip()
        if not pid:
            return
        prof = self._get_profile_entry(pid)
        uname = str(prof.get("username") or "").strip().lower()
        v_acc = self._sale_server.vault.get_account(pid, uname)
        badges = self._get_badges_snapshot()
        b = badges.get(uname) or badges.get(pid.lower()) or {}
        currently_banned = bool(v_acc.get("banned") or b.get("banned"))
        self.set_profile_banned(pid, banned=not currently_banned, reason="" if currently_banned else "manual_ban")

    def _on_worker_ban_detected(self, profile_id: str, reason: str) -> None:
        self.set_profile_banned(profile_id, banned=True, reason=reason or "chesscom_banner")

    def _lookup_profile_credentials(self, profile_id: str, username: str = "") -> dict[str, str]:
        """Resolve stored login/email & password for auto-relogin from SellerVault + EmailReserveStore."""
        out: dict[str, str] = {"chess_login": "", "chess_email": "", "chess_password": "", "email_password": "", "username": username}
        try:
            v_acc = self._sale_server.vault.get_account(profile_id, username)
            if isinstance(v_acc, dict):
                out["chess_login"] = str(v_acc.get("chess_login") or v_acc.get("chess_email") or "").strip()
                out["chess_email"] = str(v_acc.get("chess_email") or "").strip()
                out["chess_password"] = str(v_acc.get("chess_password") or "")
                out["email_password"] = str(v_acc.get("mail_password") or "")
                if v_acc.get("username"):
                    out["username"] = str(v_acc["username"]).strip()
        except Exception:
            pass
        if not out["chess_password"] or not out["chess_login"]:
            try:
                entry = self._sale_server.reserve.get_entry_by_profile_or_username(profile_id, username or out["username"])
                if isinstance(entry, dict):
                    if not out["chess_email"]:
                        out["chess_email"] = str(entry.get("email") or "").strip()
                    if not out["chess_login"]:
                        out["chess_login"] = str(entry.get("email") or entry.get("chess_username") or "").strip()
                    if not out["chess_password"]:
                        out["chess_password"] = str(entry.get("chess_password") or entry.get("email_password") or "")
                    if not out["email_password"]:
                        out["email_password"] = str(entry.get("email_password") or "")
                    if not out["username"] and entry.get("chess_username"):
                        out["username"] = str(entry["chess_username"]).strip()
            except Exception:
                pass
        return out

    @staticmethod
    def _is_tcp_port_free(port: int) -> bool:
        try:
            with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
                s.settimeout(0.2)
                return s.connect_ex(("127.0.0.1", int(port))) != 0
        except Exception:
            return True

    def _pick_free_autopilot_port(self, used_ports: set[int]) -> int:
        reserved = {9229, 9233}
        port = AUTOPILOT_CDP_PORT
        while port < 9390:
            if port not in reserved and port not in used_ports and self._is_tcp_port_free(port):
                return port
            port += 1
        return AUTOPILOT_CDP_PORT + len(used_ports) + 1

    def _build_market_quotas_snapshot(self, vault_snap: Optional[dict] = None) -> dict:
        sale_server = getattr(self, "_sale_server", None)
        if vault_snap is None:
            vault_snap = sale_server.vault.snapshot() if sale_server else {}
        vault_accounts = vault_snap.get("accounts") or {}
        custom_quotas = (vault_snap.get("eldorado") or {}).get("market_quotas")
        badges = self._get_badges_snapshot() if hasattr(self, "_get_badges_snapshot") else {}
        assigned = getattr(self, "_pool_assigned_targets", None) or {}
        running_targets: dict[str, int] = {}
        for pid, w in list((getattr(self, "_autopilot_workers", None) or {}).items()):
            if w is not None and getattr(getattr(w, "state", None), "running", False):
                tgt = int(assigned.get(pid) or getattr(getattr(w, "cfg", None), "autopilot_target_elo", 0) or getattr(self.cfg, "autopilot_target_elo", 2000) or 2000)
                running_targets[pid] = tgt
        for pid in list(getattr(self, "_pending_queue_launches", set()) or ()):
            if pid not in running_targets and pid in assigned:
                running_targets[pid] = int(assigned[pid])
        assigned_refund = getattr(self, "_pool_refund_targets", None) or {}
        running_refund_targets: dict[str, int] = {}
        for pid, w in list((getattr(self, "_autopilot_workers", None) or {}).items()):
            if w is not None and getattr(getattr(w, "state", None), "running", False) and pid in assigned_refund:
                running_refund_targets[pid] = int(assigned_refund[pid])
        for pid in list(getattr(self, "_pending_queue_launches", set()) or ()):
            if pid not in running_refund_targets and pid in assigned_refund:
                running_refund_targets[pid] = int(assigned_refund[pid])
        reserve_refund_rows = []
        if sale_server is not None and hasattr(getattr(sale_server, "reserve", None), "list_refund_reserve"):
            try:
                reserve_refund_rows = sale_server.reserve.list_refund_reserve() or []
            except Exception:
                reserve_refund_rows = []
        try:
            rr_per_tier = max(0, min(20, int(getattr(getattr(self, "cfg", None), "refund_reserve_per_tier", REFUND_RESERVE_PER_TIER) or 0)))
        except Exception:
            rr_per_tier = REFUND_RESERVE_PER_TIER
        auto_fill_rr = bool(getattr(getattr(self, "cfg", None), "auto_fill_refund_reserve", False))
        return compute_market_quotas_snapshot(
            vault_accounts,
            badges,
            custom_quotas=custom_quotas,
            running_targets=running_targets,
            profiles=list(getattr(self.cfg, "browser_profiles", []) or []),
            refund_reserve_per_tier=rr_per_tier,
            auto_fill_refund_reserve=auto_fill_rr,
            running_refund_targets=running_refund_targets,
            refund_reserve_rows=reserve_refund_rows,
        )

    def save_market_quotas(self, quotas_json: str) -> dict:
        try:
            raw = json.loads(quotas_json) if isinstance(quotas_json, str) else quotas_json
        except Exception:
            raw = {}
        if isinstance(raw, dict) and "quotas" in raw and isinstance(raw["quotas"], dict):
            raw = raw["quotas"]
        normalized = normalize_market_quotas(raw)
        sale_server = getattr(self, "_sale_server", None)
        if sale_server is not None and hasattr(sale_server, "vault"):
            sale_server.vault.update_eldorado({"market_quotas": normalized})
        snap = self._build_market_quotas_snapshot()
        self._emit_js({"type": "market_quotas", "market_quotas": snap})
        self._emit_pool_state()
        self._emit_js({"type": "toast", "text": "Quotas marché enregistrés.", "kind": "ok"})
        return snap

    def _should_route_to_refund_reserve(self, profile_id: str, canon_elo: int, *, target_elo: int = 0) -> tuple[bool, str]:
        """Return `(True, tier_key)` only when `auto_fill_refund_reserve` is enabled and tier reserve needs filling."""
        if not bool(getattr(getattr(self, "cfg", None), "auto_fill_refund_reserve", False)):
            return False, ""
        q_snap = ChessAssistantWindow._build_market_quotas_snapshot(self)
        rr_per_tier = int(q_snap.get("refund_reserve_per_tier") or 0)
        if rr_per_tier <= 0:
            return False, ""
        elo_val = int(canon_elo or target_elo or 0)
        br_key = elo_to_bracket_key(elo_val)
        if not br_key:
            return False, ""
        bracket = next((b for b in (q_snap.get("brackets") or []) if str(b.get("key") or "") == br_key), None)
        if not isinstance(bracket, dict):
            return False, ""
        if int(bracket.get("refund_count") or 0) >= rr_per_tier:
            return False, ""
        rr_targets = getattr(self, "_pool_refund_targets", None) or {}
        if profile_id in rr_targets:
            return True, br_key
        q_norm = int(bracket.get("quota") or 0)
        listed_norm = int(bracket.get("listed") or 0)
        if q_norm <= 0 or listed_norm >= q_norm:
            return True, br_key
        return False, ""

    def _lock_account_in_refund_reserve(
        self,
        profile_id: str,
        *,
        canon_elo: int,
        tier_key: str,
        rank_res: Optional[dict] = None,
        log_fn=None,
    ) -> dict:
        """Persist `refund_reserve` status in SellerVault and SQLite EmailReserveStore, locking account from sales."""
        pid = str(profile_id or "").strip()
        sale_server = getattr(self, "_sale_server", None)
        if sale_server is None:
            return {"ok": False, "error": "no_sale_server"}
        prof = self._get_profile_entry(pid) if hasattr(self, "_get_profile_entry") else {"id": pid}
        v_acc = sale_server.vault.get_account(pid, str(prof.get("username") or ""))
        uname = str(v_acc.get("username") or prof.get("username") or "").strip()
        rk = rank_res if isinstance(rank_res, dict) else {}
        blitz_v = int(rk.get("blitz") or canon_elo or v_acc.get("blitz_elo") or 0)
        bullet_v = int(rk.get("bullet") or v_acc.get("bullet_elo") or 0)
        rapid_v = int(rk.get("rapid") or v_acc.get("rapid_elo") or 0)
        now_iso = time.strftime("%Y-%m-%dT%H:%M:%S")
        save_payload = {
            "username": uname,
            "status": STATUS_REFUND_RESERVE,
            "elo_tier": str(tier_key),
            "blitz_elo": blitz_v,
            "bullet_elo": bullet_v,
            "rapid_elo": rapid_v,
            "ranks_verified_at": now_iso,
            "refund_reserved_at": now_iso,
            "offer_id": "",
            "last_listing_url": "",
        }
        sale_server.vault.save_account(pid, save_payload)
        reserve = getattr(sale_server, "reserve", None)
        if reserve is not None and hasattr(reserve, "mark_refund_reserve"):
            try:
                reserve.mark_refund_reserve(
                    v_acc.get("reserve_id") or v_acc.get("chess_email") or "",
                    profile_id=pid,
                    chess_username=uname,
                    elo_tier=str(tier_key),
                    current_elo=blitz_v,
                )
            except Exception:
                pass
        rr_map = getattr(self, "_pool_refund_targets", None)
        if isinstance(rr_map, dict):
            rr_map.pop(pid, None)
        msg = f"🛡️ {uname or pid} verrouillé en réserve refund (palier {tier_key}, {blitz_v} ELO) — non publié sur Eldorado."
        if callable(log_fn):
            log_fn(msg, "ok")
        elif hasattr(self, "_on_autopilot_log"):
            self._on_autopilot_log(pid, msg, "ok")
        if hasattr(self, "_safe_emit") and hasattr(self, "signals") and self.signals is not None:
            self._safe_emit(self.signals.sale_statuses, self._build_sale_statuses())
        if hasattr(self, "_emit_pool_state"):
            self._emit_pool_state()
        return {"ok": True, "refund_reserved": True, "tier": str(tier_key), "elo": blitz_v, "username": uname or pid}

    @staticmethod
    def _g2g_bracket_key(elo: int) -> str:
        e = int(elo or 0)
        if e >= 2400:
            return "2400"
        if e >= 2300:
            return "2300"
        if e >= 2200:
            return "2200"
        if e >= 2100:
            return "2100"
        if e >= 2000:
            return "2000"
        if e >= 1200:
            return "1300"
        return "fresh_1500" if e >= 1000 else "fresh_800"

    def _should_route_to_g2g_reserve(self, profile_id: str, cur_elo: int) -> tuple[bool, str]:
        """Per-bracket 80% Eldorado / 20% G2G split (2000+ only, ignoring bans). Sub-2000 / opening-loss always go to Eldorado."""
        tier_key = ChessAssistantWindow._g2g_bracket_key(cur_elo)
        sale_server = getattr(self, "_sale_server", None)
        pid = str(profile_id or "").strip()
        if sale_server is not None and hasattr(sale_server, "vault"):
            cur_rec_pre = ((sale_server.vault.snapshot() or {}).get("accounts") or {}).get(pid) or {}
            if bool(cur_rec_pre.get("g2g_force_dest")):
                return True, tier_key
        if not bool(getattr(self.cfg, "autopilot_g2g_reserve_enabled", True)):
            return False, tier_key
        # Accounts below 2000 (1300+ opening loss, Fresh 800/1500) must ALWAYS auto-publish on Eldorado.
        if int(cur_elo or 0) < 2000:
            return False, tier_key
        sale_server = getattr(self, "_sale_server", None)
        if sale_server is None or not hasattr(sale_server, "vault"):
            return False, tier_key
        pid = str(profile_id or "").strip()
        accs = (sale_server.vault.snapshot() or {}).get("accounts") or {}
        cur_rec = accs.get(pid) if isinstance(accs.get(pid), dict) else {}
        if bool(cur_rec.get("allow_sub_2000_sell")) or bool(cur_rec.get("fresh_account")):
            return False, tier_key
        pct = max(0, min(100, int(getattr(self.cfg, "autopilot_g2g_reserve_pct", 20))))
        if pct <= 0:
            return False, tier_key
        if pct >= 100:
            return True, tier_key
        split_since = str(getattr(self.cfg, "autopilot_g2g_split_since", "2026-12-29T06:56:00") or "").strip()
        g2g_cnt = 0
        el_cnt = 0
        for aid, rec in accs.items():
            if str(aid) == pid or not isinstance(rec, dict) or rec.get("banned"):
                continue
            r_elo = int(rec.get("blitz_elo") or rec.get("best_elo") or rec.get("initial_elo") or 0)
            r_tier = str(rec.get("g2g_tier") or "") or ChessAssistantWindow._g2g_bracket_key(r_elo)
            if r_tier != tier_key:
                continue
            gst = str(rec.get("g2g_status") or "").lower()
            st = str(rec.get("status") or "").lower()
            if gst in ("listed", "sold") or bool(rec.get("g2g_reserved")):
                ts = str(rec.get("g2g_reserved_at") or rec.get("g2g_listed_at") or rec.get("g2g_sold_at") or rec.get("updated_at") or "")
                if split_since and ts < split_since:
                    continue
                g2g_cnt += 1
            elif st in ("listed", "sold"):
                ts = str(rec.get("last_listed_at") or rec.get("sold_at") or rec.get("eldorado_sent_at") or rec.get("updated_at") or "")
                if split_since and ts < split_since:
                    continue
                el_cnt += 1
        tot = g2g_cnt + el_cnt
        # Target floor((tot + 1) * pct / 100) so at 20%: #1..#4 -> Eldorado, #5 -> G2G, #10 -> G2G, etc.
        target_g2g = ((tot + 1) * pct) // 100
        return (g2g_cnt < target_g2g), tier_key

    def _lock_account_for_g2g_sale(
        self,
        profile_id: str,
        *,
        canon_elo: int,
        tier_key: str,
        rank_res: Optional[dict] = None,
        log_fn=None,
    ) -> dict:
        """Mark a goal-reached account as `Prêt pour la vente G2G` without publishing it to Eldorado."""
        pid = str(profile_id or "").strip()
        sale_server = getattr(self, "_sale_server", None)
        if sale_server is None:
            return {"ok": False, "error": "no_sale_server"}
        prof = self._get_profile_entry(pid) if hasattr(self, "_get_profile_entry") else {"id": pid}
        v_acc = sale_server.vault.get_account(pid, str(prof.get("username") or ""))
        uname = str(v_acc.get("username") or prof.get("username") or "").strip()
        rk = rank_res if isinstance(rank_res, dict) else {}
        blitz_v = int(rk.get("blitz") or canon_elo or v_acc.get("blitz_elo") or 0)
        bullet_v = int(rk.get("bullet") or v_acc.get("bullet_elo") or 0)
        rapid_v = int(rk.get("rapid") or v_acc.get("rapid_elo") or 0)
        now_iso = time.strftime("%Y-%m-%dT%H:%M:%S")
        save_payload = {
            "username": uname,
            "g2g_status": "ready",
            "g2g_reserved": True,
            "g2g_reserved_at": now_iso,
            "g2g_tier": str(tier_key),
            "blitz_elo": blitz_v,
            "best_elo": max(blitz_v, bullet_v, rapid_v),
            "bullet_elo": bullet_v,
            "rapid_elo": rapid_v,
            "ranks_verified_at": now_iso,
        }
        sale_server.vault.save_account(pid, save_payload)
        pct = max(0, min(100, int(getattr(self.cfg, "autopilot_g2g_reserve_pct", 20))))
        lbl = f"{tier_key}+" if str(tier_key).isdigit() else str(tier_key)
        msg = f"🎯 {uname or pid} — mail & rang vérifiés OK → Prêt pour la vente G2G (quota {pct}% · palier {lbl} · {blitz_v} ELO), non publié sur Eldorado."
        if callable(log_fn):
            log_fn(msg, "ok")
        elif hasattr(self, "_on_autopilot_log"):
            self._on_autopilot_log(pid, msg, "ok")
        if hasattr(self, "_safe_emit") and hasattr(self, "signals") and self.signals is not None:
            self._safe_emit(self.signals.sale_statuses, self._build_sale_statuses())
        if hasattr(self, "_emit_pool_state"):
            self._emit_pool_state()
        return {"ok": True, "g2g_reserved": True, "tier": str(tier_key), "elo": blitz_v, "username": uname or pid}

    def fill_refund_reserve_pool(self) -> dict:
        """Launch only the accounts needed to fill missing refund-reserve tiers when strictly enabled."""
        if not bool(getattr(self.cfg, "auto_fill_refund_reserve", False)):
            msg = "Réserve refund ignorée : option « Remplir la réserve refund » non cochée."
            self._emit_js({"type": "toast", "text": msg, "kind": "warn"})
            return {"ok": False, "skipped": True, "reason": "disabled", "launched": 0}

        q_snap = ChessAssistantWindow._build_market_quotas_snapshot(self)
        smart_on = bool(getattr(self.cfg, "autopilot_smart_quota_allocation", True))
        max_cap = ChessAssistantWindow._smart_quota_max_elo(self)
        brackets = list(q_snap.get("brackets") or [])
        eligible_brackets = [
            b for b in brackets
            if (not smart_on or int(b.get("min_elo") or 0) <= max_cap)
        ]
        deficit_brackets = [b for b in eligible_brackets if int(b.get("refund_deficit") or 0) > 0]
        if not deficit_brackets:
            self._emit_js({"type": "toast", "text": "Réserve refund déjà complète : aucun palier en manque.", "kind": "ok"})
            return {"ok": True, "launched": 0, "reason": "already_full"}

        # Expand exact tier targets needed across deficit brackets (ignoring complete tiers)
        needed_targets: list[tuple[int, str]] = []
        deficit_brackets.sort(key=lambda b: (-int(b.get("refund_deficit") or 0), int(b.get("min_elo") or 0)))
        for b in deficit_brackets:
            need = max(0, int(b.get("refund_deficit") or 0))
            for _ in range(need):
                needed_targets.append((int(b.get("min_elo") or 2000), str(b.get("key") or "2000")))

        launched_items: list[tuple[str, str]] = []
        with self._pool_lock:
            self._pool_stopping = False
            self._pool_active = True
            self.cfg.autopilot_queue_enabled = True
            _persist_win_config(self)
            pending = getattr(self, "_pending_queue_launches", set())
            running_cnt = sum(1 for w in self._autopilot_workers.values() if getattr(getattr(w, "state", None), "running", False)) + len(pending)
            max_conc = ChessAssistantWindow._effective_max_concurrent(self)
            open_slots = len(needed_targets) if max_conc <= 0 else max(0, max_conc - running_cnt)
            if open_slots <= 0:
                self._emit_js({
                    "type": "toast",
                    "text": f"Slots simultanés pleins ({running_cnt}/{max_conc}) : la réserve refund sera comblée au prochain palier.",
                    "kind": "info",
                })
                return {"ok": True, "launched": 0, "needed": len(needed_targets)}
            candidates = self._get_eligible_queue_pids()
            max_to_launch = min(len(needed_targets), open_slots)
            idx_t = 0
            rr_map = getattr(self, "_pool_refund_targets", None)
            if not isinstance(rr_map, dict):
                rr_map = {}
                self._pool_refund_targets = rr_map
            for pid in candidates:
                if len(launched_items) >= max_to_launch or idx_t >= len(needed_targets):
                    break
                tgt_elo, br_key = needed_targets[idx_t]
                rr_map[pid] = int(tgt_elo)
                if self._start_autopilot_worker_locked(pid, target_elo_override=tgt_elo):
                    launched_items.append((pid, br_key))
                    self._on_autopilot_log(pid, f"Mode Réserve Refund : objectif palier {br_key} ({tgt_elo} ELO)", "info")
                    idx_t += 1
                else:
                    rr_map.pop(pid, None)
            self._emit_pool_state()

        if not launched_items:
            self._emit_js({"type": "toast", "text": "Aucun compte éligible disponible dans la file pour remplir la réserve refund.", "kind": "warn"})
            return {"ok": False, "launched": 0, "needed": len(needed_targets)}

        summary = ", ".join(f"{br}" for _, br in launched_items)
        self._emit_js({
            "type": "toast",
            "text": f"Réserve refund : {len(launched_items)} compte(s) lancé(s) ({summary}) — paliers complets ignorés.",
            "kind": "ok",
        })
        return {"ok": True, "launched": len(launched_items), "targets": launched_items}

    def use_account_for_refund(self, profile_id: str, note: str = "") -> dict:
        """Copy full refund account credentials to clipboard and transition status to `refund_delivered`."""
        pid = str(profile_id or "").strip()
        clean_note = str(note or "").strip()
        if not pid:
            return {"ok": False, "error": "Profil invalide"}
        sale_server = getattr(self, "_sale_server", None)
        if sale_server is None:
            return {"ok": False, "error": "Serveur de vente indisponible"}
        prof = self._get_profile_entry(pid) if hasattr(self, "_get_profile_entry") else {"id": pid}
        v_acc = sale_server.vault.get_account(pid, str(prof.get("username") or ""))
        reserve = getattr(sale_server, "reserve", None)
        res_entry = None
        if reserve is not None and hasattr(reserve, "get_entry_by_profile_or_username"):
            try:
                res_entry = reserve.get_entry_by_profile_or_username(pid, str(v_acc.get("username") or prof.get("username") or ""))
            except Exception:
                res_entry = None
        cur_status = str(v_acc.get("status") or (res_entry or {}).get("status") or "").lower()
        if cur_status == STATUS_REFUND_DELIVERED:
            self._emit_js({"type": "toast", "text": f"{v_acc.get('username') or pid} déjà utilisé pour un refund.", "kind": "warn"})
            return {"ok": False, "already_used": True, "error": "Déjà livré en refund"}

        uname = str(v_acc.get("username") or (res_entry or {}).get("chess_username") or prof.get("username") or pid).strip()
        elo_val = int(v_acc.get("blitz_elo") or v_acc.get("best_elo") or (res_entry or {}).get("current_elo") or 0)
        tier_val = str(v_acc.get("elo_tier") or (res_entry or {}).get("elo_tier") or elo_to_bracket_key(elo_val) or "").strip()
        merged_item = {
            "profile_id": pid,
            "username": uname,
            "elo_tier": tier_val,
            "elo": elo_val,
            "blitz_elo": elo_val,
            "bullet_elo": int(v_acc.get("bullet_elo") or 0),
            "rapid_elo": int(v_acc.get("rapid_elo") or 0),
            "chess_email": str(v_acc.get("chess_email") or (res_entry or {}).get("email") or ""),
            "chess_login": str(v_acc.get("chess_login") or v_acc.get("chess_email") or (res_entry or {}).get("email") or ""),
            "chess_password": str(v_acc.get("chess_password") or (res_entry or {}).get("chess_password") or ""),
            "mail_password": str(v_acc.get("mail_password") or (res_entry or {}).get("email_password") or ""),
            "mail_provider": str(v_acc.get("mail_provider") or (res_entry or {}).get("mail_provider") or ""),
            "mail_provider_url": str(v_acc.get("mail_provider_url") or v_acc.get("email_provider_url") or (res_entry or {}).get("mail_provider_url") or ""),
            "additional_info": str(v_acc.get("additional_info") or (res_entry or {}).get("additional_info") or ""),
            "refund_note": clean_note,
        }
        block = format_refund_delivery_block(merged_item)
        now_iso = time.strftime("%Y-%m-%dT%H:%M:%S")

        if v_acc or pid in ((sale_server.vault.snapshot() or {}).get("accounts") or {}) or not pid.startswith("reserve_"):
            sale_server.vault.save_account(pid, {
                "username": uname,
                "status": STATUS_REFUND_DELIVERED,
                "elo_tier": tier_val,
                "refund_delivered_at": now_iso,
                "refund_note": clean_note,
            })
        if reserve is not None and hasattr(reserve, "mark_refund_delivered"):
            try:
                reserve.mark_refund_delivered(
                    v_acc.get("reserve_id") or merged_item["chess_email"] or "",
                    profile_id=pid,
                    chess_username=uname,
                    refund_note=clean_note,
                )
            except Exception:
                pass

        try:
            cb = QApplication.clipboard()
            if cb is not None:
                cb.setText(block)
        except Exception:
            pass

        if hasattr(self, "_safe_emit") and hasattr(self, "signals") and self.signals is not None:
            self._safe_emit(self.signals.sale_statuses, self._build_sale_statuses())
        else:
            self._emit_js({"type": "market_quotas", "market_quotas": ChessAssistantWindow._build_market_quotas_snapshot(self)})
        if hasattr(self, "_emit_pool_state"):
            self._emit_pool_state()
        self._emit_js({
            "type": "refund_copied",
            "profile_id": pid,
            "username": uname,
            "text": block,
        })
        self._emit_js({
            "type": "toast",
            "text": f"📋 {uname} copié et passé en refund_delivered !",
            "kind": "ok",
        })
        return {
            "ok": True,
            "profile_id": pid,
            "username": uname,
            "status": STATUS_REFUND_DELIVERED,
            "refund_delivered_at": now_iso,
            "refund_note": clean_note,
            "delivery_block": block,
        }

    def _build_profile_delivery_snapshot(self, profile_id: str) -> dict:
        """Assemble exact 6-line client delivery block & account metadata for any profile."""
        from mail_providers import resolve_mail_provider_info

        pid = str(profile_id or "").strip()
        prof = self._get_profile_entry(pid) if hasattr(self, "_get_profile_entry") else {"id": pid}
        sale_server = getattr(self, "_sale_server", None)
        vault = getattr(sale_server, "vault", None)
        reserve = getattr(sale_server, "reserve", None)

        v_acc = vault.get_account(pid, str(prof.get("username") or "")) if vault is not None else {}
        creds = self._lookup_profile_credentials(pid, str(prof.get("username") or "")) if hasattr(self, "_lookup_profile_credentials") else {}
        uname = str(v_acc.get("username") or creds.get("username") or prof.get("username") or pid).strip()
        res_entry = None
        if reserve is not None and hasattr(reserve, "get_entry_by_profile_or_username"):
            try:
                res_entry = reserve.get_entry_by_profile_or_username(pid, uname)
            except Exception:
                res_entry = None

        chess_email = str(v_acc.get("chess_email") or creds.get("chess_email") or (res_entry or {}).get("email") or "").strip()
        chess_login = str(v_acc.get("chess_login") or creds.get("chess_login") or chess_email or uname).strip()
        chess_password = str(v_acc.get("chess_password") or creds.get("chess_password") or (res_entry or {}).get("chess_password") or "")
        mail_password = str(v_acc.get("mail_password") or creds.get("email_password") or (res_entry or {}).get("email_password") or "") or chess_password

        el_defaults = ((vault.snapshot() or {}).get("eldorado") or {}) if vault is not None else {}
        default_prov = str(el_defaults.get("default_mail_provider") or getattr(self.cfg, "default_mail_provider", "outlook") or "outlook")
        prov_info = resolve_mail_provider_info(
            email=chess_email or (chess_login if "@" in chess_login else ""),
            stored_provider=str(v_acc.get("mail_provider") or (res_entry or {}).get("mail_provider") or ""),
            stored_url=str(v_acc.get("mail_provider_url") or v_acc.get("email_provider_url") or (res_entry or {}).get("mail_provider_url") or ""),
            default_provider=default_prov,
        )
        mail_provider_url = str(prov_info.get("provider_url") or "")

        badges = self._get_badges_snapshot() if hasattr(self, "_get_badges_snapshot") else {}
        b_info = badges.get(uname.lower()) or badges.get(pid.lower()) or {}
        ratings_map = (b_info.get("ratings") or {}) if isinstance(b_info, dict) else {}
        blitz_v = int(ratings_map.get("blitz") or v_acc.get("blitz_elo") or 0)
        bullet_v = int(ratings_map.get("bullet") or v_acc.get("bullet_elo") or 0)
        rapid_v = int(ratings_map.get("rapid") or v_acc.get("rapid_elo") or 0)
        elo_parts: list[str] = []
        if blitz_v > 0:
            elo_parts.append(f"Blitz {blitz_v}")
        if bullet_v > 0:
            elo_parts.append(f"Bullet {bullet_v}")
        if rapid_v > 0:
            elo_parts.append(f"Rapide {rapid_v}")

        delivery_block = "\n".join([
            f"Chess.com Username: {uname}",
            f"Chess.com Login: {chess_login}",
            f"Chess.com Email: {chess_email}",
            f"Chess.com Password: {chess_password}",
            f"Email Password: {mail_password}",
            f"Email Provider: {mail_provider_url}",
        ]).strip()

        cur_status = str(v_acc.get("status") or "ready").lower()
        had_listing = bool(
            cur_status == "listed"
            or str(v_acc.get("offer_id") or "").strip()
            or str(v_acc.get("last_listing_url") or "").strip()
        )
        return {
            "ok": True,
            "profile_id": pid,
            "label": str(prof.get("label") or pid),
            "username": uname,
            "status": cur_status,
            "has_listing": had_listing,
            "offer_id": str(v_acc.get("offer_id") or ""),
            "elo_summary": " · ".join(elo_parts) if elo_parts else "Non classé",
            "mail_provider_url": mail_provider_url,
            "note": str(v_acc.get("refund_note") or v_acc.get("eldorado_order_id") or ""),
            "delivery_block": delivery_block,
            "v_acc": v_acc,
            "mail_provider": str(prov_info.get("provider") or ""),
        }

    def get_account_delivery_preview(self, profile_id: str) -> dict:
        """Emit exact client delivery log preview to UI without changing sale status."""
        pid = str(profile_id or "").strip()
        if not pid:
            return {"ok": False, "error": "Profil invalide"}
        snap = ChessAssistantWindow._build_profile_delivery_snapshot(self, pid)
        ui_payload = {k: v for k, v in snap.items() if k != "v_acc"}
        self._emit_js({"type": "delivery_preview", "payload": ui_payload})
        return ui_payload

    def mark_account_sold_and_copy(self, profile_id: str, note: str = "") -> dict:
        """Mark account sold across Vault/SQLite, delete active Eldorado offer, and copy 6-line logs."""
        pid = str(profile_id or "").strip()
        clean_note = str(note or "").strip()
        if not pid or pid == "default":
            return {"ok": False, "error": "Profil invalide"}
        sale_server = getattr(self, "_sale_server", None)
        if sale_server is None:
            return {"ok": False, "error": "Serveur de vente indisponible"}

        # Stop any active Autopilot or queued target on this profile before selling
        workers = getattr(self, "_autopilot_workers", None) or {}
        w = workers.get(pid)
        if w is not None and getattr(getattr(w, "state", None), "running", False):
            try:
                w.stop()
            except Exception:
                pass
        for set_attr in ("_pending_queue_launches", "_pool_manual_stopped"):
            s_obj = getattr(self, set_attr, None)
            if isinstance(s_obj, set):
                if set_attr == "_pool_manual_stopped":
                    s_obj.add(pid)
                else:
                    s_obj.discard(pid)

        snap = ChessAssistantWindow._build_profile_delivery_snapshot(self, pid)
        uname = snap["username"]
        prev_acc = dict(snap.get("v_acc") or {})
        block = snap["delivery_block"]
        now_iso = time.strftime("%Y-%m-%dT%H:%M:%S")
        save_payload = {
            "username": uname,
            "chess_email": snap["delivery_block"].splitlines()[2].split(": ", 1)[-1] if len(snap["delivery_block"].splitlines()) > 2 else "",
            "chess_login": snap["delivery_block"].splitlines()[1].split(": ", 1)[-1] if len(snap["delivery_block"].splitlines()) > 1 else "",
            "chess_password": snap["delivery_block"].splitlines()[3].split(": ", 1)[-1] if len(snap["delivery_block"].splitlines()) > 3 else "",
            "mail_password": snap["delivery_block"].splitlines()[4].split(": ", 1)[-1] if len(snap["delivery_block"].splitlines()) > 4 else "",
            "mail_provider": snap.get("mail_provider") or "",
            "mail_provider_url": snap.get("mail_provider_url") or "",
            "status": "sold",
            "sold_at": str(prev_acc.get("sold_at") or now_iso),
            "offer_id": "",
            "last_listing_url": "",
        }
        if clean_note:
            save_payload["refund_note"] = clean_note
        saved = sale_server.vault.save_account(pid, save_payload)

        reserve = getattr(sale_server, "reserve", None)
        if reserve is not None and hasattr(reserve, "mark_delivered_eldorado"):
            target_res = saved.get("reserve_id") or save_payload["chess_email"] or uname or pid
            try:
                reserve.mark_delivered_eldorado(target_res, order_id=clean_note)
            except Exception:
                pass

        try:
            cb = QApplication.clipboard()
            if cb is not None:
                cb.setText(block)
        except Exception:
            pass

        eldorado_removed = False
        if snap["has_listing"] and hasattr(sale_server, "api"):
            rec_for_rm = dict(prev_acc)
            rec_for_rm.update({"username": uname, "chess_email": save_payload["chess_email"], "status": "sold"})
            def _bg_del() -> None:
                try:
                    res_rm = sale_server.api.remove_active_offer_for_account(rec_for_rm, allow_sold_manual=True)
                    if res_rm.get("removed"):
                        self._emit_js({"type": "toast", "text": f"Annonce Eldorado supprimée pour {uname}", "kind": "ok"})
                    elif res_rm.get("error"):
                        self._emit_js({"type": "toast", "text": f"Offre Eldorado non retirée ({uname}) : {res_rm['error']}", "kind": "warn"})
                except Exception as exc:
                    self._emit_js({"type": "toast", "text": f"Suppression Eldorado ({uname}) : {exc}", "kind": "warn"})

            if getattr(self, "_sync_remove_offer_in_tests", False):
                res_rm = sale_server.api.remove_active_offer_for_account(rec_for_rm, allow_sold_manual=True)
                eldorado_removed = bool(res_rm.get("removed"))
            else:
                threading.Thread(target=_bg_del, daemon=True).start()

        if hasattr(self, "_safe_emit") and hasattr(self, "signals") and self.signals is not None:
            self._safe_emit(self.signals.sale_statuses, self._build_sale_statuses())
        if hasattr(self, "_emit_pool_state"):
            self._emit_pool_state()

        ui_payload = {
            "ok": True,
            "profile_id": pid,
            "label": snap["label"],
            "username": uname,
            "status": "sold",
            "has_listing": False,
            "offer_id": "",
            "elo_summary": snap["elo_summary"],
            "note": clean_note,
            "delivery_block": block,
            "eldorado_offer_removed": eldorado_removed,
        }
        self._emit_js({"type": "delivery_preview", "payload": ui_payload})
        self._emit_js({
            "type": "toast",
            "text": f"📋 {uname} passé en Vendu et logs copiés dans le presse-papiers !",
            "kind": "ok",
        })
        return ui_payload

    def _smart_quota_max_elo(self) -> int:
        raw = getattr(getattr(self, "cfg", None), "autopilot_smart_quota_max_elo", 2200)
        try:
            val = int(raw or 2200)
        except Exception:
            val = 2200
        return max(2000, min(2400, (val // 100) * 100))

    def _effective_pool_target_for_elo(self, cur_r: Optional[int], quotas_snap: Optional[dict] = None) -> int:
        if not bool(getattr(self.cfg, "autopilot_smart_quota_allocation", True)):
            return int(getattr(self.cfg, "autopilot_target_elo", 2000) or 2000)
        max_cap = ChessAssistantWindow._smart_quota_max_elo(self)
        q_snap = quotas_snap if isinstance(quotas_snap, dict) else ChessAssistantWindow._build_market_quotas_snapshot(self)
        brackets = [
            b
            for b in (q_snap.get("brackets") or [])
            if int(b.get("quota") or 0) > 0 and int(b.get("min_elo") or 0) <= max_cap
        ]
        if not brackets:
            return min(max_cap, int(getattr(self.cfg, "autopilot_target_elo", 2000) or 2000))
        max_active = max(int(b.get("min_elo") or 2000) for b in brackets)
        if cur_r is None:
            return max_active
        if cur_r >= max_active:
            return max_active
        if cur_r < 2000:
            return min(int(b.get("min_elo") or 2000) for b in brackets)
        cur_floor = 2400 if cur_r >= 2400 else (cur_r // 100) * 100
        upper_deficit = [
            int(b.get("min_elo") or 0)
            for b in brackets
            if int(b.get("min_elo") or 0) > cur_floor and int(b.get("deficit") or 0) > 0
        ]
        if upper_deficit:
            return max(upper_deficit)
        return cur_floor

    def _assign_smart_target_for_profile(self, pid: str, uname: str = "") -> tuple[int, str]:
        q_snap = ChessAssistantWindow._build_market_quotas_snapshot(self)
        badges = self._get_badges_snapshot() if hasattr(self, "_get_badges_snapshot") else {}
        if not uname and hasattr(self, "cfg"):
            for p in getattr(self.cfg, "browser_profiles", []) or []:
                if isinstance(p, dict) and str(p.get("id") or "") == pid:
                    uname = str(p.get("username") or "").strip()
                    break
        tc_cat = TIME_CONTROL_META.get(str(getattr(self.cfg, "autopilot_time_control", "10") or "10"), {}).get("category", "blitz")
        b = (badges.get(uname.lower()) if uname else None) or badges.get(pid.lower()) or {}
        ratings_dict = b.get("ratings") if isinstance(b.get("ratings"), dict) else {}
        cur_r = ratings_dict.get(tc_cat)
        if not isinstance(cur_r, int) or cur_r <= 0:
            for rk in ("blitz", "bullet", "rapid"):
                rv = ratings_dict.get(rk)
                if isinstance(rv, int) and rv > 0:
                    cur_r = rv
                    break
        if not isinstance(cur_r, int) or cur_r <= 0:
            ap_st = getattr(self, "_ap_states", {}).get(pid) or {}
            if isinstance(ap_st.get("current_rating"), int):
                cur_r = int(ap_st["current_rating"])
            else:
                cur_r = 0
        max_cap = ChessAssistantWindow._smart_quota_max_elo(self)
        # Fresh account that lost its opening game (<1500) cannot climb cleanly high — cap at 2000
        if 0 < cur_r < 1490:
            return 2000, "2000"
        assigned_map = dict(getattr(self, "_pool_assigned_targets", None) or {})
        assigned_map.pop(pid, None)
        pick_floor = cur_r
        if cur_r >= 2000:
            near_hit = find_near_next_bracket_target(cur_r, q_snap, max_target_elo=max_cap)
            if near_hit is not None:
                return near_hit
            brackets = [
                br
                for br in (q_snap.get("brackets") or [])
                if int(br.get("quota") or 0) > 0 and int(br.get("min_elo") or 0) <= max_cap
            ]
            cur_floor = 2400 if cur_r >= 2400 else (cur_r // 100) * 100
            next_floor = min(max_cap, cur_floor + 100)
            if any(int(br.get("min_elo") or 0) > cur_floor and int(br.get("deficit") or 0) > 0 for br in brackets):
                pick_floor = next_floor
        if bool(getattr(getattr(self, "cfg", None), "auto_fill_refund_reserve", False)):
            normal_deficits = [
                br for br in (q_snap.get("brackets") or [])
                if int(br.get("min_elo") or 0) <= max_cap and int(br.get("quota") or 0) > 0 and int(br.get("deficit") or 0) > 0
            ]
            if not normal_deficits:
                rr_deficits = [
                    br for br in (q_snap.get("brackets") or [])
                    if int(br.get("min_elo") or 0) <= max_cap and int(br.get("refund_deficit") or 0) > 0
                ]
                if rr_deficits:
                    rr_deficits.sort(key=lambda b_item: (-int(b_item.get("refund_deficit") or 0), int(b_item.get("min_elo") or 0)))
                    chosen_br = rr_deficits[0]
                    return int(chosen_br.get("min_elo") or 2000), str(chosen_br.get("key") or "2000")
        return pick_smart_quota_target_elo(
            pick_floor,
            q_snap,
            assigned_targets=assigned_map,
            base_target_elo=int(getattr(self.cfg, "autopilot_target_elo", 2200) or 2200),
            max_target_elo=max_cap,
        )

    def _resolve_near_next_bracket_upgrade(self, pid: str, current_rating: int, _current_target: int) -> Optional[int]:
        """Thread-safely decide whether a worker finishing near the next ELO bracket should step up live."""
        if not bool(getattr(self.cfg, "autopilot_smart_quota_allocation", True)):
            return None
        pool_lock = getattr(self, "_pool_lock", None)

        def _decide() -> Optional[int]:
            q_snap = ChessAssistantWindow._build_market_quotas_snapshot(self)
            max_cap = ChessAssistantWindow._smart_quota_max_elo(self)
            hit = find_near_next_bracket_target(current_rating, q_snap, max_target_elo=max_cap)
            if hit is None:
                return None
            next_elo = int(hit[0])
            assigned = getattr(self, "_pool_assigned_targets", None)
            if not isinstance(assigned, dict):
                self._pool_assigned_targets = {}
                assigned = self._pool_assigned_targets
            assigned[pid] = next_elo
            return next_elo

        if pool_lock is not None:
            with pool_lock:
                return _decide()
        return _decide()

    def _profile_needs_post_blitz_calibration(
        self,
        badge: Optional[dict],
        ap_st: Optional[dict],
        vault_acc: Optional[dict],
        tc_cat: str,
    ) -> bool:
        """Return True when a Blitz-target account still lacks verified Bullet or Rapid calibration games."""
        if tc_cat != "blitz" or not bool(getattr(self.cfg, "autopilot_calibrate_bullet_rapid", True)):
            return False
        if not isinstance(badge, dict):
            return False
        gc = badge.get("game_counts")
        if not isinstance(gc, dict) and not badge.get("cached"):
            return False
        gc_dict = gc if isinstance(gc, dict) else {}
        r_dict = badge.get("ratings") if isinstance(badge.get("ratings"), dict) else {}
        vr_dict = ap_st.get("verified_ratings") if isinstance(ap_st, dict) and isinstance(ap_st.get("verified_ratings"), dict) else {}
        v_dict = vault_acc if isinstance(vault_acc, dict) else {}

        def _mode_ok(mode_key: str, vault_key: str) -> bool:
            if isinstance(vr_dict.get(mode_key), int) and vr_dict[mode_key] > 0:
                return True
            if isinstance(v_dict.get(vault_key), int) and v_dict[vault_key] > 0:
                return True
            rv = r_dict.get(mode_key)
            if isinstance(rv, int) and rv > 0:
                return int(gc_dict.get(mode_key) or 1) > 0
            return False

        return not (_mode_ok("bullet", "bullet_elo") and _mode_ok("rapid", "rapid_elo"))

    def _is_profile_eligible_for_pool(
        self,
        profile: dict[str, str],
        sale_map: dict[str, str],
        vault_accounts: dict[str, dict],
        badges: dict[str, dict],
        tc_cat: str,
        target_elo: int,
        smart_quotas: Optional[bool] = None,
        quotas_snap: Optional[dict] = None,
        ignore_cooldown: bool = False,
    ) -> tuple[bool, str]:
        """Return (eligible, queue_state_reason) for pool execution."""
        pid = str(profile.get("id") or "")
        if not pid or pid == "default":
            return False, "default"
        ap_st = getattr(self, "_ap_states", {}).get(pid) or {}
        live_w = (getattr(self, "_autopilot_workers", None) or {}).get(pid)
        w_running = bool(getattr(getattr(live_w, "state", None), "running", False))
        if ap_st.get("running") or w_running:
            if str(ap_st.get("phase") or "") == "relogin":
                return False, QUEUE_RELOGIN
            return False, QUEUE_RUNNING
        if pid in set(getattr(self.cfg, "autopilot_pool_excluded", []) or []):
            return False, "excluded"
        if pid in (getattr(self, "_pool_error_blocked", None) or set()):
            return False, "error"
        if not ignore_cooldown:
            cd_map = getattr(self, "_pool_cooldown_until", None) or {}
            if float(cd_map.get(pid) or 0.0) > time.monotonic():
                return False, QUEUE_COOLDOWN
        uname = str(profile.get("username") or "").strip()
        v_acc = vault_accounts.get(pid) if isinstance(vault_accounts.get(pid), dict) else {}
        if v_acc and v_acc.get("banned"):
            return False, QUEUE_BANNED
        st = str(sale_map.get(pid) or "").lower()
        gst = str((v_acc or {}).get("g2g_status") or "").lower()
        if st in ("listed", "sold", "refund_reserve", "refund_delivered") or gst in ("listed", "sold"):
            return False, QUEUE_GOAL_REACHED
        use_smart = bool(getattr(self.cfg, "autopilot_smart_quota_allocation", True)) if smart_quotas is None else bool(smart_quotas)
        cur_r: Optional[int] = None
        needs_calibration = False
        if uname:
            b = badges.get(uname.lower()) or badges.get(pid.lower()) or {}
            if b.get("banned"):
                return False, QUEUE_BANNED
            needs_calibration = ChessAssistantWindow._profile_needs_post_blitz_calibration(self, b, ap_st, v_acc, tc_cat)
            r_val = (b.get("ratings") or {}).get(tc_cat)
            if isinstance(r_val, int):
                cur_r = r_val
                eff_target = (
                    ChessAssistantWindow._effective_pool_target_for_elo(self, cur_r, quotas_snap)
                    if use_smart
                    else target_elo
                )
                if cur_r >= eff_target and not needs_calibration:
                    return False, QUEUE_GOAL_REACHED
        else:
            b = badges.get(pid.lower()) or {}
            if b.get("banned"):
                return False, QUEUE_BANNED
        if str(ap_st.get("phase") or "") == "done":
            pending_pub = pid in (getattr(self, "_auto_publish_timers", None) or {}) or pid in (getattr(self, "_auto_publish_inflight", None) or set())
            if pending_pub or not needs_calibration:
                if pending_pub:
                    return False, QUEUE_GOAL_REACHED
                if cur_r is None:
                    if not use_smart or pid in (getattr(self, "_queue_advanced_for", None) or set()):
                        return False, QUEUE_GOAL_REACHED
                else:
                    eff_done_target = (
                        ChessAssistantWindow._effective_pool_target_for_elo(self, cur_r, quotas_snap)
                        if use_smart
                        else target_elo
                    )
                    if cur_r >= eff_done_target:
                        return False, QUEUE_GOAL_REACHED
        if not uname:
            creds = (
                self._lookup_profile_credentials(pid, "")
                if hasattr(self, "_lookup_profile_credentials")
                else {}
            )
            if not (creds.get("chess_login") and creds.get("chess_password")):
                return False, "no_username"
        return True, QUEUE_QUEUED

    def _get_eligible_queue_pids(self, exclude_pids: Optional[set[str]] = None) -> list[str]:
        normalize_browser_profiles(self.cfg, BASE_DIR)
        sale_map = self._build_sale_statuses() if hasattr(self, "_build_sale_statuses") else {}
        vault_accounts = {}
        sale_srv = getattr(self, "_sale_server", None)
        if sale_srv is not None and hasattr(sale_srv, "vault"):
            vault_accounts = (sale_srv.vault.snapshot() or {}).get("accounts", {})
        badges = self._get_badges_snapshot() if hasattr(self, "_get_badges_snapshot") else {}
        tc_cat = TIME_CONTROL_META.get(str(self.cfg.autopilot_time_control or "10"), {}).get("category", "blitz")
        target_elo = int(self.cfg.autopilot_target_elo or 2000)
        use_smart = bool(getattr(self.cfg, "autopilot_smart_quota_allocation", True))
        quotas_snap = ChessAssistantWindow._build_market_quotas_snapshot(self) if use_smart else None
        pending = getattr(self, "_pending_queue_launches", set())
        manual_stopped_set = set(getattr(self, "_pool_manual_stopped", None) or set())
        excl = (exclude_pids or set()) | set(pending) | manual_stopped_set
        eligible: list[str] = []
        eligible_ranked: list[tuple[tuple[int, int, int, float, int], str]] = []
        brackets = [br for br in ((quotas_snap or {}).get("brackets") or []) if int(br.get("quota") or 0) > 0] if use_smart else []
        released_map = getattr(self, "_pool_cooldown_released_at", None) or {}
        cycles_map = getattr(self, "_pool_rotation_cycles", None) or {}
        for idx, p in enumerate(self.cfg.browser_profiles):
            pid = str(p.get("id") or "")
            if pid in excl:
                continue
            ok, _ = ChessAssistantWindow._is_profile_eligible_for_pool(
                self, p, sale_map, vault_accounts, badges, tc_cat, target_elo,
                smart_quotas=use_smart, quotas_snap=quotas_snap,
            )
            if ok:
                eligible.append(pid)
                if use_smart:
                    uname = str(p.get("username") or "").strip().lower()
                    b = (badges.get(uname) if uname else None) or badges.get(pid.lower()) or {}
                    cur_r = (b.get("ratings") or {}).get(tc_cat)
                    if not isinstance(cur_r, int) or cur_r <= 0:
                        cur_r = int(((getattr(self, "_ap_states", {}) or {}).get(pid) or {}).get("current_rating") or 0)
                    rel_ts = float(released_map.get(pid) or 0.0)
                    rot_cnt = int(cycles_map.get(pid) or 0)
                    rank_key: tuple[int, int, int, float, int] = (2, rot_cnt, 0, rel_ts, idx)
                    if isinstance(cur_r, int) and cur_r >= 2000:
                        max_cap_q = ChessAssistantWindow._smart_quota_max_elo(self)
                        cur_floor = 2400 if cur_r >= 2400 else (cur_r // 100) * 100
                        next_floor = min(max_cap_q, cur_floor + 100)
                        near_br = (
                            next((br for br in brackets if int(br.get("min_elo") or 0) == next_floor), None)
                            if cur_floor < max_cap_q and (next_floor - cur_r) <= NEAR_NEXT_BRACKET_THRESHOLD
                            else None
                        )
                        if near_br is not None and int(near_br.get("deficit") or 0) > 0:
                            # Closest accounts to the next tier (e.g. 2160 -> 2200) launch first
                            rank_key = (0, 0, next_floor - cur_r, rel_ts, idx)
                        elif rel_ts > 0.0 or rot_cnt > 0:
                            # Prioritize accounts that finished cooling down oldest & had fewer rotations (no starvation)
                            rank_key = (1, rot_cnt, -cur_r, rel_ts, idx)
                        else:
                            rank_key = (1, 0, -cur_r, 0.0, idx)
                    eligible_ranked.append((rank_key, pid))
        if use_smart and eligible_ranked:
            eligible_ranked.sort(key=lambda pair: pair[0])
            return [pid for _, pid in eligible_ranked]
        return eligible

    def _build_pool_snapshot(self, vault_snap: Optional[dict] = None, quotas_snap: Optional[dict] = None) -> dict:
        normalize_browser_profiles(self.cfg, BASE_DIR)
        sale_server = getattr(self, "_sale_server", None)
        if vault_snap is None:
            vault_snap = (sale_server.vault.snapshot() or {}) if sale_server is not None else {}
        vault_accounts = vault_snap.get("accounts") or {}
        sale_map = {
            str(pid): str(rec["status"])
            for pid, rec in vault_accounts.items()
            if isinstance(rec, dict) and rec.get("status")
        }
        badges = self._get_badges_snapshot()
        tc_cat = TIME_CONTROL_META.get(str(self.cfg.autopilot_time_control or "10"), {}).get("category", "blitz")
        target_elo = int(self.cfg.autopilot_target_elo or 2000)
        use_smart = bool(getattr(self.cfg, "autopilot_smart_quota_allocation", True))
        if use_smart and quotas_snap is None:
            quotas_snap = ChessAssistantWindow._build_market_quotas_snapshot(self, vault_snap=vault_snap)
        elif not use_smart:
            quotas_snap = None
        max_conc = ChessAssistantWindow._effective_max_concurrent(self)
        states_by_pid: dict[str, str] = {}
        active_pids: list[str] = []
        queued_pids: list[str] = []
        cooldown_pids: list[str] = []
        cooldown_remaining: dict[str, int] = {}
        goal_reached_pids: list[str] = []
        banned_pids: list[str] = []
        relogin_pids: list[str] = []
        now_m = time.monotonic()
        cd_map = getattr(self, "_pool_cooldown_until", None) or {}
        stopping_count = sum(
            1 for w in self._autopilot_workers.values()
            if w.state.running and getattr(w, "stop_after_game_event", None) and w.stop_after_game_event.is_set()
        )

        for p in self.cfg.browser_profiles:
            pid = str(p.get("id") or "")
            if not pid or pid == "default":
                continue
            ok, why = ChessAssistantWindow._is_profile_eligible_for_pool(
                self, p, sale_map, vault_accounts, badges, tc_cat, target_elo,
                smart_quotas=use_smart, quotas_snap=quotas_snap,
            )
            states_by_pid[pid] = why
            if why == QUEUE_RUNNING:
                active_pids.append(pid)
            elif why == QUEUE_RELOGIN:
                active_pids.append(pid)
                relogin_pids.append(pid)
            elif why == QUEUE_QUEUED:
                queued_pids.append(pid)
            elif why == QUEUE_COOLDOWN:
                cooldown_pids.append(pid)
                rem_sec = max(1, int(float(cd_map.get(pid) or 0.0) - now_m))
                cooldown_remaining[pid] = rem_sec
            elif why == QUEUE_GOAL_REACHED:
                goal_reached_pids.append(pid)
            elif why == QUEUE_BANNED:
                banned_pids.append(pid)

        return {
            "max_concurrent": max_conc,
            "base_max_concurrent": max(0, int(getattr(self.cfg, "autopilot_max_concurrent", 0) or 0)),
            "gaming_mode_enabled": bool(getattr(self.cfg, "gaming_mode_enabled", False)),
            "unlimited": max_conc <= 0,
            "queue_enabled": bool(getattr(self.cfg, "autopilot_queue_enabled", False)),
            "smart_quotas": use_smart,
            "active_count": len(active_pids),
            "queued_count": len(queued_pids),
            "cooldown_count": len(cooldown_pids),
            "goal_reached_count": len(goal_reached_pids),
            "banned_count": len(banned_pids),
            "relogin_count": len(relogin_pids),
            "stopping_count": stopping_count,
            "pool_stopping": bool(getattr(self, "_pool_stopping", False)),
            "active_pids": active_pids,
            "queued_pids": queued_pids,
            "cooldown_pids": cooldown_pids,
            "cooldown_remaining": cooldown_remaining,
            "states_by_profile": states_by_pid,
            "assigned_targets": dict(getattr(self, "_pool_assigned_targets", None) or {}),
        }

    def _emit_pool_state(self) -> None:
        ChessAssistantWindow._sync_keep_awake_state(self)
        sale_server = getattr(self, "_sale_server", None)
        vault_snap = (sale_server.vault.snapshot() or {}) if sale_server is not None else {}
        quotas = ChessAssistantWindow._build_market_quotas_snapshot(self, vault_snap=vault_snap)
        self._emit_js({
            "type": "pool_state",
            "pool": ChessAssistantWindow._build_pool_snapshot(self, vault_snap=vault_snap, quotas_snap=quotas),
            "market_quotas": quotas,
        })

    def _pick_next_autopilot_profile(self, exclude_pid: str = "") -> str:
        """Select the next eligible profile not banned/listed/sold and below target ELO."""
        excl: set[str] = set(getattr(self, "_pool_manual_stopped", set()) or set())
        if exclude_pid:
            excl.add(exclude_pid)
        candidates = ChessAssistantWindow._get_eligible_queue_pids(self, exclude_pids=excl)
        return candidates[0] if candidates else ""

    def _has_other_pool_candidate(self, exclude_pid: str = "") -> bool:
        """Return True if at least one non-cooling eligible account is waiting to take the Pool slot."""
        return bool(ChessAssistantWindow._pick_next_autopilot_profile(self, exclude_pid=exclude_pid))

    def _count_waiting_pool_backups(self, exclude_pid: str = "") -> int:
        """Return total number of non-cooling accounts waiting behind running slots."""
        excl: set[str] = set(getattr(self, "_pool_manual_stopped", set()) or set())
        if exclude_pid:
            excl.add(exclude_pid)
        return len(ChessAssistantWindow._get_eligible_queue_pids(self, exclude_pids=excl))

    def _set_pool_cooldown(self, profile_id: str, duration_sec: float, reason: str = "rotated") -> None:
        cd_map = getattr(self, "_pool_cooldown_until", None)
        if not isinstance(cd_map, dict):
            cd_map = {}
            self._pool_cooldown_until = cd_map
        reasons = getattr(self, "_pool_cooldown_reasons", None)
        if not isinstance(reasons, dict):
            reasons = {}
            self._pool_cooldown_reasons = reasons
        durations = getattr(self, "_pool_cooldown_duration", None)
        if not isinstance(durations, dict):
            durations = {}
            self._pool_cooldown_duration = durations
        dur = max(1.0, float(duration_sec or 60.0))
        cd_map[profile_id] = time.monotonic() + dur
        reasons[profile_id] = str(reason or "rotated")
        durations[profile_id] = dur

    def _clear_pool_cooldown(self, profile_id: str = "") -> None:
        for attr in ("_pool_cooldown_until", "_pool_cooldown_reasons", "_pool_cooldown_duration"):
            d = getattr(self, attr, None)
            if isinstance(d, dict):
                if profile_id:
                    d.pop(profile_id, None)
                else:
                    d.clear()

    def _rebalance_pool_pauses_locked(
        self,
        *,
        now_m: Optional[float] = None,
        open_slots: Optional[int] = None,
        exclude_pids: Optional[set[str]] = None,
        allow_fallback_self: bool = False,
    ) -> dict[str, list[str]]:
        """
        Keep spaced pauses when backups are plentiful, accelerate them when ready reserve drops
        below max_concurrent, and end them immediately whenever an active slot would wait.
        """
        cd_map = getattr(self, "_pool_cooldown_until", None)
        if not isinstance(cd_map, dict) or not cd_map:
            return {"released": [], "accelerated": []}
        now_ts = time.monotonic() if now_m is None else float(now_m)
        reasons = getattr(self, "_pool_cooldown_reasons", None)
        if not isinstance(reasons, dict):
            reasons = {}
        durations = getattr(self, "_pool_cooldown_duration", None)
        if not isinstance(durations, dict):
            durations = {}
        rel_map = getattr(self, "_pool_cooldown_released_at", None)
        if not isinstance(rel_map, dict):
            rel_map = {}
            self._pool_cooldown_released_at = rel_map
        adv = getattr(self, "_queue_advanced_for", None)

        max_conc = ChessAssistantWindow._effective_max_concurrent(self)
        workers = getattr(self, "_autopilot_workers", None) or {}
        pending = getattr(self, "_pending_queue_launches", None) or set()
        excl_input = set(exclude_pids or set())
        if open_slots is None:
            running_cnt = sum(
                1 for k, w in workers.items()
                if k not in excl_input and getattr(getattr(w, "state", None), "running", False)
            ) + len(pending)
            eff_open = max(0, max_conc - running_cnt) if max_conc > 0 else len(cd_map)
        else:
            eff_open = max(0, int(open_slots))

        ready_pids = ChessAssistantWindow._get_eligible_queue_pids(self, exclude_pids=excl_input)
        ready_cnt = len(ready_pids)
        buffer_target = max_conc if max_conc > 0 else 0

        if hasattr(self, "cfg"):
            normalize_browser_profiles(self.cfg, BASE_DIR)
        sale_map = self._build_sale_statuses() if hasattr(self, "_build_sale_statuses") else {}
        vault_accounts = {}
        sale_srv = getattr(self, "_sale_server", None)
        if sale_srv is not None and hasattr(sale_srv, "vault"):
            vault_accounts = (sale_srv.vault.snapshot() or {}).get("accounts", {})
        badges = self._get_badges_snapshot() if hasattr(self, "_get_badges_snapshot") else {}
        tc_ctrl = str(getattr(getattr(self, "cfg", None), "autopilot_time_control", "10") or "10")
        tc_cat = TIME_CONTROL_META.get(tc_ctrl, {}).get("category", "blitz")
        target_elo = int(getattr(getattr(self, "cfg", None), "autopilot_target_elo", 2000) or 2000)
        use_smart = bool(getattr(getattr(self, "cfg", None), "autopilot_smart_quota_allocation", True))
        quotas_snap = ChessAssistantWindow._build_market_quotas_snapshot(self) if use_smart else None
        manual_stopped = set(getattr(self, "_pool_manual_stopped", None) or set())
        err_blocked = set(getattr(self, "_pool_error_blocked", None) or set())
        profiles = list(getattr(getattr(self, "cfg", None), "browser_profiles", []) or [])
        prof_by_id = {str(p.get("id") or ""): p for p in profiles if p.get("id")}

        def _collect_candidates(ignore_excl: bool = False) -> list[tuple[int, float, str, str]]:
            items: list[tuple[int, float, str, str]] = []
            for pid_k, until_v in list(cd_map.items()):
                if pid_k in pending or pid_k in manual_stopped or pid_k in err_blocked:
                    continue
                if not ignore_excl and pid_k in excl_input:
                    continue
                rem_s = float(until_v or 0.0) - now_ts
                if rem_s <= 0:
                    continue
                reason = str(reasons.get(pid_k) or "rotated")
                if reason == "error":
                    orig_dur = float(durations.get(pid_k) or 180.0)
                    if (orig_dur - rem_s) < 20.0:
                        continue
                p_entry = prof_by_id.get(pid_k)
                if not p_entry:
                    continue
                ok, _why = ChessAssistantWindow._is_profile_eligible_for_pool(
                    self, p_entry, sale_map, vault_accounts, badges, tc_cat, target_elo,
                    smart_quotas=use_smart, quotas_snap=quotas_snap, ignore_cooldown=True,
                )
                if ok:
                    prio = 1 if reason == "error" else 0
                    items.append((prio, float(until_v or 0.0), pid_k, reason))
            items.sort(key=lambda t: (t[0], t[1], t[2]))
            return items

        candidates = _collect_candidates(ignore_excl=False)
        immediate_need = len(candidates) if max_conc <= 0 else max(0, eff_open - ready_cnt)
        if immediate_need > 0 and len(candidates) < immediate_need and allow_fallback_self and excl_input:
            seen_pids = {t[2] for t in candidates}
            for item in _collect_candidates(ignore_excl=True):
                if item[2] not in seen_pids:
                    candidates.append(item)

        released: list[str] = []
        accelerated: list[str] = []

        while immediate_need > 0 and candidates:
            _prio, until_v, pid_k, reason = candidates.pop(0)
            old_rem = max(0, int(round(until_v - now_ts)))
            ChessAssistantWindow._clear_pool_cooldown(self, pid_k)
            rel_map[pid_k] = now_ts
            if isinstance(adv, set):
                adv.discard(pid_k)
            released.append(pid_k)
            immediate_need -= 1
            if hasattr(self, "_on_autopilot_log"):
                kind_lbl = "erreur" if reason == "error" else "espacée"
                self._on_autopilot_log(
                    pid_k,
                    f"Pause {kind_lbl} terminée en avance ({old_rem}s restantes) : slot libre disponible (zéro ralentissement).",
                    "info",
                )

        new_ready = ready_cnt + len(released)
        if max_conc > 0 and new_ready < buffer_target and candidates:
            accel_need = buffer_target - new_ready
            for idx, (_prio, until_v, pid_k, reason) in enumerate(candidates[:accel_need]):
                base_cap = 35.0 if reason == "error" else 25.0
                cap_rem = base_cap + 35.0 * idx
                old_rem = float(until_v or 0.0) - now_ts
                if old_rem > cap_rem + 2.0:
                    cd_map[pid_k] = now_ts + cap_rem
                    accelerated.append(pid_k)
                    if (old_rem - cap_rem) >= 45.0 and hasattr(self, "_on_autopilot_log"):
                        self._on_autopilot_log(
                            pid_k,
                            f"Pause accélérée (~{max(1, int(round(old_rem / 60.0)))}m -> {int(round(cap_rem))}s) : réserve de comptes basse ({new_ready}/{buffer_target}).",
                            "info",
                        )

        return {"released": released, "accelerated": accelerated}

    def _check_pool_cooldowns(self) -> None:
        """Release expired pauses, accelerate/end blocking pauses if slots need backups, and top up open Pool slots."""
        lock = getattr(self, "_pool_lock", None)

        def _tick() -> tuple[list[str], dict[str, list[str]], bool]:
            cd_map = getattr(self, "_pool_cooldown_until", None)
            expired: list[str] = []
            now_m = time.monotonic()
            if isinstance(cd_map, dict) and cd_map:
                expired = [pid for pid, until_ts in list(cd_map.items()) if float(until_ts or 0.0) <= now_m]
                rel_map = getattr(self, "_pool_cooldown_released_at", None)
                if not isinstance(rel_map, dict):
                    rel_map = {}
                    self._pool_cooldown_released_at = rel_map
                adv = getattr(self, "_queue_advanced_for", None)
                for pid in expired:
                    ChessAssistantWindow._clear_pool_cooldown(self, pid)
                    rel_map[pid] = now_m
                    if isinstance(adv, set):
                        adv.discard(pid)
            pool_live = bool(getattr(self, "_pool_active", False)) and bool(getattr(self.cfg, "autopilot_queue_enabled", False))
            reb = {"released": [], "accelerated": []}
            should_fill = False
            if not getattr(self, "_pool_stopping", False) and pool_live:
                reb = ChessAssistantWindow._rebalance_pool_pauses_locked(self, now_m=now_m)
                max_conc = ChessAssistantWindow._effective_max_concurrent(self)
                workers = getattr(self, "_autopilot_workers", None) or {}
                pending = getattr(self, "_pending_queue_launches", None) or set()
                running_cnt = sum(1 for w in workers.values() if getattr(getattr(w, "state", None), "running", False)) + len(pending)
                if expired or reb["released"] or max_conc <= 0 or running_cnt < max_conc:
                    should_fill = True
            return expired, reb, should_fill

        if lock is not None:
            with lock:
                expired, reb, should_fill = _tick()
        else:
            expired, reb, should_fill = _tick()

        if should_fill:
            filled = (
                int(self._fill_pool_slots_if_active() or 0)
                if hasattr(self, "_fill_pool_slots_if_active")
                else ChessAssistantWindow._fill_pool_slots_if_active(self)
            )
            if filled > 0:
                return
        cd_map = getattr(self, "_pool_cooldown_until", None)
        if expired or reb["released"] or reb["accelerated"] or cd_map:
            if hasattr(self, "_emit_pool_state"):
                self._emit_pool_state()

    def launch_autopilot_pool(self) -> int:
        """Fill all available worker slots (or launch all eligible accounts when max_concurrent==0)."""
        with self._pool_lock:
            self._pool_stopping = False
            self._pool_active = True
            ChessAssistantWindow._clear_pool_cooldown(self)
            if isinstance(getattr(self, "_pool_error_blocked", None), set):
                self._pool_error_blocked.clear()
            else:
                self._pool_error_blocked = set()
            if hasattr(self, "_pool_manual_stopped"):
                self._pool_manual_stopped.clear()
            else:
                self._pool_manual_stopped = set()
            self.cfg.autopilot_queue_enabled = True
            _persist_win_config(self)
            pending = getattr(self, "_pending_queue_launches", set())
            running_cnt = sum(1 for w in self._autopilot_workers.values() if w.state.running) + len(pending)
            max_conc = ChessAssistantWindow._effective_max_concurrent(self)
            candidates = self._get_eligible_queue_pids()
            slots = len(candidates) if max_conc <= 0 else max(0, max_conc - running_cnt)
            launched = 0
            for pid in candidates:
                if max_conc > 0 and launched >= slots:
                    break
                if self._start_autopilot_worker_locked(pid):
                    launched += 1
            if launched == 0:
                if running_cnt > 0:
                    self._emit_js({"type": "toast", "text": "Tous les slots actifs du pool sont déjà occupés.", "kind": "info"})
                else:
                    self._emit_js({"type": "toast", "text": "Aucun compte éligible (sous l'objectif, non vendu, non banni) à lancer.", "kind": "warn"})
            else:
                self._emit_js({"type": "toast", "text": f"Pool Autopilot lancé : {launched} compte(s) démarré(s).", "kind": "ok"})
            self._emit_pool_state()
            return launched

    def stop_autopilot_pool(self) -> None:
        """Stop all running Autopilot workers gracefully after their current game (2nd click forces immediate stop)."""
        with self._pool_lock:
            self._pool_stopping = True
            self._pool_active = False
            self._pending_queue_launches.clear()
            ChessAssistantWindow._clear_pool_cooldown(self)
            running = [w for w in list(self._autopilot_workers.values()) if w.state.running]
            if not running:
                self._emit_pool_state()
                self._emit_js({"type": "toast", "text": "Aucun bot Autopilot actif.", "kind": "info"})
                return
            live_workers = [w for w in running if w.state.phase in ("playing", "recovering")]
            all_already_pending = bool(live_workers) and all(
                bool(getattr(w, "stop_after_game_event", None) and w.stop_after_game_event.is_set())
                for w in live_workers
            )
            graceful = 0
            immediate = 0
            for w in running:
                in_live = w.state.phase in ("playing", "recovering")
                already_pending = bool(getattr(w, "stop_after_game_event", None) and w.stop_after_game_event.is_set())
                if in_live and not already_pending and not all_already_pending and hasattr(w, "request_stop_after_game"):
                    w.request_stop_after_game()
                    graceful += 1
                else:
                    w.stop()
                    immediate += 1
            self._emit_pool_state()
            if graceful and immediate:
                msg = f"Arrêt pool : {graceful} compte(s) finissent leur partie · {immediate} arrêté(s) immédiatement. Reclique pour forcer."
                kind = "warn"
            elif graceful:
                msg = f"Arrêt pool programmé : {graceful} compte(s) vont finir leur partie puis s'arrêter. Reclique pour forcer."
                kind = "warn"
            else:
                msg = f"Arrêt immédiat de {immediate} bot(s) Autopilot."
                kind = "info"
            self._emit_js({"type": "toast", "text": msg, "kind": kind})

    def _sync_reserve_progress_from_state(self, profile_id: str, st_copy: dict) -> None:
        try:
            phase = str(st_copy.get("phase") or "")
            uname = str(st_copy.get("username") or "").strip()
            if phase == "done":
                qstate = QUEUE_GOAL_REACHED
            elif phase == "relogin":
                qstate = QUEUE_RELOGIN
            elif st_copy.get("running"):
                qstate = QUEUE_RUNNING
            elif phase == "error":
                qstate = QUEUE_FAILED
            else:
                qstate = QUEUE_IDLE
            cur_elo = st_copy.get("current_rating") if isinstance(st_copy.get("current_rating"), int) else None
            tgt_elo = st_copy.get("target_elo") if isinstance(st_copy.get("target_elo"), int) else None
            gp = st_copy.get("games_played") if isinstance(st_copy.get("games_played"), int) else None
            tg = st_copy.get("max_games") if isinstance(st_copy.get("max_games"), int) else None
            sig = (uname, qstate, cur_elo, tgt_elo, gp, tg)
            cache = getattr(self, "_last_reserve_sync_sig", None)
            if cache is None:
                cache = {}
                self._last_reserve_sync_sig = cache
            if cache.get(profile_id) == sig:
                return
            cache[profile_id] = sig
            self._sale_server.reserve.update_queue_progress(
                profile_id=profile_id,
                chess_username=uname,
                queue_state=qstate,
                current_elo=cur_elo,
                target_elo=tgt_elo,
                games_played=gp,
                target_games=tg,
            )
        except Exception:
            pass

    def _on_autopilot_state(self, profile_id: str, state_dict: dict) -> None:
        st_copy = dict(state_dict)
        prev_running = bool(((getattr(self, "_ap_states", None) or {}).get(profile_id) or {}).get("running"))
        self._ap_states[profile_id] = st_copy
        if st_copy.get("running"):
            err_blk = getattr(self, "_pool_error_blocked", None)
            if isinstance(err_blk, set):
                err_blk.discard(profile_id)
        if profile_id == self.cfg.autopilot_profile_id:
            self._last_ap_state = st_copy
        uname = str(st_copy.get("username") or "").strip()
        if uname and profile_id:
            entry = next((p for p in self.cfg.browser_profiles if p.get("id") == profile_id), None)
            if entry is not None and (entry.get("username") or "").lower() != uname.lower():
                entry["username"] = uname
                _persist_win_config(self)
                self._emit_browser_profiles()
                self.refresh_account_badges_async(force=True, target_username=uname)
        cur_rating = st_copy.get("current_rating")
        if uname and isinstance(cur_rating, int) and cur_rating > 0:
            self._update_live_account_badge(uname, str(st_copy.get("time_control") or ""), cur_rating)

        self._sync_reserve_progress_from_state(profile_id, st_copy)

        live_tgt = st_copy.get("target_elo")
        assigned_map = getattr(self, "_pool_assigned_targets", None)
        if st_copy.get("running") and isinstance(live_tgt, int) and live_tgt > 0 and isinstance(assigned_map, dict):
            if profile_id in assigned_map and int(assigned_map.get(profile_id) or 0) != int(live_tgt):
                assigned_map[profile_id] = int(live_tgt)

        now_m = time.monotonic()
        pool_sig = (
            bool(st_copy.get("running")),
            str(st_copy.get("phase") or ""),
            uname,
            cur_rating if isinstance(cur_rating, int) else None,
            int(live_tgt) if isinstance(live_tgt, int) else 0,
            bool(st_copy.get("stop_after_game")),
        )
        sig_cache = getattr(self, "_last_pool_sig_by_pid", None)
        if sig_cache is None:
            sig_cache = {}
            self._last_pool_sig_by_pid = sig_cache
        pool_changed = sig_cache.get(profile_id) != pool_sig
        if pool_changed:
            sig_cache[profile_id] = pool_sig

        emit_ts_cache = getattr(self, "_last_ap_emit_ts", None)
        if emit_ts_cache is None:
            emit_ts_cache = {}
            self._last_ap_emit_ts = emit_ts_cache
        min_gap = 0.18 if profile_id == self.cfg.autopilot_profile_id else 1.25
        last_ts = emit_ts_cache.get(profile_id, 0.0)
        if pool_changed or (now_m - last_ts) >= min_gap:
            emit_ts_cache[profile_id] = now_m
            self._emit_js({"type": "autopilot_state", "profile_id": profile_id, "state": st_copy, "states": {profile_id: st_copy}})
        if pool_changed:
            self._emit_pool_state()
            st_low = str(st_copy.get("status") or "").lower()
            if not st_copy.get("running") and str(st_copy.get("phase") or "") == "error" and any(k in st_low for k in ("captcha", "login_check", "vérification")):
                entry_lbl = self._get_profile_entry(profile_id)
                disp_lbl = str(entry_lbl.get("username") or entry_lbl.get("label") or profile_id)
                self._last_captcha_pid = profile_id
                try:
                    import winsound
                    winsound.MessageBeep(winsound.MB_ICONEXCLAMATION)
                except Exception:
                    pass
                try:
                    if hasattr(self, "tray") and not self.isVisible():
                        self.tray.showMessage(
                            "Vérification manuelle requise",
                            f"{disp_lbl} : clique sur ↗ pour ouvrir et valider manuellement.",
                            QSystemTrayIcon.MessageIcon.Warning,
                            4500,
                        )
                except Exception:
                    pass
                self._emit_js({
                    "type": "captcha_alert",
                    "profile_id": profile_id,
                    "label": disp_lbl,
                    "status": st_copy.get("status") or "",
                })

        phase = st_copy.get("phase")
        if not st_copy.get("running"):
            assigned_map = getattr(self, "_pool_assigned_targets", None)
            if isinstance(assigned_map, dict):
                assigned_map.pop(profile_id, None)
            rr_map = getattr(self, "_pool_refund_targets", None)
            if isinstance(rr_map, dict) and phase != "done":
                rr_map.pop(profile_id, None)
        if (
            phase == "done"
            and not st_copy.get("running")
        ):
            verified_r = st_copy.get("verified_ratings") if isinstance(st_copy.get("verified_ratings"), dict) else {}
            if uname:
                tc_map = {"blitz": "3", "bullet": "2|1", "rapid": "10"}
                for v_cat, v_tc in tc_map.items():
                    vr = verified_r.get(v_cat)
                    if isinstance(vr, int) and vr > 0:
                        self._update_live_account_badge(uname, v_tc, vr)
                if isinstance(cur_rating, int) and cur_rating > 0:
                    self._update_live_account_badge(uname, str(st_copy.get("time_control") or ""), cur_rating)
            try:
                if getattr(self, "_sale_server", None) is not None and profile_id and profile_id != "default":
                    v_patch: dict = {}
                    b_r = verified_r.get("blitz") or (int(cur_rating) if isinstance(cur_rating, int) and cur_rating > 0 else 0)
                    if isinstance(b_r, int) and b_r > 0:
                        v_patch["blitz_elo"] = b_r
                        v_patch["best_elo"] = b_r
                    if isinstance(verified_r.get("bullet"), int) and verified_r["bullet"] > 0:
                        v_patch["bullet_elo"] = int(verified_r["bullet"])
                    if isinstance(verified_r.get("rapid"), int) and verified_r["rapid"] > 0:
                        v_patch["rapid_elo"] = int(verified_r["rapid"])
                    if bool(st_copy.get("opening_loss_immediate_sell")):
                        v_patch["allow_sub_2000_sell"] = True
                        v_patch["opening_loss_bundle"] = True
                        v_patch["price"] = 0.08
                    if v_patch:
                        self._sale_server.vault.save_account(profile_id, v_patch)
                        self._emit_pool_state()
            except Exception:
                pass
            if uname:
                try:
                    QTimer.singleShot(95000, lambda u=uname: self.refresh_account_badges_async(force=True, target_username=u))
                except Exception:
                    pass
            if bool(getattr(self.cfg, "autopilot_auto_publish_on_goal", True)) and not bool(st_copy.get("calibration_band_mode")):
                tgt_goal = int(st_copy.get("target_elo") or getattr(self.cfg, "autopilot_target_elo", 2000) or 2000)
                cur_r_val = st_copy.get("current_rating")
                cal_stage = str(st_copy.get("calibration_stage") or "").strip()
                reached_goal = (
                    bool(st_copy.get("opening_loss_immediate_sell"))
                    or (not isinstance(cur_r_val, int))
                    or cur_r_val <= 0
                    or cur_r_val >= tgt_goal
                    or bool(cal_stage)
                )
                if reached_goal:
                    self._schedule_auto_publish_after_goal(
                        profile_id,
                        target_elo=tgt_goal,
                    )
        manual_stopped = profile_id in getattr(self, "_pool_manual_stopped", set())
        if phase in ("playing", "done"):
            lf_map = getattr(self, "_pool_lobby_fail_counts", None)
            if isinstance(lf_map, dict):
                lf_map.pop(profile_id, None)
        if phase == "error" and not st_copy.get("running") and not getattr(self, "_pool_stopping", False):
            st_low = str(st_copy.get("status") or "").lower()
            is_manual_verif = any(k in st_low for k in ("captcha", "login_check", "vérification", "verification"))
            is_lobby_blocked = any(k in st_low for k in ("lobby bloqué", "matchmaking impossible"))
            lobby_quarantine = False
            if is_lobby_blocked:
                lf_map = getattr(self, "_pool_lobby_fail_counts", None)
                if not isinstance(lf_map, dict):
                    lf_map = {}
                    self._pool_lobby_fail_counts = lf_map
                cnt_lf = int(lf_map.get(profile_id) or 0) + 1
                lf_map[profile_id] = cnt_lf
                if cnt_lf >= 2:
                    lobby_quarantine = True
            if is_manual_verif or lobby_quarantine:
                err_blk = getattr(self, "_pool_error_blocked", None)
                if not isinstance(err_blk, set):
                    err_blk = set()
                    self._pool_error_blocked = err_blk
                if profile_id not in err_blk:
                    err_blk.add(profile_id)
                    if lobby_quarantine:
                        self._emit_js({
                            "type": "toast",
                            "text": f"{uname or profile_id} mis en pause auto (2× matchmaking impossible) — vérifie sur Chess.com.",
                            "kind": "warn",
                        })
                    if hasattr(self, "_emit_pool_state"):
                        self._emit_pool_state()
            elif bool(getattr(self.cfg, "autopilot_queue_enabled", False)):
                cd_map = getattr(self, "_pool_cooldown_until", None) or {}
                if profile_id not in cd_map:
                    ChessAssistantWindow._set_pool_cooldown(self, profile_id, 180.0, reason="error")
                    if hasattr(self, "_emit_pool_state"):
                        self._emit_pool_state()
        if phase in ("rotated", "max_games") and not st_copy.get("running") and not getattr(self, "_pool_stopping", False):
            cd_map = getattr(self, "_pool_cooldown_until", None) or {}
            if profile_id not in cd_map:
                cycles = getattr(self, "_pool_rotation_cycles", None)
                if isinstance(cycles, dict):
                    cycles[profile_id] = int(cycles.get(profile_id) or 0) + 1
                default_cd = 900 if phase == "max_games" else 600
                cd_sec = max(60, int(st_copy.get("rotation_cooldown_sec") or default_cd))
                ChessAssistantWindow._set_pool_cooldown(self, profile_id, cd_sec, reason="rotated")
                if hasattr(self, "_emit_pool_state"):
                    self._emit_pool_state()
        elif (
            phase == "idle"
            and prev_running
            and not st_copy.get("running")
            and not manual_stopped
            and profile_id not in (getattr(self, "_gaming_yielded_pids", None) or set())
            and not getattr(self, "_pool_stopping", False)
            and bool(getattr(self.cfg, "autopilot_queue_enabled", False))
        ):
            cd_map = getattr(self, "_pool_cooldown_until", None) or {}
            if profile_id not in cd_map:
                ChessAssistantWindow._set_pool_cooldown(self, profile_id, 60.0, reason="idle")
                if hasattr(self, "_emit_pool_state"):
                    self._emit_pool_state()
        just_stopped = (
            phase in ("done", "error", "rotated", "max_games")
            or prev_running
            or (phase == "idle" and manual_stopped)
        )
        if (
            self.cfg.autopilot_queue_enabled
            and not getattr(self, "_pool_stopping", False)
            and not st_copy.get("running")
            and just_stopped
            and profile_id not in self._queue_advanced_for
        ):
            self._queue_advanced_for.add(profile_id)
            next_pids: list[str] = []
            rebal = {"released": [], "accelerated": []}
            with self._pool_lock:
                running_cnt = sum(
                    1
                    for pid_k, w in self._autopilot_workers.items()
                    if pid_k != profile_id and getattr(getattr(w, "state", None), "running", False)
                ) + len(self._pending_queue_launches)
                max_conc = ChessAssistantWindow._effective_max_concurrent(self)
                slots_to_fill = 1 if max_conc <= 0 else max(0, max_conc - running_cnt)
                rebal = ChessAssistantWindow._rebalance_pool_pauses_locked(
                    self,
                    open_slots=(None if max_conc <= 0 else slots_to_fill),
                    exclude_pids={profile_id},
                    allow_fallback_self=(phase == "rotated" and not manual_stopped),
                )
                for _ in range(slots_to_fill):
                    cand = self._pick_next_autopilot_profile(exclude_pid=profile_id)
                    if (not cand) and (profile_id in rebal.get("released", [])):
                        cand = self._pick_next_autopilot_profile(exclude_pid="")
                    if not cand or cand in self._pending_queue_launches or cand in next_pids:
                        break
                    self._pending_queue_launches.add(cand)
                    next_pids.append(cand)
            if (rebal.get("released") or rebal.get("accelerated")) and hasattr(self, "_emit_pool_state"):
                self._emit_pool_state()
            if next_pids:
                next_pid = next_pids[0]
                next_entry = self._get_profile_entry(next_pid)
                self.cfg.autopilot_profile_id = next_pid
                self.cfg.active_browser_profile = next_pid
                _persist_win_config(self)
                self._emit_browser_profiles()
                if len(next_pids) > 1:
                    toast_msg = f"Rotation file d'attente : démarrage sur +{len(next_pids)} comptes (dont {next_entry.get('username') or next_entry.get('label')})"
                else:
                    toast_msg = f"Rotation file d'attente : démarrage sur {next_entry.get('username') or next_entry.get('label')}"
                self._emit_js({
                    "type": "toast",
                    "text": toast_msg,
                    "kind": "ok",
                })
                for cand_pid in next_pids:
                    QTimer.singleShot(2000, lambda p=cand_pid: self._launch_queued_profile_slot(p))
            elif st_copy.get("phase") == "done" and not self._any_autopilot_running():
                has_cooling = any(
                    float(ts or 0.0) > time.monotonic()
                    for ts in (getattr(self, "_pool_cooldown_until", None) or {}).values()
                )
                if not self._pending_queue_launches and not has_cooling:
                    self._pool_active = False
                    self._emit_js({"type": "toast", "text": "File d'attente terminée : tous les comptes éligibles ont atteint l'objectif.", "kind": "ok"})
        elif not st_copy.get("running") and not self._any_autopilot_running() and not self._pending_queue_launches:
            has_cooling = any(
                float(ts or 0.0) > time.monotonic()
                for ts in (getattr(self, "_pool_cooldown_until", None) or {}).values()
            )
            if not has_cooling:
                self._pool_active = False

    def _launch_queued_profile_slot(self, profile_id: str) -> None:
        refill_needed = False
        with self._pool_lock:
            self._pending_queue_launches.discard(profile_id)
            if getattr(self, "_pool_stopping", False):
                self._emit_pool_state()
                return
            excluded = {str(x).strip() for x in (getattr(self.cfg, "autopilot_pool_excluded", []) or []) if str(x).strip()}
            manual_stopped = set(getattr(self, "_pool_manual_stopped", set()) or set())
            err_blocked = set(getattr(self, "_pool_error_blocked", set()) or set())
            cd_map = getattr(self, "_pool_cooldown_until", None) or {}
            cooling = float(cd_map.get(profile_id) or 0.0) > time.monotonic()
            max_conc = ChessAssistantWindow._effective_max_concurrent(self)
            running_cnt = sum(1 for w in self._autopilot_workers.values() if w.state.running)
            if max_conc > 0 and running_cnt >= max_conc:
                self._emit_pool_state()
                return
            existing = self._autopilot_workers.get(profile_id)
            already_running = bool(existing is not None and existing.state.running)
            is_banned_or_sold = False
            sale_server = getattr(self, "_sale_server", None)
            if sale_server is not None and hasattr(sale_server, "vault"):
                try:
                    v_acc = ((sale_server.vault.snapshot() or {}).get("accounts") or {}).get(profile_id) or {}
                    if (
                        v_acc.get("banned")
                        or str(v_acc.get("status") or "").lower() in ("listed", "sold", "refund_reserve", "refund_delivered")
                        or str(v_acc.get("g2g_status") or "").lower() in ("listed", "sold")
                        or bool(v_acc.get("g2g_reserved"))
                    ):
                        is_banned_or_sold = True
                except Exception:
                    pass
            ineligible = (
                profile_id in excluded
                or profile_id in manual_stopped
                or profile_id in err_blocked
                or cooling
                or is_banned_or_sold
            )
            started = False
            if not ineligible and not already_running:
                started = bool(self._start_autopilot_worker_locked(profile_id))
            if not started and not already_running:
                refill_needed = bool(getattr(self.cfg, "autopilot_queue_enabled", False))
            self._emit_pool_state()
        if refill_needed:
            if hasattr(self, "_fill_pool_slots_if_active"):
                self._fill_pool_slots_if_active()
            else:
                ChessAssistantWindow._fill_pool_slots_if_active(self)

    def _schedule_auto_publish_after_goal(self, profile_id: str, target_elo: int = 0) -> None:
        pid = str(profile_id or "").strip()
        if not pid or pid == "default" or getattr(self, "_shutting_down", False):
            return
        inflight = getattr(self, "_auto_publish_inflight", None)
        if inflight is None:
            inflight = set()
            self._auto_publish_inflight = inflight
        if pid in inflight:
            return
        sale_server = getattr(self, "_sale_server", None)
        if sale_server is None:
            return
        vault_snap = sale_server.vault.snapshot() or {}
        v_acc = (vault_snap.get("accounts") or {}).get(pid) or {}
        st_sale = str(v_acc.get("status") or "").lower()
        gst_sale = str(v_acc.get("g2g_status") or "").lower()
        if v_acc.get("banned") or st_sale in ("listed", "sold", STATUS_REFUND_RESERVE, STATUS_REFUND_DELIVERED) or gst_sale in ("listed", "sold") or bool(v_acc.get("g2g_reserved")):
            return
        timers = getattr(self, "_auto_publish_timers", None)
        if timers is None:
            timers = {}
            self._auto_publish_timers = timers
        old_tmr = timers.pop(pid, None)
        if old_tmr is not None:
            try:
                old_tmr.cancel()
            except Exception:
                pass
        delay_sec = max(0, min(600, int(getattr(self.cfg, "autopilot_auto_publish_delay_sec", 60) or 0)))
        entry = self._get_profile_entry(pid) if hasattr(self, "_get_profile_entry") else {}
        disp = str(entry.get("username") or entry.get("label") or pid)
        self._on_autopilot_log(pid, f"Objectif atteint — vérif mail & mise en vente auto dans {delay_sec}s...", "info")
        self._emit_js({
            "type": "toast",
            "text": f"{disp} : objectif atteint — vérif mail & publication auto dans {delay_sec}s.",
            "kind": "info",
        })
        tmr = threading.Timer(delay_sec, lambda p=pid, t=int(target_elo or 0): self._run_auto_publish_after_goal(p, target_elo=t))
        tmr.daemon = True
        timers[pid] = tmr
        tmr.start()

    def _publish_profile_to_eldorado(
        self,
        profile_id: str,
        *,
        target_elo: int = 0,
        require_goal_elo: bool = False,
        fresh_bundle: Optional[bool] = None,
        log_fn=None,
    ) -> dict:
        """Concurrency-safe guard around `_publish_profile_to_eldorado_impl` to prevent duplicate listings."""
        pid = str(profile_id or "").strip()
        if not pid or pid == "default":
            return {"ok": False, "error": "Profil invalide"}
        pub_lock = getattr(self, "_publish_lock", None)
        if pub_lock is None:
            pub_lock = threading.RLock()
            try:
                self._publish_lock = pub_lock
            except Exception:
                pass
        pub_inflight = getattr(self, "_publish_exec_inflight", None)
        if not isinstance(pub_inflight, set):
            pub_inflight = set()
            try:
                self._publish_exec_inflight = pub_inflight
            except Exception:
                pass
        with pub_lock:
            if pid in pub_inflight:
                return {"ok": False, "duplicate": True, "skipped": True, "reason": "inflight", "error": "Publication déjà en cours"}
            pub_inflight.add(pid)
        try:
            return ChessAssistantWindow._publish_profile_to_eldorado_impl(
                self,
                pid,
                target_elo=target_elo,
                require_goal_elo=require_goal_elo,
                fresh_bundle=fresh_bundle,
                log_fn=log_fn,
            )
        finally:
            with pub_lock:
                pub_inflight.discard(pid)

    def _publish_profile_to_eldorado_impl(
        self,
        profile_id: str,
        *,
        target_elo: int = 0,
        require_goal_elo: bool = False,
        fresh_bundle: Optional[bool] = None,
        log_fn=None,
    ) -> dict:
        """Validate Chess.com status, mail readiness & verification, then publish offer via Eldorado API."""
        pid = str(profile_id or "").strip()
        if not pid or pid == "default":
            return {"ok": False, "error": "Profil invalide"}
        sale_server = getattr(self, "_sale_server", None)
        if sale_server is None:
            return {"ok": False, "error": "no_sale_server"}
        prof = self._get_profile_entry(pid) if hasattr(self, "_get_profile_entry") else {"id": pid}
        uname = str(prof.get("username") or "").strip()
        vault_snap = sale_server.vault.snapshot() or {}
        el_cfg = vault_snap.get("eldorado") or {}
        v_acc = dict((vault_snap.get("accounts") or {}).get(pid) or {})
        if not uname:
            uname = str(v_acc.get("username") or "").strip()
        st_sale = str(v_acc.get("status") or "").lower()
        gst_sale = str(v_acc.get("g2g_status") or "").lower()
        if v_acc.get("banned") or st_sale in ("listed", "sold", STATUS_REFUND_RESERVE, STATUS_REFUND_DELIVERED) or gst_sale in ("listed", "sold") or (require_goal_elo and bool(v_acc.get("g2g_reserved"))):
            return {"ok": False, "skipped": True, "reason": st_sale or gst_sale or ("g2g_reserved" if v_acc.get("g2g_reserved") else "banned")}

        def _log(msg: str, kind: str = "info") -> None:
            if callable(log_fn):
                log_fn(msg, kind)
            elif hasattr(self, "_on_autopilot_log"):
                self._on_autopilot_log(pid, msg, kind)

        badge: dict = {}
        if uname:
            try:
                try:
                    badge = fetch_chesscom_account_badge(uname, include_web_stats=True) or {}
                except TypeError:
                    badge = fetch_chesscom_account_badge(uname) or {}
                if badge and not badge.get("banned") and badge.get("stats_dates"):
                    badge = enrich_badge_with_latest_game(uname, badge, timeout=2.0) or badge
            except Exception:
                badge = {}
        if not badge:
            badges_snap = self._get_badges_snapshot() if hasattr(self, "_get_badges_snapshot") else {}
            badge = (badges_snap.get(uname.lower()) if uname else None) or badges_snap.get(pid.lower()) or {}

        if badge.get("banned"):
            if hasattr(self, "set_profile_banned"):
                self.set_profile_banned(pid, True, "chesscom_closed")
            _log("Compte détecté banni avant mise en vente — publication annulée.", "warn")
            return {"ok": False, "banned": True}

        tc_key = str(getattr(self.cfg, "autopilot_time_control", "10") or "10")
        tc_cat = TIME_CONTROL_META.get(tc_key, {}).get("category", "blitz")
        cur_elo = (badge.get("ratings") or {}).get(tc_cat)
        if not isinstance(cur_elo, int) or cur_elo <= 0:
            ratings_dict = badge.get("ratings") if isinstance(badge.get("ratings"), dict) else {}
            for rk in ("blitz", "bullet", "rapid"):
                rv = ratings_dict.get(rk)
                if isinstance(rv, int) and rv > 0:
                    cur_elo = rv
                    break
        ap_st = getattr(self, "_ap_states", {}).get(pid) or {}
        ap_verified = ap_st.get("verified_ratings") if isinstance(ap_st.get("verified_ratings"), dict) else {}
        if ap_verified:
            b_ratings = dict(badge.get("ratings") or {}) if isinstance(badge, dict) else {}
            b_counts = dict(badge.get("game_counts") or {}) if isinstance(badge, dict) else {}
            b_modes = [dict(m) for m in (badge.get("modes") or []) if isinstance(m, dict)] if isinstance(badge, dict) else []
            cat_meta = {"blitz": ("B", "Blitz"), "bullet": ("Bu", "Bullet"), "rapid": ("R", "Rapide")}
            merged_v = False
            for m_cat, (m_code, m_lbl) in cat_meta.items():
                vr = ap_verified.get(m_cat)
                if isinstance(vr, int) and vr > 0 and not b_ratings.get(m_cat):
                    b_ratings[m_cat] = vr
                    b_counts[m_cat] = max(1, int(b_counts.get(m_cat) or 0))
                    if not any(str(m.get("code") or "").lower() == m_code.lower() or str(m.get("label") or "").lower() == m_lbl.lower() for m in b_modes):
                        b_modes.append({"code": m_code, "label": m_lbl, "rating": vr})
                    merged_v = True
            if merged_v:
                badge = dict(badge or {})
                badge["ratings"] = b_ratings
                badge["game_counts"] = b_counts
                badge["modes"] = b_modes
        ap_rating = int(ap_st.get("current_rating") or 0)
        cached_snap = self._get_badges_snapshot() if hasattr(self, "_get_badges_snapshot") else {}
        cached_b = (cached_snap.get(uname.lower()) if uname else None) or cached_snap.get(pid.lower()) or {}
        cached_elo = int((cached_b.get("ratings") or {}).get(tc_cat) or 0)
        live_hint_elo = (
            ChessAssistantWindow._extract_live_rating_hint(getattr(self, "_live_rating_hints", None), uname.lower(), tc_cat, max_age_s=300.0)
            if uname
            else 0
        )
        goal_elo = int(target_elo or getattr(self.cfg, "autopilot_target_elo", 2000) or 2000)

        # Chess.com public /stats API often lags 1-3 min behind live game-over DOM ratings.
        # When Autopilot reached goal or a fresh live rating hint exists, trust the fresher rating
        # and synchronize badge, title, and price immediately.
        if ap_st.get("phase") == "done" and ap_rating >= goal_elo and ap_rating > int(cur_elo or 0):
            cur_elo = ap_rating
        elif live_hint_elo > int(cur_elo or 0):
            cur_elo = live_hint_elo
        elif not isinstance(cur_elo, int) or cur_elo <= 0:
            cur_elo = max(ap_rating, cached_elo, int(v_acc.get("blitz_elo") or 0))
        elif require_goal_elo and cached_elo >= goal_elo and cached_elo > int(cur_elo or 0) and ap_st.get("phase") == "done":
            cur_elo = cached_elo

        if isinstance(cur_elo, int) and cur_elo > 0 and uname and hasattr(self, "_update_live_account_badge"):
            try:
                self._update_live_account_badge(uname, tc_key, cur_elo)
            except Exception:
                pass

        is_sub_2000_allowed = bool(v_acc.get("allow_sub_2000_sell") or v_acc.get("fresh_account"))
        if is_sub_2000_allowed:
            init_fresh = int(v_acc.get("initial_elo") or 0)
            if bool(v_acc.get("fresh_account")) and init_fresh in (800, 1500) and (not isinstance(cur_elo, int) or cur_elo <= 0):
                cur_elo = init_fresh
        if require_goal_elo and (not is_sub_2000_allowed) and cur_elo > 0 and cur_elo < goal_elo:
            _log(f"ELO actuel ({cur_elo}) sous l'objectif ({goal_elo}) — mise en vente différée.", "warn")
            return {"ok": False, "error": "below_target_elo"}

        reserve = getattr(sale_server, "reserve", None)
        mail_res = verify_account_mail_ready(v_acc, reserve=reserve, eldorado_cfg=el_cfg)
        if not mail_res.get("ok"):
            err_msg = str(mail_res.get("message") or "Vérification mail échouée")
            _log(f"Vérif mail échouée — publication annulée : {err_msg}", "warn")
            self._emit_js({
                "type": "toast",
                "text": f"{uname or pid} : mail non vérifié ({err_msg})",
                "kind": "warn",
            })
            return {"ok": False, "mail_error": err_msg, "error": err_msg}

        _log(f"Mail OK ({mail_res.get('method') or 'vérifié'}) — vérification e-mail Chess.com...", "ok")

        if not v_acc.get("chess_email_verified") or not v_acc.get("chess_email_verify_proof"):
            rel_dir = str(prof.get("dir") or ("browser_profile" if pid == "default" else f"browser_profiles/{pid}"))
            prof_dir = (BASE_DIR / rel_dir).resolve()
            has_browser = bool(_find_cdp_port_owning_dir(prof_dir) or (prof_dir / "Default").is_dir())
            if has_browser:
                try:
                    chess_ver = ensure_chesscom_email_verified(
                        profile_id=pid,
                        vault=sale_server.vault,
                        reserve=reserve,
                        base_dir=BASE_DIR,
                        profile_rel_dir=rel_dir,
                        profile_dir=prof_dir,
                        browser_automator=getattr(sale_server, "browser", None),
                        eldorado_cfg=el_cfg,
                        timeout_sec=25.0,
                        launch_if_needed=True,
                        headless=True,
                        verify_mail_api=False,
                        force_browser_check=True,
                        log_fn=_log,
                    )
                except Exception as exc:
                    chess_ver = {"ok": False, "verified": False, "error": str(exc)}
                if chess_ver.get("ok"):
                    _log("E-mail vérifié sur Chess.com — publication API Eldorado...", "ok")
                else:
                    err_c = str(chess_ver.get("error") or "E-mail Chess.com non vérifié")
                    _log(f"Vérif e-mail Chess.com non aboutie ({err_c}) — mise en vente maintenue (accès mail OK).", "warn")

        tok_st = sale_server.api.token_status() if hasattr(sale_server, "api") else {}
        if require_goal_elo:
            early_rr, early_tier = ChessAssistantWindow._should_route_to_refund_reserve(
                self,
                pid,
                int((cur_elo if isinstance(cur_elo, int) and cur_elo > 0 else 0) or ap_rating or live_hint_elo or cached_elo or goal_elo),
                target_elo=goal_elo,
            )
            if early_rr and not tok_st.get("has_credentials"):
                rank_chk = verify_account_ranks_ready(
                    uname or pid,
                    badge,
                    v_acc,
                    target_elo=goal_elo,
                    require_goal_elo=require_goal_elo,
                    require_calibrated_modes=False,
                )
                if not rank_chk.get("ok"):
                    return {"ok": False, "error": rank_chk.get("error") or rank_chk.get("message") or "Vérif rang échouée", "rank_check": rank_chk}
                canon_r = int(rank_chk.get("blitz") or cur_elo or goal_elo)
                return ChessAssistantWindow._lock_account_in_refund_reserve(
                    self, pid, canon_elo=canon_r, tier_key=early_tier, rank_res=rank_chk, log_fn=_log
                )
        if not tok_st.get("has_credentials"):
            _log("Clés API Eldorado manquantes — publication ignorée.", "warn")
            return {"ok": False, "error": "Clés API Eldorado manquantes"}
        # Pre-publish remote anti-duplicate guard (checks both Active and Paused offers on Eldorado)
        find_dup_fn = getattr(sale_server.api, "find_existing_offer_for_account", None)
        if callable(find_dup_fn):
            try:
                dup_chk = find_dup_fn(
                    v_acc,
                    chess_login=str(v_acc.get("chess_login") or v_acc.get("chess_email") or ""),
                    username=uname,
                )
            except Exception as exc:
                dup_chk = {"ok": False, "found": False, "error": str(exc)}
            if isinstance(dup_chk, dict):
                if dup_chk.get("found") is True:
                    exist_oid = str(dup_chk.get("offer_id") or "")
                    exist_st = str(dup_chk.get("state") or "Active")
                    if exist_oid:
                        sale_server.vault.save_account(pid, {
                            "status": "listed",
                            "offer_id": exist_oid,
                            "last_listing_url": f"https://www.eldorado.gg/account-offers/{exist_oid}",
                        })
                        if hasattr(self, "_safe_emit") and hasattr(self, "signals") and self.signals is not None:
                            self._safe_emit(self.signals.sale_statuses, self._build_sale_statuses())
                        self._emit_pool_state()
                    _log(f"Doublon bloqué : offre déjà présente sur Eldorado (id={exist_oid or '?'}, état={exist_st}).", "warn")
                    return {
                        "ok": False,
                        "duplicate": True,
                        "skipped": True,
                        "offer_id": exist_oid,
                        "state": exist_st,
                        "error": f"Offre déjà présente sur Eldorado (id={exist_oid or '?'}, état={exist_st})",
                    }
                if not dup_chk.get("ok") and not dup_chk.get("skipped"):
                    err_dup = str(dup_chk.get("error") or "erreur réseau")
                    _log(f"Vérification anti-doublon Eldorado impossible ({err_dup}) — publication annulée.", "warn")
                    return {"ok": False, "error": f"Vérification anti-doublon impossible : {err_dup}"}

        cached_img = el_cfg.get("cached_offer_image")
        has_img = (
            isinstance(cached_img, dict)
            and any(cached_img.get(k) for k in ("smallImage", "largeImage", "originalSizeImage"))
        ) or (isinstance(cached_img, str) and bool(cached_img.strip()))
        if not has_img and hasattr(sale_server.api, "fetch_my_offers_and_learn_image"):
            try:
                learned = sale_server.api.fetch_my_offers_and_learn_image("547")
                if isinstance(learned, dict) and learned.get("learned_image"):
                    el_cfg["cached_offer_image"] = learned["learned_image"]
                    has_img = True
            except Exception:
                pass
        if not has_img:
            if require_goal_elo:
                early_rr2, early_tier2 = ChessAssistantWindow._should_route_to_refund_reserve(
                    self,
                    pid,
                    int((cur_elo if isinstance(cur_elo, int) and cur_elo > 0 else 0) or ap_rating or live_hint_elo or cached_elo or goal_elo),
                    target_elo=goal_elo,
                )
                if early_rr2:
                    rank_chk2 = verify_account_ranks_ready(
                        uname or pid,
                        badge,
                        v_acc,
                        target_elo=goal_elo,
                        require_goal_elo=require_goal_elo,
                        require_calibrated_modes=False,
                    )
                    if not rank_chk2.get("ok"):
                        return {"ok": False, "error": rank_chk2.get("error") or rank_chk2.get("message") or "Vérif rang échouée", "rank_check": rank_chk2}
                    canon_r2 = int(rank_chk2.get("blitz") or cur_elo or goal_elo)
                    return ChessAssistantWindow._lock_account_in_refund_reserve(
                        self, pid, canon_elo=canon_r2, tier_key=early_tier2, rank_res=rank_chk2, log_fn=_log
                    )
            _log("Image d'offre manquante dans Vente — publication ignorée.", "warn")
            return {"ok": False, "error": "Image d'offre manquante (ouvre Vente puis Pré-remplir + Logo une fois)"}

        if isinstance(cur_elo, int) and cur_elo > 0:
            code_map = {"blitz": ("B", "Blitz"), "bullet": ("Bu", "Bullet"), "rapid": ("R", "Rapide")}
            c_code, c_lbl = code_map.get(tc_cat, ("B", "Blitz"))
            if not isinstance(badge, dict) or not (badge.get("modes") or badge.get("ratings")):
                badge = {
                    "username": uname or pid,
                    "banned": False,
                    "ratings": {tc_cat: int(cur_elo)},
                    "modes": [{"code": c_code, "label": c_lbl, "rating": int(cur_elo)}],
                }
            else:
                b_ratings = dict(badge.get("ratings") or {})
                if int(b_ratings.get(tc_cat) or 0) < int(cur_elo):
                    b_ratings[tc_cat] = int(cur_elo)
                    badge = dict(badge)
                    badge["ratings"] = b_ratings
                    b_modes = [dict(m) for m in (badge.get("modes") or []) if isinstance(m, dict)]
                    updated_m = False
                    for m in b_modes:
                        if str(m.get("code") or "").strip().lower() == c_code.lower() or str(m.get("label") or "").strip().lower() == c_lbl.lower():
                            m["rating"] = int(cur_elo)
                            updated_m = True
                    if not updated_m:
                        b_modes.append({"code": c_code, "label": c_lbl, "rating": int(cur_elo)})
                    badge["modes"] = b_modes
        rank_res = verify_account_ranks_ready(
            uname or pid,
            badge,
            v_acc,
            target_elo=goal_elo,
            require_goal_elo=require_goal_elo,
            require_calibrated_modes=False,
        )
        if not rank_res.get("ok"):
            err_rank = str(rank_res.get("message") or rank_res.get("error") or "Vérification du rang Chess.com échouée")
            _log(f"Vérif rang échouée — publication annulée : {err_rank}", "warn")
            return {"ok": False, "error": rank_res.get("error") or err_rank, "rank_check": rank_res}
        _log(
            rank_res["message"] + (f" (Attention : {'/'.join(rank_res['missing_modes'])} sans partie classée)" if rank_res.get("missing_modes") else ""),
            "ok" if rank_res.get("calibrated") else "info",
        )
        if uname and hasattr(self, "_update_live_account_badge"):
            try:
                if rank_res.get("bullet"):
                    self._update_live_account_badge(uname, "2|1", int(rank_res["bullet"]))
                if rank_res.get("rapid"):
                    self._update_live_account_badge(uname, "10", int(rank_res["rapid"]))
            except Exception:
                pass

        init_fresh_val = int(v_acc.get("initial_elo") or 0)
        use_fresh_bundle = (
            bool(v_acc.get("fresh_account"))
            and init_fresh_val in (800, 1500)
            and (fresh_bundle if fresh_bundle is not None else bool(v_acc.get("fresh_bundle", True)))
            and hasattr(sale_server.api, "create_or_add_fresh_bundle_offer")
        )
        draft_acc = dict(v_acc)
        if use_fresh_bundle:
            draft_acc["fresh_bundle"] = True

        draft = generate_offer_draft(
            prof,
            badge,
            draft_acc,
            el_cfg,
            force_auto_text=not bool(v_acc.get("manual_title_lock")),
        )
        canon_elo = int(draft.get("blitz_elo") or draft.get("best_elo") or cur_elo or goal_elo)
        if require_goal_elo:
            should_rr, rr_tier = ChessAssistantWindow._should_route_to_refund_reserve(
                self, pid, canon_elo, target_elo=goal_elo
            )
            if should_rr:
                return ChessAssistantWindow._lock_account_in_refund_reserve(
                    self,
                    pid,
                    canon_elo=canon_elo,
                    tier_key=rr_tier,
                    rank_res=rank_res,
                    log_fn=_log,
                )
            should_g2g, g2g_tier = ChessAssistantWindow._should_route_to_g2g_reserve(self, pid, canon_elo)
            if should_g2g:
                return ChessAssistantWindow._lock_account_for_g2g_sale(
                    self,
                    pid,
                    canon_elo=canon_elo,
                    tier_key=g2g_tier,
                    rank_res=rank_res,
                    log_fn=_log,
                )
        is_fresh_pub = bool(v_acc.get("fresh_account")) and init_fresh_val in (800, 1500)
        is_opening_loss_pub = (
            (not is_fresh_pub)
            and bool(v_acc.get("allow_sub_2000_sell"))
            and canon_elo < 1600
        )
        use_opening_loss_bundle = (
            is_opening_loss_pub
            and hasattr(sale_server.api, "create_or_add_opening_loss_bundle_offer")
        )
        if use_opening_loss_bundle and not draft_acc.get("opening_loss_bundle"):
            draft_acc["opening_loss_bundle"] = True
            draft = generate_offer_draft(
                prof,
                badge,
                draft_acc,
                el_cfg,
                force_auto_text=not bool(v_acc.get("manual_title_lock")),
            )
        smart_price = float(suggest_price_for_elo(canon_elo, fresh=is_fresh_pub, opening_loss=is_opening_loss_pub))
        if not v_acc.get("manual_price_lock"):
            draft["price"] = smart_price

        if use_fresh_bundle:
            res = sale_server.api.create_or_add_fresh_bundle_offer(draft, init_fresh_val, log_fn=_log)
        elif use_opening_loss_bundle:
            res = sale_server.api.create_or_add_opening_loss_bundle_offer(draft, canon_elo, log_fn=_log)
        else:
            res = sale_server.api.create_account_offer(draft)
        if res.get("ok"):
            offer_id = str(res.get("offer_id") or extract_offer_id_from_response(res) or "")
            detail_id = str(res.get("account_detail_id") or "")
            listing_url = str(res.get("listing_url") or (f"https://www.eldorado.gg/account-offers/{offer_id}" if offer_id else ""))
            save_payload = {
                "status": "listed",
                "offer_id": offer_id,
                "account_detail_id": detail_id,
                "fresh_bundle": bool(use_fresh_bundle and res.get("bundled")),
                "opening_loss_bundle": bool(use_opening_loss_bundle and res.get("bundled")),
                "title": str(draft.get("title") or ""),
                "description": str(draft.get("description") or ""),
                "price": float(draft.get("price") or smart_price),
                "blitz_elo": canon_elo,
                "bullet_elo": int(draft.get("bullet_elo") or rank_res.get("bullet") or 0),
                "rapid_elo": int(draft.get("rapid_elo") or rank_res.get("rapid") or 0),
                "ranks_verified_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
                "last_listing_url": listing_url,
                "last_listed_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
            }
            sale_server.vault.save_account(pid, save_payload)
            if reserve is not None and v_acc.get("reserve_id") and hasattr(reserve, "mark_listed"):
                try:
                    reserve.mark_listed(int(v_acc["reserve_id"]))
                except Exception:
                    pass
            if hasattr(self, "_safe_emit") and hasattr(self, "signals") and self.signals is not None:
                self._safe_emit(self.signals.sale_statuses, self._build_sale_statuses())
            self._emit_pool_state()
            _log(f"Publié sur Eldorado ({canon_elo} ELO, ${save_payload['price']:.2f}) !", "ok")
            return {"ok": True, "offer_id": offer_id, "price": save_payload["price"], "username": uname or pid, "elo": canon_elo}

        err_data = res.get("data")
        if not res.get("error") and isinstance(err_data, dict):
            msgs = err_data.get("messages")
            err_api = "; ".join(str(x) for x in msgs if x) if isinstance(msgs, list) and msgs else str(err_data.get("message") or err_data)
        else:
            err_api = str(res.get("error") or res.get("message") or (err_data if isinstance(err_data, str) else "") or f"Erreur API HTTP {res.get('status_code') or '?'}")
        _log(f"Échec publication API : {err_api}", "error")
        return {"ok": False, "error": err_api}

    def _run_auto_publish_after_goal(self, profile_id: str, target_elo: int = 0, retry_count: int = 0) -> dict:
        pid = str(profile_id or "").strip()
        timers = getattr(self, "_auto_publish_timers", None)
        if isinstance(timers, dict):
            timers.pop(pid, None)
        if not pid or getattr(self, "_shutting_down", False):
            return {"ok": False, "error": "shutting_down"}
        if not bool(getattr(self.cfg, "autopilot_auto_publish_on_goal", True)):
            return {"ok": False, "skipped": True, "reason": "auto_publish_disabled"}
        inflight = getattr(self, "_auto_publish_inflight", None)
        if inflight is None:
            inflight = set()
            self._auto_publish_inflight = inflight
        if pid in inflight:
            return {"ok": False, "error": "already_inflight"}
        inflight.add(pid)
        try:
            res = ChessAssistantWindow._publish_profile_to_eldorado(
                self,
                pid,
                target_elo=target_elo,
                require_goal_elo=True,
            )
            if res.get("refund_reserved"):
                self._emit_js({
                    "type": "toast",
                    "text": f"🛡️ {res.get('username') or pid} verrouillé en réserve refund (palier {res.get('tier') or '?'}) !",
                    "kind": "ok",
                })
            elif res.get("g2g_reserved"):
                self._emit_js({
                    "type": "toast",
                    "text": f"🎯 {res.get('username') or pid} prêt pour la vente G2G (palier {res.get('tier') or '?'}+ · {res.get('elo') or '?'} ELO) !",
                    "kind": "ok",
                })
            elif res.get("ok"):
                self._emit_js({
                    "type": "toast",
                    "text": f"{res.get('username') or pid} en vente Eldorado (${float(res.get('price') or 0):.2f}) !",
                    "kind": "ok",
                })
            elif res.get("error") == "below_target_elo" and retry_count < 3 and not getattr(self, "_shutting_down", False):
                if isinstance(timers, dict):
                    next_attempt = int(retry_count) + 1
                    self._on_autopilot_log(
                        pid,
                        f"Cache ELO Chess.com en retard — nouvelle tentative de mise en vente auto dans 45s ({next_attempt}/3)...",
                        "info",
                    )
                    retry_tmr = threading.Timer(
                        45.0,
                        lambda p=pid, t=int(target_elo or 0), rc=next_attempt: self._run_auto_publish_after_goal(
                            p, target_elo=t, retry_count=rc
                        ),
                    )
                    retry_tmr.daemon = True
                    timers[pid] = retry_tmr
                    retry_tmr.start()
            elif not res.get("skipped") and not res.get("banned") and res.get("error") not in ("below_target_elo", "already_inflight"):
                if "mail_error" not in res and "chess_email_error" not in res:
                    self._emit_js({
                        "type": "toast",
                        "text": f"Échec publication auto ({pid}) : {res.get('error')}",
                        "kind": "error",
                    })
            return res
        except Exception as exc:
            logging.exception("Auto-publication post-objectif échouée")
            self._on_autopilot_log(pid, f"Erreur publication auto : {exc}", "error")
            return {"ok": False, "error": str(exc)}
        finally:
            inflight.discard(pid)
            rr_map = getattr(self, "_pool_refund_targets", None)
            if isinstance(rr_map, dict):
                rr_map.pop(pid, None)

    def publish_accounts_batch_async(self, profile_ids_json: str) -> None:
        """Publish one or multiple selected accounts to Eldorado right from the main app UI."""
        try:
            raw_ids = json.loads(profile_ids_json) if isinstance(profile_ids_json, str) else list(profile_ids_json or [])
        except Exception:
            raw_ids = []
        pids = [str(p).strip() for p in raw_ids if str(p).strip() and str(p).strip() != "default"]
        pids = list(dict.fromkeys(pids))
        if not pids:
            self._emit_js({"type": "toast", "text": "Sélectionne d'abord au moins un compte à publier.", "kind": "warn"})
            return

        sale_server = getattr(self, "_sale_server", None)
        snap_accs = (sale_server.vault.snapshot() or {}).get("accounts", {}) if sale_server is not None else {}
        inflight_exec = getattr(self, "_publish_exec_inflight", set()) or set()
        eligible_pids = []
        skipped_dup = 0
        for pid in pids:
            rec = snap_accs.get(pid) if isinstance(snap_accs.get(pid), dict) else {}
            st = str(rec.get("status") or "").lower()
            if st in ("listed", "sold", STATUS_REFUND_RESERVE, STATUS_REFUND_DELIVERED) or pid in inflight_exec:
                skipped_dup += 1
                continue
            eligible_pids.append(pid)
        if not eligible_pids:
            self._emit_js({"type": "toast", "text": "Compte(s) déjà en vente, vendu(s) ou en cours de publication (doublon évité).", "kind": "warn"})
            return
        self._emit_js({"type": "toast", "text": f"Publication de {len(eligible_pids)} compte(s) sur Eldorado en cours...", "kind": "info"})

        def _worker() -> None:
            ok_items = []
            dup_items = []
            fail_items = []
            for pid in eligible_pids:
                try:
                    res = ChessAssistantWindow._publish_profile_to_eldorado(self, pid, require_goal_elo=False)
                except Exception as exc:
                    res = {"ok": False, "error": str(exc)}
                if res.get("ok"):
                    ok_items.append(res)
                elif res.get("duplicate") or res.get("reason") == "listed":
                    dup_items.append((pid, res.get("error") or "déjà sur Eldorado"))
                else:
                    fail_items.append((pid, res.get("error") or res.get("reason") or "erreur"))
            if hasattr(self, "_safe_emit") and hasattr(self, "signals") and self.signals is not None:
                self._safe_emit(self.signals.sale_statuses, self._build_sale_statuses())
            self._emit_pool_state()
            if ok_items and not fail_items and not dup_items and not skipped_dup:
                prices_txt = ", ".join(f"{x.get('username')} (${float(x.get('price') or 0):.2f})" for x in ok_items[:3])
                more = f" +{len(ok_items) - 3}" if len(ok_items) > 3 else ""
                self._emit_js({"type": "toast", "text": f"Publié sur Eldorado : {prices_txt}{more}", "kind": "ok"})
            elif ok_items:
                extra_dup = len(dup_items) + skipped_dup
                dup_txt = f", {extra_dup} doublon(s) évité(s)" if extra_dup else ""
                self._emit_js({
                    "type": "toast",
                    "text": f"Publication terminée : {len(ok_items)} publié(s){dup_txt}, {len(fail_items)} ignoré(s).",
                    "kind": "warn",
                })
            elif dup_items or skipped_dup:
                self._emit_js({"type": "toast", "text": "Aucune nouvelle offre créée : déjà présent(s) sur Eldorado (doublon bloqué).", "kind": "warn"})
            else:
                first_err = fail_items[0][1] if fail_items else "aucun compte éligible"
                self._emit_js({"type": "toast", "text": f"Aucune publication effectuée : {first_err}", "kind": "error"})

        threading.Thread(target=_worker, daemon=True).start()

    def launch_accounts_to_target(self, profile_ids_json: str, target_elo: int = 0) -> int:
        """Un-exclude selected accounts and immediately start them in Autopilot toward `target_elo` (or smart quota)."""
        try:
            raw_ids = json.loads(profile_ids_json) if isinstance(profile_ids_json, str) else list(profile_ids_json or [])
        except Exception:
            raw_ids = []
        pids = [str(p).strip() for p in raw_ids if str(p).strip() and str(p).strip() != "default"]
        pids = list(dict.fromkeys(pids))
        if not pids:
            self._emit_js({"type": "toast", "text": "Sélectionne d'abord au moins un compte.", "kind": "warn"})
            return 0
        tgt_override: Optional[int] = max(800, min(3000, int(target_elo))) if int(target_elo or 0) > 0 else None
        ap_states = getattr(self, "_ap_states", None)
        assigned_map = getattr(self, "_pool_assigned_targets", None)
        excl_set = {str(x).strip() for x in (getattr(self.cfg, "autopilot_pool_excluded", []) or []) if str(x).strip()}
        changed_cfg = False
        if tgt_override is None and not bool(getattr(self.cfg, "autopilot_smart_quota_allocation", True)):
            self.cfg.autopilot_smart_quota_allocation = True
            changed_cfg = True
        for pid in pids:
            if pid in excl_set:
                excl_set.discard(pid)
                changed_cfg = True
            if hasattr(self, "_pool_manual_stopped"):
                self._pool_manual_stopped.discard(pid)
            if hasattr(self, "_queue_advanced_for"):
                self._queue_advanced_for.discard(pid)
            if isinstance(assigned_map, dict):
                assigned_map.pop(pid, None)
            if isinstance(ap_states, dict) and isinstance(ap_states.get(pid), dict) and not ap_states[pid].get("running"):
                if str(ap_states[pid].get("phase") or "") == "done":
                    ap_states[pid]["phase"] = "idle"
        if changed_cfg:
            self.cfg.autopilot_pool_excluded = list(excl_set)
            _persist_win_config(self)

        launched = 0
        queued_extra = 0
        with self._pool_lock:
            self._pool_stopping = False
            max_conc = ChessAssistantWindow._effective_max_concurrent(self) if hasattr(ChessAssistantWindow, "_effective_max_concurrent") else max(0, int(getattr(self.cfg, "autopilot_max_concurrent", 0) or 0))
            if len(pids) > 1 or (max_conc > 0 and len(pids) > max_conc):
                self._pool_active = True
                if not bool(getattr(self.cfg, "autopilot_queue_enabled", False)):
                    self.cfg.autopilot_queue_enabled = True
                    _persist_win_config(self)
            for pid in pids:
                w = self._autopilot_workers.get(pid)
                if w is not None and w.state.running:
                    continue
                if max_conc > 0:
                    running_now = sum(1 for ww in self._autopilot_workers.values() if ww.state.running) + len(getattr(self, "_pending_queue_launches", set()) or ())
                    if running_now >= max_conc:
                        if launched > 0 or len(pids) > 1:
                            queued_extra += 1
                            continue
                if self._start_autopilot_worker_locked(pid, target_elo_override=tgt_override):
                    launched += 1
        self._emit_pool_state()
        if launched > 0:
            tgt_lbl = f" → {tgt_override} ELO" if tgt_override else f" (quotas ≤ {ChessAssistantWindow._smart_quota_max_elo(self)})"
            extra_lbl = f" (+{queued_extra} en file)" if queued_extra > 0 else ""
            self._emit_js({"type": "toast", "text": f"{launched} compte(s) lancé(s){tgt_lbl}{extra_lbl}.", "kind": "ok"})
        else:
            self._emit_js({"type": "toast", "text": "Impossible de lancer ces comptes (déjà actifs ou limite de simultanés atteinte).", "kind": "warn"})
        return launched

    def _on_autopilot_log(self, profile_id: str, line: str, kind: str) -> None:
        logs = self._ap_logs.setdefault(profile_id, [])
        logs.append({"line": line, "kind": kind})
        if len(logs) > 80:
            self._ap_logs[profile_id] = logs[-80:]
        self._emit_js({"type": "autopilot_log", "profile_id": profile_id, "line": line, "kind": kind})

    def _on_autopilot_game_done(self, _entry: dict) -> None:
        self.tracker.session_games = self.tracker._load_persistent_history()
        self._emit_js({"type": "recent_games_update", "payload": self.tracker.get_session_summary()})
        uname = str((_entry or {}).get("my_username") or "").strip()
        if uname:
            self.refresh_account_badges_async(force=True, target_username=uname)

    def _score_finished_archives(self) -> None:
        if self._stop_worker or not self._archive_accuracy_lock.acquire(blocking=False):
            return

        def score() -> None:
            try:
                updates = 0
                now = time.monotonic()
                pending = {
                    row["my_username"].casefold()
                    for row in self.tracker._load_persistent_history()
                    if row.get("wdl") == "?" and row.get("my_username")
                    and self.tracker._extract_gid(row.get("game_url", ""))
                }
                pending.update(
                    str(row["my_username"]).casefold()
                    for _, row in self.tracker.pending_games() if row.get("my_username")
                )
                for username in sorted(pending):
                    if self._stop_worker:
                        break
                    if now - self._last_archive_sync.get(username, float("-inf")) < 60:
                        continue
                    self._last_archive_sync[username] = now
                    updates += self.tracker.reconcile_with_chesscom(username)
                if not self._stop_worker:
                    updates += self.tracker.complete_archive_accuracy(DEFAULT_STOCKFISH_PATH)
                if updates:
                    self._safe_emit(self.signals.autopilot_game_done, {})
            except Exception:
                logging.exception("Analyse des archives interrompue")
            finally:
                self._archive_accuracy_lock.release()

        threading.Thread(target=score, name="ArchiveAccuracy", daemon=True).start()

    def open_autopilot_login(self, profile_id: str = "") -> None:
        pid = profile_id or self.cfg.autopilot_profile_id
        w = self._autopilot_workers.get(pid)
        if w is not None and w.state.running:
            w.stop()
            w.join(timeout=2.0)
        entry = self._get_profile_entry(pid)
        st = self._ap_states.get(entry["id"], {})
        ap_failed = st.get("phase") == "error"
        url = "https://www.chess.com/login" if (ap_failed or not entry.get("username")) else "https://www.chess.com/play/online"
        self.launch_browser_profile(entry["id"], url_override=url)

    def _get_manual_guard_snapshot(self) -> dict:
        with self._manual_guard_lock:
            return dict(self._manual_guard_state)

    def _set_manual_guard(self, searching: bool, in_game: bool, selected_time: str = "", username: str = "", connected: bool = True) -> None:
        now = time.monotonic()
        with self._manual_guard_lock:
            was_searching = bool(self._manual_guard_state.get("searching"))
            ended_at = float(self._manual_guard_state.get("search_ended_at") or 0.0)
            if was_searching and not searching:
                ended_at = now
            self._manual_guard_state.update(
                {
                    "connected": connected,
                    "searching": bool(searching),
                    "in_game": bool(in_game),
                    "selected_time": selected_time if not in_game else (selected_time or self._manual_guard_state.get("selected_time", "")),
                    "username": username or self._manual_guard_state.get("username", ""),
                    "search_ended_at": ended_at,
                    "updated_at": now,
                }
            )

    def _poll_manual_guard(self, reader: ChessComReader) -> None:
        if not reader.is_connected():
            with self._manual_guard_lock:
                self._manual_guard_state["connected"] = False
                self._manual_guard_state["searching"] = False
                self._manual_guard_state["updated_at"] = time.monotonic()
            return
        st = reader.read_manual_search_state()
        if isinstance(st, dict):
            self._set_manual_guard(
                searching=bool(st.get("searching")),
                in_game=bool(st.get("inGame")),
                selected_time=str(st.get("selectedTime") or ""),
                username=str(st.get("username") or ""),
                connected=True,
            )

    def _start_autopilot_worker_locked(
        self,
        pid: str,
        target_elo_override: Optional[int] = None,
        *,
        calibration_band_mode: bool = False,
        band_min: int = 1400,
        band_max: int = 1600,
        max_games_override: Optional[int] = None,
        time_control_override: str = "",
    ) -> bool:
        """Start one AutopilotWorker under _pool_lock if slot is permitted. Must hold _pool_lock."""
        running_workers = [w for w in self._autopilot_workers.values() if w.state.running]
        max_conc = ChessAssistantWindow._effective_max_concurrent(self)
        if max_conc > 0 and len(running_workers) >= max_conc:
            self._emit_js({
                "type": "toast",
                "text": f"Limite atteinte ({max_conc} comptes simultanés max configurés — augmente ou mets 0 pour illimité).",
                "kind": "warn",
            })
            return False

        used_ports = {w._active_cdp_port for w in running_workers}
        chosen_port = self._pick_free_autopilot_port(used_ports)

        self._ap_logs[pid] = []
        self._emit_js({"type": "autopilot_logs_clear", "profile_id": pid})
        self._queue_advanced_for.discard(pid)
        ChessAssistantWindow._clear_pool_cooldown(self, pid)
        entry = self._get_profile_entry(pid)
        uname = str(entry.get("username") or "").strip()
        cfg_copy = copy.deepcopy(self.cfg)
        cfg_copy.autopilot_profile_id = pid
        if time_control_override and time_control_override in TIME_CONTROL_META:
            cfg_copy.autopilot_time_control = str(time_control_override)
        if calibration_band_mode:
            b_min = int(band_min)
            b_max = int(band_max)
            mid_elo = (b_min + b_max) // 2
            g_lim = max(1, int(max_games_override or 6))
            cfg_copy.autopilot_target_elo = mid_elo
            cfg_copy.autopilot_max_games = g_lim
            cfg_copy.autopilot_target_winrate = 50
            cfg_copy.autopilot_auto_publish_on_goal = False
            cfg_copy.autopilot_sell_on_opening_loss = False
            cfg_copy.autopilot_calibrate_bullet_rapid = False
            cfg_copy.autopilot_smart_quota_allocation = False
            cfg_copy.autopilot_queue_enabled = False
            self._on_autopilot_log(
                pid,
                f"Calibration bande {b_min}-{b_max} : {g_lim} parties (sans vente auto, réglages globaux inchangés).",
                "info",
            )
        elif target_elo_override is not None:
            cfg_copy.autopilot_target_elo = max(800, int(target_elo_override))
            if hasattr(self, "_pool_assigned_targets"):
                self._pool_assigned_targets[pid] = int(cfg_copy.autopilot_target_elo)
        elif bool(getattr(self.cfg, "autopilot_smart_quota_allocation", True)):
            if isinstance(getattr(self, "_pool_refund_targets", None), dict):
                self._pool_refund_targets.pop(pid, None)
            assigned_elo, br_key = ChessAssistantWindow._assign_smart_target_for_profile(self, pid, uname)
            cfg_copy.autopilot_target_elo = int(assigned_elo)
            if not hasattr(self, "_pool_assigned_targets") or self._pool_assigned_targets is None:
                self._pool_assigned_targets = {}
            self._pool_assigned_targets[pid] = int(assigned_elo)
            br_lbl = f"{br_key}+" if int(br_key or 0) >= 2400 else f"{br_key}–{int(br_key) + 99}"
            self._on_autopilot_log(pid, f"Objectif auto (quotas) : {assigned_elo} ELO — tranche {br_lbl}", "info")
        active_total = len(running_workers) + 1
        cpu_cores = os.cpu_count() or 8
        pool_target = max_conc if (getattr(self.cfg, "autopilot_queue_enabled", False) and max_conc > 1) else active_total
        effective_total = max(active_total, pool_target)
        if effective_total > 1:
            per_engine_threads = max(1, min(int(self.cfg.threads) // effective_total, cpu_cores // max(2, effective_total * 2)))
            cfg_copy.threads = per_engine_threads
            cfg_copy.hash_mb = max(32, min(64, int(self.cfg.hash_mb) // effective_total))

        known_users = {str(p.get("username") or "").strip() for p in self.cfg.browser_profiles}
        if self.cfg.chesscom_username:
            known_users.add(self.cfg.chesscom_username.strip())

        def _guard_for(target_pid: str) -> list[dict]:
            guards = [self._get_manual_guard_snapshot()]
            for other_pid, ow in list(self._autopilot_workers.items()):
                if other_pid != target_pid and ow.state.running:
                    guards.append(ow.get_guard_snapshot())
            return guards

        if bool(getattr(self.cfg, "gaming_mode_enabled", False)):
            cfg_copy.threads = 1
            cfg_copy.hash_mb = min(32, int(cfg_copy.hash_mb or 32))

        worker = AutopilotWorker(
            BASE_DIR,
            cfg_copy,
            entry,
            on_state=lambda st, p=pid: self._safe_emit(self.signals.autopilot_state, p, st.to_dict()),
            on_log=lambda line, kind, p=pid: self._safe_emit(self.signals.autopilot_log, p, line, kind),
            on_game_finished=lambda rec: self._safe_emit(self.signals.autopilot_game_done, rec),
            get_manual_guard=lambda p=pid: _guard_for(p),
            known_usernames=known_users,
            cdp_port=chosen_port,
            credentials_provider=lambda p=pid, u=uname: self._lookup_profile_credentials(
                p,
                str(self._get_profile_entry(p).get("username") or u),
            ),
            on_ban_detected=lambda reason, p=pid: self._safe_emit(self.signals.ban_detected, p, reason),
            max_relogin_attempts=int(getattr(cfg_copy, "autopilot_max_relogin_attempts", 3) or 3),
            can_rotate_in_pool=lambda p=pid: self._has_other_pool_candidate(p),
            next_tier_resolver=lambda cur_r, cur_t, p=pid: ChessAssistantWindow._resolve_near_next_bracket_upgrade(
                self, p, cur_r, cur_t
            ),
            pool_backup_count_provider=lambda p=pid: ChessAssistantWindow._count_waiting_pool_backups(self, p),
            proxy_server="",
            should_yield_slot=(None if calibration_band_mode else (lambda p=pid: ChessAssistantWindow._claim_gaming_yield_slot(self, p))),
            calibration_band_mode=bool(calibration_band_mode),
            band_min=int(band_min),
            band_max=int(band_max),
        )
        self._autopilot_workers[pid] = worker
        self._ap_states[pid] = worker.state.to_dict()
        worker.start()
        mode_lbl = "arrière-plan (sans fenêtre)" if cfg_copy.autopilot_headless else "fenêtre visible"
        toast_prefix = (
            f"Calibration ~{(int(band_min) + int(band_max)) // 2} ({cfg_copy.autopilot_max_games} parties)"
            if calibration_band_mode
            else "Autopilot démarré"
        )
        self._emit_js({"type": "toast", "text": f"{toast_prefix} · {entry.get('label', pid)} ({mode_lbl}, :{chosen_port})", "kind": "ok"})
        return True

    def start_calibrate_1500(self, profile_id: str = "", time_control: str = "") -> None:
        """One-click calibration: play 6 games landing cleanly inside 1400-1600 ELO with no auto-sell or config mutation."""
        pid = str(profile_id or self.cfg.autopilot_profile_id or "").strip()
        if not pid or pid == "default":
            self._emit_js({"type": "toast", "text": "Sélectionne d'abord un compte précis (pas le profil par défaut).", "kind": "warn"})
            return
        tc = str(time_control or "").strip()
        with self._pool_lock:
            existing = self._autopilot_workers.get(pid)
            if existing is not None and existing.state.running:
                self._emit_js({"type": "toast", "text": f"Ce compte ({pid}) tourne déjà — arrête-le d'abord.", "kind": "warn"})
                return
            sale_server = getattr(self, "_sale_server", None)
            if sale_server is not None and hasattr(sale_server, "vault"):
                try:
                    v_acc = ((sale_server.vault.snapshot() or {}).get("accounts") or {}).get(pid) or {}
                    if v_acc.get("banned"):
                        self._emit_js({"type": "toast", "text": "Compte banni — calibration refusée.", "kind": "warn"})
                        return
                    if (
                        str(v_acc.get("status") or "").lower() in ("listed", "sold", "refund_reserve", "refund_delivered")
                        or str(v_acc.get("g2g_status") or "").lower() in ("listed", "sold")
                    ):
                        self._emit_js({"type": "toast", "text": "Compte déjà en vente / vendu / réservé — calibration refusée.", "kind": "warn"})
                        return
                except Exception:
                    pass
            self._pending_queue_launches.discard(pid)
            self._pool_stopping = False
            ChessAssistantWindow._clear_pool_cooldown(self, pid)
            if isinstance(getattr(self, "_pool_error_blocked", None), set):
                self._pool_error_blocked.discard(pid)
            if hasattr(self, "_pool_manual_stopped"):
                self._pool_manual_stopped.discard(pid)
            self._start_autopilot_worker_locked(
                pid,
                target_elo_override=1500,
                calibration_band_mode=True,
                band_min=1400,
                band_max=1600,
                max_games_override=6,
                time_control_override=tc,
            )
            self._emit_pool_state()

    def toggle_autopilot(self, profile_id: str = "") -> None:
        pid = profile_id or self.cfg.autopilot_profile_id
        with self._pool_lock:
            self._pending_queue_launches.discard(pid)
            existing = self._autopilot_workers.get(pid)
            if existing is not None and existing.state.running:
                if self.cfg.autopilot_queue_enabled and not getattr(self, "_pool_stopping", False):
                    if not hasattr(self, "_pool_manual_stopped"):
                        self._pool_manual_stopped = set()
                    self._pool_manual_stopped.add(pid)
                in_live_game = existing.state.phase in ("playing", "recovering")
                already_pending_stop = bool(getattr(existing, "stop_after_game_event", None) and existing.stop_after_game_event.is_set())
                if in_live_game and not already_pending_stop and hasattr(existing, "request_stop_after_game"):
                    existing.request_stop_after_game()
                    self._emit_js({
                        "type": "toast",
                        "text": f"Arrêt programmé ({pid}) : le bot finit la partie en cours puis s'arrête.",
                        "kind": "warn",
                    })
                else:
                    existing.stop()
                    self._emit_js({"type": "toast", "text": f"Arrêt immédiat Autopilot ({pid})...", "kind": "info"})
                self._emit_pool_state()
                return
            self._pool_stopping = False
            ChessAssistantWindow._clear_pool_cooldown(self, pid)
            if isinstance(getattr(self, "_pool_error_blocked", None), set):
                self._pool_error_blocked.discard(pid)
            if hasattr(self, "_pool_manual_stopped"):
                self._pool_manual_stopped.discard(pid)
            self._start_autopilot_worker_locked(pid)
            self._emit_pool_state()

    def _get_badges_snapshot(self) -> dict:
        with self._badges_lock:
            return dict(self._account_badges)

    def open_sale_page(self) -> None:
        self.refresh_account_badges_async(force=True)
        url = self._sale_server.start()
        if url:
            webbrowser.open(url)
            self._emit_js({"type": "toast", "text": "Page Vente Eldorado ouverte dans ton navigateur.", "kind": "ok"})

    def toggle_remote_stream(self) -> None:
        if self._remote_stream.running:
            info = self._remote_stream.stop()
            self._emit_js({"type": "remote_stream_info", "info": info})
            self._emit_js({"type": "toast", "text": "Stream téléphone arrêté.", "kind": "info"})
            return
        self._emit_js({"type": "toast", "text": "Création du lien temporaire en cours...", "kind": "info"})

        def _boot():
            info = self._remote_stream.start()
            self._safe_emit(self.signals.remote_stream_info, info)

        threading.Thread(target=_boot, daemon=True).start()

    def _on_remote_stream_info(self, info: dict) -> None:
        self._emit_js({"type": "remote_stream_info", "info": info})
        url = info.get("public_url") or info.get("local_url") or ""
        if not info.get("running") or not url:
            self._last_stream_url = ""
            return
        if url == self._last_stream_url:
            return
        is_first = not self._last_stream_url
        self._last_stream_url = url
        try:
            cb = QApplication.clipboard()
            if cb is not None:
                cb.setText(url)
        except Exception:
            pass
        kind = "ok" if info.get("public_url") else "info"
        if is_first:
            lbl = "Lien HTTPS copié ! Ouvre-le sur ton téléphone." if info.get("public_url") else "Lien Wi-Fi local copié (tunnel public indisponible)."
        else:
            lbl = "Lien stream renouvelé et copié !"
        self._emit_js({"type": "toast", "text": lbl, "kind": kind})

    def attach_cdp(self) -> None:
        self._ensure_worker_alive()
        self._emit_status("Connexion à Chrome (:9229)...", "connected")
        self._cmd_queue.put(("attach_cdp", self.cfg.cdp_url))

    def toggle_scan(self) -> None:
        if self._running:
            self._running = False
            self._cancel_delay_event.set()
            self.overlay.hide()
            self._emit_js({"type": "running", "running": False})
            self._emit_status("Analyse en pause", "connected")
        else:
            # Full recovery on resume while keeping self.tracker (same ongoing game) intact
            self._panic_hidden = False
            self._last_fen_key = ""
            self._last_placement = ""
            self._last_board_polled = None
            self._last_ply = 0
            self._last_turn_polled = None
            self._desync_retries = 0
            self._snap_miss_streak = 0
            self._prev_eval_cp_for_surprise = None
            self._last_result = None
            self._last_timing = None
            self._last_emitted_sig = None
            self._last_auto_moved_fen = ""
            self._cancel_delay_event.clear()
            if not self._worker_thread.is_alive() and not self._stop_worker:
                self._worker_thread = threading.Thread(target=self._browser_and_poll_loop, daemon=True)
                self._worker_thread.start()
            # Drain duplicate queued recover/attach commands so rapid double-clicks recover once cleanly
            pending: list[tuple[str, str]] = []
            while True:
                try:
                    c, a = self._cmd_queue.get_nowait()
                    if c not in ("recover", "attach_cdp"):
                        pending.append((c, a))
                except queue.Empty:
                    break
            for item in pending:
                self._cmd_queue.put(item)
            if not getattr(self, "_engines_warmed_up", False):
                self._engines_warmed_up = True
                self._cmd_queue.put(("warm_up", ""))
            self._cmd_queue.put(("recover", self.cfg.cdp_url))
            self._running = True
            self._emit_js({"type": "panic", "active": False})
            self._emit_js({"type": "running", "running": True})
            self._emit_status("Reprise & reconnexion...", "scanning")

    def _poll_unlinked_profile_browsers(self) -> None:
        """Detect manual sign-ups/logins on open Chrome windows (e.g. :9235+) whose profile has no username yet."""
        if getattr(self, "_creator_busy", False):
            return
        try:
            profiles = list(self.cfg.browser_profiles or [])
        except Exception:
            return
        for p in profiles:
            pid = str(p.get("id") or "").strip()
            if not pid or pid == "default" or str(p.get("username") or "").strip():
                continue
            rel_dir = str(p.get("dir") or f"browser_profiles/{pid}")
            pdir = (BASE_DIR / rel_dir).resolve()
            if not pdir.is_dir():
                continue
            port = _find_cdp_port_owning_dir(pdir)
            if not port:
                continue
            probe = ChessComReader()
            try:
                if probe.connect(f"http://127.0.0.1:{port}", prefer_chess_tab=True):
                    uname = probe.read_logged_in_username()
                    if isinstance(uname, str) and uname.strip():
                        probe.persist_session_cookies(allow_phpsessid_only=True)
                        self._safe_emit(self.signals.profile_username_detected, pid, uname.strip())
            except Exception:
                pass
            finally:
                probe.close()

    def _browser_and_poll_loop(self) -> None:
        reader = ChessComReader()
        last_lobby_user_check = 0.0
        last_unlinked_check = 0.0
        last_guard_poll = 0.0
        last_guard_attach_try = 0.0
        try:
            while not self._stop_worker:
                try:
                    cmd, arg = self._cmd_queue.get_nowait()
                    if cmd == "warm_up":
                        self.engines.warm_up(self.cfg)
                    elif cmd == "launch":
                        ch = reader.launch_stealth_browser(arg, profile_dir=self._resolve_profile_dir(self.cfg.active_browser_profile))
                        self._safe_emit(self.signals.status_msg, f"Navigateur prêt ({ch}, :9229)", "connected")
                    elif cmd == "launch_profile":
                        info = json.loads(arg)
                        pid_launch = str(info.get("profile_id") or "")
                        auto_close = bool(info.get("auto_close_on_login"))
                        logging.info(
                            "Worker launch_profile: pid=%s dir=%s url=%s auto_close=%s",
                            pid_launch, info.get("dir"), info.get("url"), auto_close,
                        )
                        ch = reader.launch_stealth_browser(info["url"], profile_dir=Path(info["dir"]), headless=False, bring_front=True)
                        self._safe_emit(self.signals.status_msg, f"Navigateur prêt ({ch}, :9229)", "connected")
                        uname = reader.read_logged_in_username()
                        if uname:
                            reader.persist_session_cookies(allow_phpsessid_only=True)
                            if auto_close and pid_launch:
                                self._pending_manual_login_pid = ""
                                time.sleep(0.4)
                                reader.close()
                                close_cdp_browser(self.cfg.cdp_url, timeout=2.0)
                                self._safe_emit(self.signals.manual_login_verified, pid_launch, uname)
                            else:
                                self._safe_emit(self.signals.username_detected, uname)
                        else:
                            if auto_close and pid_launch:
                                self._pending_manual_login_pid = pid_launch
                            if info.get("login") and info.get("password"):
                                from autopilot import build_chesscom_login_js
                                fill_js = build_chesscom_login_js(info["login"], info["password"], auto_submit=False)
                                filled_hits = 0
                                for _ in range(16):
                                    time.sleep(0.55)
                                    u_now = reader.read_logged_in_username()
                                    if u_now:
                                        reader.persist_session_cookies(allow_phpsessid_only=True)
                                        if auto_close and pid_launch:
                                            self._pending_manual_login_pid = ""
                                            time.sleep(0.4)
                                            reader.close()
                                            close_cdp_browser(self.cfg.cdp_url, timeout=2.0)
                                            self._safe_emit(self.signals.manual_login_verified, pid_launch, u_now)
                                        else:
                                            self._safe_emit(self.signals.username_detected, u_now)
                                        break
                                    fres = reader.evaluate_js(fill_js)
                                    if isinstance(fres, dict) and fres.get("state") == "filled":
                                        filled_hits += 1
                                        if filled_hits == 1:
                                            self._safe_emit(self.signals.status_msg, "Identifiants pré-remplis — valide la connexion dans Chrome", "connected")
                                        elif filled_hits >= 3:
                                            break
                    elif cmd == "attach_cdp":
                        reader.attach_cdp(arg)
                        self._safe_emit(self.signals.status_msg, "Connecté à Chess.com (:9229)", "connected")
                        uname = reader.read_logged_in_username()
                        if uname:
                            self._safe_emit(self.signals.username_detected, uname)
                    elif cmd == "recover":
                        reader.close()
                        self.engines._analysis_cache.clear()
                        reader.attach_cdp(arg)
                        self._safe_emit(self.signals.status_msg, "Reprise propre sur la partie en cours", "scanning")
                    elif cmd == "auto_attach":
                        try:
                            reader.attach_cdp(arg)
                            self._safe_emit(self.signals.status_msg, "Onglet Chess.com détecté (:9229)", "connected")
                            uname = reader.read_logged_in_username()
                            if uname:
                                self._safe_emit(self.signals.username_detected, uname)
                        except Exception:
                            pass
                except queue.Empty:
                    pass
                except Exception as exc:
                    logging.exception("Erreur worker navigateur (%s)", locals().get("cmd", "?"))
                    self._safe_emit(self.signals.status_msg, f"Erreur : {exc}", "error")
                    if "launch" in str(locals().get("cmd", "")):
                        self._emit_js({"type": "toast", "text": f"Impossible d'ouvrir Chrome : {exc}", "kind": "error"})

                if self._running:
                    if not reader.is_connected():
                        try:
                            reader.attach_cdp(self.cfg.cdp_url)
                            self._safe_emit(self.signals.status_msg, "Connecté à Chess.com (:9229)", "scanning")
                        except Exception:
                            self._safe_emit(self.signals.status_msg, "En attente de Chrome :9229...", "error")
                            time.sleep(0.8)
                            continue

                    try:
                        cfg_snap = copy.copy(self.cfg)
                        snap = reader.read_snapshot(cfg_snap.play_as_color)
                        if snap is None:
                            self._snap_miss_streak += 1
                            if self._any_autopilot_running():
                                now_g = time.monotonic()
                                if (now_g - last_guard_poll) >= 0.45:
                                    last_guard_poll = now_g
                                    self._poll_manual_guard(reader)
                            if self._snap_miss_streak >= 4:
                                self._last_fen_key = ""
                                self._last_emitted_sig = None
                                self._safe_emit(self.signals.snapshot_ready, None, None, None)
                                self._safe_emit(self.signals.status_msg, "En attente d'un échiquier visible...", "connected")
                                time.sleep(0.25)
                            else:
                                time.sleep(0.08)
                            continue
                        self._snap_miss_streak = 0
                        cur_url_low = (snap.game_url or "").lower()
                        is_live_manual_board = (
                            not snap.game_result
                            and ("/analysis" not in cur_url_low and "/review" not in cur_url_low)
                            and (
                                "/game/" in cur_url_low
                                or "/live#" in cur_url_low
                                or snap.ply_count > 0
                                or (
                                    snap.my_clock_sec is not None
                                    and snap.my_clock_sec > 0
                                    and (snap.opp_username or "").strip().lower() not in ("", "opponent", "adversaire", "player", "computer")
                                )
                            )
                        )
                        self._set_manual_guard(searching=False, in_game=is_live_manual_board, username=snap.my_username, connected=True)

                        piece_cnt = sum(1 for c in snap.fen_placement if c.isalpha())
                        cur_url = (snap.game_url or "").split("?")[0]
                        prev_url = (self.tracker.last_game_url or "").split("?")[0]
                        distinct_game_url = bool(cur_url and prev_url and cur_url != prev_url and "/game/" in cur_url and "/game/" in prev_url)
                        is_genuine_restart = bool(
                            snap.ply_count < self.tracker.last_hist_ply
                            and snap.ply_count <= 4
                            and (piece_cnt >= 30 or (snap.san_moves and len(snap.san_moves) <= 4 and piece_cnt >= 26))
                        )
                        if distinct_game_url or is_genuine_restart:
                            self.tracker.reset()
                            self._game_winrate_roll = random.randint(0, 99)
                            self._game_category = ""
                            self._last_fen_key = ""
                            self._last_board_polled = None
                            self._last_result = None
                            self._last_emitted_sig = None
                            self._prev_eval_cp_for_surprise = None
                            reader.persist_session_cookies()
                            if (
                                self.cfg.chesscom_username
                                and self.tracker.session_games
                                and self.tracker.session_games[-1].get("wdl") == "?"
                            ):
                                t_rec = threading.Timer(6.0, self._reconcile_history_bg, args=(self.cfg.chesscom_username,))
                                t_rec.daemon = True
                                t_rec.start()
                        if not self._game_category or snap.ply_count <= 3:
                            max_clk = max(snap.my_clock_sec or 0.0, snap.opp_clock_sec or 0.0)
                            if max_clk > 0.0:
                                self._game_category = "bullet" if max_clk <= 140.0 else ("blitz" if max_clk <= 420.0 else "rapid")

                        if (
                            snap.ply_count == 0
                            and self._last_ply > 0
                            and piece_cnt >= 30
                            and snap.fen_placement == chess.STARTING_BOARD_FEN
                        ):
                            self.tracker.ep_square = None
                            self.tracker.castling_mask = {"K": True, "Q": True, "k": True, "q": True}
                            self.tracker.ply_eval_cache.clear()

                        # Guard against Chess.com clock/ply lag after a piece moves:
                        # If pieces changed by 1 move from _last_board_polled, turn MUST flip;
                        # wait up to ~1s (10 * 100ms) for the DOM clock/ply to catch up.
                        if (
                            self._last_placement
                            and snap.fen_placement != self._last_placement
                            and cfg_snap.play_as_color == "auto"
                            and self._desync_retries < 10
                            and (
                                snap.ply_count == self._last_ply
                                or (
                                    self._last_turn_polled is not None
                                    and snap.turn == self._last_turn_polled
                                    and self._is_one_move_away(self._last_board_polled, snap.fen_placement)
                                )
                            )
                        ):
                            self._desync_retries += 1
                            time.sleep(0.10)
                            continue
                        self._desync_retries = 0
                        self._last_placement = snap.fen_placement
                        self._last_ply = snap.ply_count
                        self._last_turn_polled = snap.turn

                        self.tracker.profile_id = cfg_snap.active_browser_profile
                        self.tracker.profile_username = cfg_snap.chesscom_username
                        my_color = self._resolve_my_color(cfg_snap.play_as_color, snap)
                        our_turn = snap.turn == my_color

                        if cfg_snap.only_my_turn and not our_turn:
                            self._last_result = None
                            self._last_timing = None
                            self._safe_emit(self.signals.snapshot_ready, snap, None, None)
                            self._safe_emit(self.signals.status_msg, f"Tour adverse (coup #{snap.ply_count})", "connected")
                            time.sleep(0.2)
                            continue

                        mode_val = cfg_snap.mode.value if hasattr(cfg_snap.mode, "value") else str(cfg_snap.mode)
                        key = (
                            f"{snap.fen_placement}_{snap.ply_count}_{'w' if snap.turn == chess.WHITE else 'b'}_"
                            f"{mode_val}_{cfg_snap.custom_elo}_{cfg_snap.humanize_moves}_"
                            f"{cfg_snap.stockfish_depth}_{cfg_snap.lc0_weights}_{cfg_snap.maia_hybrid}_"
                            f"{cfg_snap.stealth_preset}_{cfg_snap.target_winrate}_{cfg_snap.opening_repertoire_white}_{cfg_snap.opening_repertoire_black}"
                        )
                        if key != self._last_fen_key:
                            board = snap.to_board(ep_square=self.tracker.ep_square)
                            # Apply persistent game castling mask (cannot regain castling once K/R moved)
                            if not self.tracker.castling_mask["K"]:
                                board.castling_rights &= ~chess.BB_H1
                            if not self.tracker.castling_mask["Q"]:
                                board.castling_rights &= ~chess.BB_A1
                            if not self.tracker.castling_mask["k"]:
                                board.castling_rights &= ~chess.BB_H8
                            if not self.tracker.castling_mask["q"]:
                                board.castling_rights &= ~chess.BB_A8
                            if not board.is_valid():
                                time.sleep(0.15)
                                continue
                            if board.legal_moves.count() == 0:
                                # Terminal state (checkmate or stalemate): record final ply cleanly in GameTracker
                                if board.is_checkmate():
                                    res = EngineResult(
                                        selected_move="",
                                        candidates=[],
                                        source_label="Échec et mat !",
                                        true_eval_cp=-10000,
                                        true_eval_mate=0,
                                    )
                                else:
                                    res = EngineResult(
                                        selected_move="",
                                        candidates=[],
                                        source_label="Partie nulle (Pat)",
                                        true_eval_cp=0,
                                    )
                                self._last_fen_key = key
                                self._last_result = res
                                self._last_timing = None
                                self._safe_emit(self.signals.snapshot_ready, snap, res, None)
                                self._safe_emit(self.signals.status_msg, res.source_label, "connected")
                                time.sleep(0.25)
                                continue
                            self._last_board_polled = board
                            opp_accs_snap = list(self.tracker.opp_move_accs)
                            opp_acc_live = aggregate_caps_accuracy(opp_accs_snap) if opp_accs_snap else None
                            opp_rating_live = snap.opp_rating or self.tracker.last_opp_rating
                            my_rating_live = snap.my_rating or self.tracker.last_my_rating
                            res = self.engines.analyze(
                                board,
                                cfg_snap,
                                clock_sec=snap.my_clock_sec,
                                my_eval_cp=self.tracker.prev_my_cp,
                                opp_acc=opp_acc_live,
                                opp_rating=opp_rating_live,
                                opp_moves_count=len(opp_accs_snap),
                                our_turn=our_turn,
                                my_rating=my_rating_live,
                                game_roll=self._game_winrate_roll,
                            )
                            gap = 50
                            if len(res.candidates) >= 2 and res.candidates[0].eval_cp is not None and res.candidates[1].eval_cp is not None:
                                gap = abs(res.candidates[0].eval_cp - res.candidates[1].eval_cp)

                            cur_w_cp = (res.true_eval_cp or 0) * (1 if snap.turn == chess.WHITE else -1)
                            surprise = False
                            if self._prev_eval_cp_for_surprise is not None and our_turn:
                                if abs(cur_w_cp - self._prev_eval_cp_for_surprise) >= 120 or board.is_check():
                                    surprise = True
                            self._prev_eval_cp_for_surprise = cur_w_cp

                            timing = compute_human_delay(
                                board,
                                gap,
                                cfg_snap.adaptive_timing,
                                remaining_sec=snap.my_clock_sec,
                                preset=cfg_snap.stealth_preset,
                                opponent_surprise=surprise,
                                recent_delays=self._recent_delays,
                                time_control_cat=self._game_category,
                                opp_remaining_sec=snap.opp_clock_sec,
                            )
                            if timing.delay_sec > 0:
                                self._recent_delays.append(timing.delay_sec)
                                if len(self._recent_delays) > 6:
                                    self._recent_delays.pop(0)
                            if not self._running:
                                continue
                            self._last_fen_key = key
                            self._last_result = res
                            self._last_timing = timing
                            logging.info(
                                "Analyzed ply=%s mode=%s eff_elo=%s move=%s",
                                snap.ply_count,
                                mode_val,
                                getattr(res, "effective_elo", None),
                                res.selected_move,
                            )
                            self._safe_emit(self.signals.snapshot_ready, snap, res, timing)
                            self._safe_emit(self.signals.status_msg, f"Coup #{snap.ply_count} · {res.source_label}", "scanning")

                            if cfg_snap.auto_move and is_live_manual_board and our_turn and not self._panic_hidden and key != self._last_auto_moved_fen:
                                self._last_auto_moved_fen = key
                                self._cancel_delay_event.clear()
                                cancelled = False
                                if timing.delay_sec > 0:
                                    cancelled = self._cancel_delay_event.wait(timeout=timing.delay_sec)
                                post_wait_snap = reader.read_snapshot(cfg_snap.play_as_color) if (not cancelled and self._running and not self._panic_hidden and not self._stop_worker) else None
                                still_live_same_pos = bool(
                                    post_wait_snap is not None
                                    and not post_wait_snap.game_result
                                    and post_wait_snap.fen_placement == snap.fen_placement
                                    and post_wait_snap.turn == snap.turn
                                )
                                if still_live_same_pos and len(res.selected_move) >= 4:
                                    src_sq = chess.parse_square(res.selected_move[:2])
                                    dst_sq = chess.parse_square(res.selected_move[2:4])
                                    human_move_mouse(
                                        snap.square_center_xy(src_sq),
                                        snap.square_center_xy(dst_sq),
                                        jitter_px=cfg_snap.auto_move_jitter_px,
                                        drag_ratio=cfg_snap.drag_move_ratio,
                                    )
                                    # Handle promotion dialog if Auto-Promote is off in Chess.com
                                    if len(res.selected_move) == 5:
                                        time.sleep(0.14)
                                        if reader.has_promotion_popup():
                                            promo_ch = res.selected_move[4].lower()
                                            step_map = {"q": 0, "n": 1, "r": 2, "b": 3}
                                            offset_sq = step_map.get(promo_ch, 0)
                                            f_idx = chess.square_file(dst_sq)
                                            r_idx = chess.square_rank(dst_sq)
                                            target_r = (r_idx - offset_sq) if r_idx == 7 else (r_idx + offset_sq)
                                            target_r = max(0, min(7, target_r))
                                            human_click_xy(snap.square_center_xy(chess.square(f_idx, target_r)), jitter_px=4)
                        else:
                            # Lazily backfill any un-evaluated earlier plies from san_moves
                            if snap.san_moves and len(self.tracker.ply_eval_cache) <= len(snap.san_moves):
                                try:
                                    rb = chess.Board()
                                    boards_by_ply = [(0, rb.copy(stack=False))]
                                    for p_idx, s_txt in enumerate(snap.san_moves, 1):
                                        rb.push_san(s_txt)
                                        boards_by_ply.append((p_idx, rb.copy(stack=False)))
                                    missing = [(p_idx, b_k) for p_idx, b_k in reversed(boards_by_ply) if p_idx not in self.tracker.ply_eval_cache]
                                    if missing:
                                        for p_idx, b_k in missing[:2]:
                                            ecp, emate, ebest = self.engines.true_eval_only(b_k)
                                            if ecp is not None or emate is not None:
                                                raw_cp = ecp if ecp is not None else (10000 if (emate or 0) > 0 else -10000)
                                                w_cp = raw_cp if b_k.turn == chess.WHITE else -raw_cp
                                                w_mate = (emate if b_k.turn == chess.WHITE else -emate) if emate is not None else None
                                                self.tracker.ply_eval_cache[p_idx] = (w_cp, w_mate, ebest)
                                        self._safe_emit(self.signals.snapshot_ready, snap, self._last_result, self._last_timing)
                                        continue
                                except Exception:
                                    pass
                            # Keep overlay geometry aligned without re-sending analysis payload to JS
                            self._safe_emit(self.signals.snapshot_ready, snap, self._last_result, self._last_timing)
                    except Exception as exc:
                        logging.exception("Poll/analyze error")
                        self._safe_emit(self.signals.status_msg, f"Erreur : {exc} — reconnexion...", "error")
                        self._last_fen_key = ""
                        self._desync_retries = 0
                        reader.close()
                        self.engines.close()
                        time.sleep(0.35)
                    time.sleep(0.15)
                else:
                    now_t = time.monotonic()
                    ap_active = self._any_autopilot_running()
                    if ap_active and not reader.is_connected() and (now_t - last_guard_attach_try) >= 2.5:
                        last_guard_attach_try = now_t
                        try:
                            manual_port = int(str(self.cfg.cdp_url).rsplit(":", 1)[-1].split("/")[0])
                        except Exception:
                            manual_port = 9229
                        if not self._is_tcp_port_free(manual_port):
                            try:
                                reader.attach_cdp(self.cfg.cdp_url)
                            except Exception:
                                pass
                    if ap_active and (now_t - last_guard_poll) >= 0.45:
                        last_guard_poll = now_t
                        try:
                            self._poll_manual_guard(reader)
                        except Exception:
                            pass
                    check_interval = 1.1 if getattr(self, "_pending_manual_login_pid", "") else 3.5
                    if reader.is_connected() and (now_t - last_lobby_user_check) >= check_interval:
                        last_lobby_user_check = now_t
                        try:
                            uname = reader.read_logged_in_username()
                            if uname:
                                reader.persist_session_cookies(allow_phpsessid_only=True)
                                pending_pid = getattr(self, "_pending_manual_login_pid", "")
                                if pending_pid:
                                    self._pending_manual_login_pid = ""
                                    time.sleep(0.5)
                                    reader.close()
                                    close_cdp_browser(self.cfg.cdp_url, timeout=2.0)
                                    self._safe_emit(self.signals.manual_login_verified, pending_pid, uname)
                                else:
                                    self._safe_emit(self.signals.username_detected, uname)
                        except Exception:
                            reader.close()
                    if (now_t - last_unlinked_check) >= 4.5:
                        last_unlinked_check = now_t
                        try:
                            self._poll_unlinked_profile_browsers()
                        except Exception:
                            pass
                    time.sleep(0.08)
        finally:
            reader.close()

    @staticmethod
    def _is_one_move_away(prev_board: Optional[chess.Board], new_placement: str) -> bool:
        if prev_board is None:
            return False
        for mv in prev_board.legal_moves:
            tmp = prev_board.copy(stack=False)
            tmp.push(mv)
            if tmp.board_fen() == new_placement:
                return True
        return False

    @staticmethod
    def _resolve_my_color(play_as_color: str, snap: Optional[BoardSnapshot]) -> chess.Color:
        if play_as_color == "w":
            return chess.WHITE
        if play_as_color == "b":
            return chess.BLACK
        if snap is not None and snap.my_color_hint is not None:
            return snap.my_color_hint
        return chess.BLACK if (snap and snap.flipped) else chess.WHITE

    def _on_snapshot_ready(
        self,
        snap: Optional[BoardSnapshot],
        res: Optional[EngineResult],
        timing,
    ) -> None:
        my_color_for_overlay = self._resolve_my_color(self.cfg.play_as_color, snap)
        is_our_turn = bool(snap is not None and snap.turn == my_color_for_overlay)
        self.overlay.update_overlay(
            snap,
            res,
            self.cfg.overlay_enabled and self._running and not self._panic_hidden,
            our_turn=is_our_turn,
            opacity=self.cfg.overlay_opacity,
            show_threats=self.cfg.show_threats,
        )
        if snap is None:
            return
        if res is None:
            if snap.game_result:
                game_payload = self.tracker.update_from_snapshot(snap, None, my_color_for_overlay, log_moves=True)
                self._emit_js({"type": "game_state", "payload": game_payload})
            return

        cache_sig = (
            id(res),
            len(self.tracker.ply_eval_cache),
            len(snap.san_moves),
            snap.my_clock_str,
            snap.opp_clock_str,
            snap.game_result,
            snap.opp_username,
            snap.my_rating,
            snap.opp_rating,
        )
        if cache_sig == self._last_emitted_sig:
            return
        if id(res) != getattr(self, "_last_res_id", None):
            self._last_res_id = id(res)
            self.overlay.set_preview_move("")
        self._last_emitted_sig = cache_sig

        my_color = my_color_for_overlay
        self._last_my_color = my_color
        detected_user = getattr(snap, "my_username", "")
        if detected_user:
            self._on_username_detected(detected_user)
        if self.cfg.chesscom_username and not self._auto_fetched_chesscom:
            self._auto_fetched_chesscom = True
            self.fetch_chesscom_stats_async(self.cfg.chesscom_username)
        flip_sign = -1 if snap.turn != my_color else 1

        def fmt_my_eval(cp_val, mate_val) -> tuple[str, int, Optional[int]]:
            if mate_val is not None:
                m = mate_val * flip_sign
                return (f"+M{abs(m)}" if m > 0 else f"-M{abs(m)}"), (10000 if m > 0 else -10000), m
            if cp_val is not None:
                v = cp_val * flip_sign
                return f"{v / 100.0:+.2f}", v, None
            return "—", 0, None

        top_cp = res.true_eval_cp if res.true_eval_cp is not None else (res.candidates[0].eval_cp if res.candidates else 0)
        top_mate = res.true_eval_mate if res.true_eval_mate is not None else (res.candidates[0].mate if res.candidates else None)
        my_eval_str, my_cp, my_mate = fmt_my_eval(top_cp, top_mate)
        meaning_txt, verdict_txt, verdict_cls = describe_eval_fr(my_cp, my_mate)

        game_payload = self.tracker.update_from_snapshot(snap, res, my_color, log_moves=True)
        self._emit_js({"type": "game_state", "payload": game_payload})

        cp_white = top_cp if top_cp is not None else 0
        if snap.turn == chess.BLACK:
            cp_white = -cp_white
        white_ratio = 0.5 + max(-0.45, min(0.45, cp_white / 1600.0))

        cur_board = snap.to_board(ep_square=self.tracker.ep_square)
        selected_san = res.selected_move
        selected_mate = None
        found_cand_san = False
        for c in res.candidates:
            if c.uci == res.selected_move:
                selected_san = c.san
                selected_mate = c.mate
                found_cand_san = True
                break
        if not found_cand_san and res.selected_move:
            try:
                mv_sel = chess.Move.from_uci(res.selected_move)
                if mv_sel in cur_board.legal_moves:
                    selected_san = cur_board.san(mv_sel)
            except Exception:
                pass
        game_phase = detect_game_phase(cur_board)
        move_motif = explain_move_fr(cur_board, res.selected_move, mate=selected_mate or top_mate)
        mat_delta = material_delta_fr(cur_board, my_color)

        payload = {
            "selected_move": res.selected_move,
            "selected_san": selected_san,
            "move_motif": move_motif,
            "game_phase": game_phase,
            "material_delta": mat_delta,
            "source_label": res.source_label,
            "depth": res.depth,
            "elapsed_ms": res.elapsed_ms,
            "effective_elo": getattr(res, "effective_elo", None),
            "configured_elo": self.cfg.custom_elo if self.cfg.mode == EngineMode.ELO_CUSTOM else (1500 if self.cfg.mode == EngineMode.ELO_1500 else (2000 if self.cfg.mode == EngineMode.ELO_2000 else None)),
            "white_ratio": white_ratio,
            "my_eval_str": my_eval_str,
            "my_eval_verdict": f"{verdict_txt} · {meaning_txt}",
            "my_eval_class": verdict_cls,
            "delay_sec": timing.delay_sec if timing else 0.0,
            "delay_reason": timing.reason if timing else "",
            "opening_label": game_payload.get("opening_label", ""),
            "my_clock_str": snap.my_clock_str,
            "opp_clock_str": snap.opp_clock_str,
            "my_clock_sec": snap.my_clock_sec,
            "opp_threat_mate": res.opp_threat_mate if (is_our_turn and self.cfg.show_threats) else None,
            "opp_threat_uci": res.opp_threat_uci if (is_our_turn and self.cfg.show_threats) else None,
            "opp_threat_piece": res.opp_threat_piece if (is_our_turn and self.cfg.show_threats) else "",
            "opp_threat_gain_cp": res.opp_threat_gain_cp if (is_our_turn and self.cfg.show_threats) else 0,
            "candidates": [
                {
                    "uci": c.uci,
                    "san": c.san,
                    "eval_str": c.format_eval(),
                    "my_eval_str": fmt_my_eval(c.eval_cp, c.mate)[0],
                    "pv_uci": c.pv_uci,
                }
                for c in res.candidates
            ],
        }
        self._emit_js({"type": "analysis", "payload": payload})

    def closeEvent(self, event) -> None:
        if (
            self.cfg.minimize_to_tray
            and not self._force_quit
            and hasattr(self, "tray")
            and not self.testAttribute(Qt.WidgetAttribute.WA_DontShowOnScreen)
        ):
            event.ignore()
            self.hide()
            self.tray.showMessage(
                "Board Notes" if self.cfg.discreet_title else "Chess Assistant Pro",
                "Réduit en arrière-plan (clic droit sur l'icône pour rouvrir ou quitter).",
                QSystemTrayIcon.MessageIcon.Information,
                2000,
            )
            return
        if not self._confirm_stop_active_workers():
            event.ignore()
            return
        self._shutdown_cleanly()
        super().closeEvent(event)


_SINGLE_INSTANCE_HANDLE = None


def _acquire_single_instance_lock(wait_sec: float = 0.0) -> bool:
    """Prevent two copies of Chess Assistant Pro from running simultaneously on the same accounts."""
    global _SINGLE_INSTANCE_HANDLE
    if sys.platform != "win32":
        return True
    try:
        import ctypes
        kernel32 = ctypes.windll.kernel32
        ERROR_ALREADY_EXISTS = 183
        deadline = time.monotonic() + max(0.0, float(wait_sec))
        while True:
            handle = kernel32.CreateMutexW(None, False, "Local\\ChessAssistantPro_SingleInstance")
            err = kernel32.GetLastError()
            if handle and err != ERROR_ALREADY_EXISTS:
                _SINGLE_INSTANCE_HANDLE = handle
                return True
            if handle:
                kernel32.CloseHandle(handle)
            if time.monotonic() >= deadline:
                return False
            time.sleep(0.25)
    except Exception:
        return True


def main() -> None:
    # Detach cleanly into pythonw.exe so any launching CMD window can close immediately
    if (
        "--child" not in sys.argv
        and "--stay" not in sys.argv
        and Path(sys.executable).name.lower() == "python.exe"
    ):
        pythonw = Path(sys.executable).with_name("pythonw.exe")
        if pythonw.is_file():
            flags = getattr(subprocess, "DETACHED_PROCESS", 0x8) | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0x200)
            subprocess.Popen(
                [str(pythonw), __file__, "--child"],
                cwd=str(BASE_DIR),
                creationflags=flags,
                close_fds=True,
            )
            return

    if sys.stdout is None:
        sys.stdout = open(os.devnull, "w", encoding="utf-8")
    if sys.stderr is None:
        sys.stderr = open(os.devnull, "w", encoding="utf-8")

    def _log_unhandled(exc_type, exc_value, exc_tb) -> None:
        logging.critical("Unhandled exception", exc_info=(exc_type, exc_value, exc_tb))

    sys.excepthook = _log_unhandled
    threading.excepthook = lambda args: logging.critical(
        "Unhandled thread exception (%s)", args.thread.name if args.thread else "?",
        exc_info=(args.exc_type, args.exc_value, args.exc_traceback),
    )

    try:
        import ctypes
        ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID("ChessAssistant.Pro.App")
    except Exception:
        pass

    app = QApplication(sys.argv)
    if not _acquire_single_instance_lock(wait_sec=6.0 if "--restarted" in sys.argv else 0.0):
        QMessageBox.information(
            None,
            "Chess Assistant Pro déjà ouvert",
            "Une instance de Chess Assistant Pro tourne déjà.\n"
            "Une seule instance est autorisée pour éviter les doublons de comptes, les défaites et la saturation RAM/CPU.",
        )
        sys.exit(0)
    app_ico = _build_app_icon()
    if not app_ico.isNull():
        app.setWindowIcon(app_ico)
    while not is_access_unlocked(BASE_DIR):
        code, ok = QInputDialog.getText(
            None,
            "Accès privé",
            "Code d'accès requis pour utiliser l'application :",
            QLineEdit.EchoMode.Password,
        )
        if not ok:
            sys.exit(0)
        if unlock_access(BASE_DIR, code):
            break
        QMessageBox.warning(None, "Accès refusé", "Code d'accès invalide.")
    win = ChessAssistantWindow()
    win.show()
    try:
        import ctypes

        hwnd = int(win.winId())
        ctypes.windll.user32.ShowWindow(hwnd, 5)
        ctypes.windll.user32.SetForegroundWindow(hwnd)
    except Exception:
        pass
    sys.exit(app.exec())


if __name__ == "__main__":
    main()
