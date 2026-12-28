# Chess Assistant Pro - engines.py
from __future__ import annotations

import ctypes
import io
import os
import random
import re
import signal
import subprocess
import sys
import threading
import time
import zipfile
from collections import OrderedDict
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Optional

import chess
import chess.engine
import requests

from config import AppConfig, BIN_DIR, DEFAULT_LC0_PATH, DEFAULT_STOCKFISH_PATH, EngineMode, WEIGHTS_DIR
from stealth import STEALTH_PRESETS, pick_humanized_move


@dataclass
class MoveCandidate:
    uci: str
    san: str
    eval_cp: Optional[int] = None
    mate: Optional[int] = None
    pv_uci: list[str] = field(default_factory=list)
    source: str = ""

    def format_eval(self) -> str:
        if self.mate is not None:
            return f"M{self.mate}" if self.mate > 0 else f"-M{abs(self.mate)}"
        if self.eval_cp is not None:
            return f"{self.eval_cp / 100.0:+.2f}"
        return "—"


@dataclass
class EngineResult:
    selected_move: str
    candidates: list[MoveCandidate]
    depth: int = 0
    nps: int = 0
    source_label: str = ""
    elapsed_ms: int = 0
    true_eval_cp: Optional[int] = None
    true_eval_mate: Optional[int] = None
    true_best_uci: Optional[str] = None
    opp_threat_mate: Optional[int] = None
    opp_threat_uci: Optional[str] = None
    opp_threat_piece: str = ""
    opp_threat_gain_cp: int = 0
    effective_elo: Optional[int] = None


MAIA_WEIGHTS_URLS: dict[str, str] = {
    "maia-1100": "https://github.com/CSSLab/maia-chess/raw/master/maia_weights/maia-1100.pb.gz",
    "maia-1500": "https://github.com/CSSLab/maia-chess/raw/master/maia_weights/maia-1500.pb.gz",
    "maia-1900": "https://github.com/CSSLab/maia-chess/raw/master/maia_weights/maia-1900.pb.gz",
}


def install_maia_pack(
    model_name: str = "maia-1500",
    progress_cb: Optional[Callable[[str], None]] = None,
) -> tuple[Path, Path]:
    """Download Lc0 (DirectML GPU) + requested Maia weights into bin/ and weights/."""
    BIN_DIR.mkdir(parents=True, exist_ok=True)
    WEIGHTS_DIR.mkdir(parents=True, exist_ok=True)

    weight_key = model_name if model_name in MAIA_WEIGHTS_URLS else "maia-1500"
    weights_path = WEIGHTS_DIR / f"{weight_key}.pb.gz"

    if not DEFAULT_LC0_PATH.is_file():
        if progress_cb:
            progress_cb("Recherche de la dernière version de Lc0 GPU...")
        rel = requests.get(
            "https://api.github.com/repos/LeelaChessZero/lc0/releases/latest",
            timeout=15,
        )
        rel.raise_for_status()
        assets = rel.json().get("assets", [])
        chosen = None
        for pref in ("windows-onnx-dml.zip", "windows-cpu-dnnl.zip", "windows-cpu-openblas.zip"):
            chosen = next((a for a in assets if a.get("name", "").endswith(pref)), None)
            if chosen:
                break
        if not chosen:
            raise RuntimeError("Binaire Lc0 Windows introuvable sur GitHub Releases.")
        if progress_cb:
            progress_cb(f"Téléchargement de {chosen['name']}...")
        zresp = requests.get(chosen["browser_download_url"], timeout=120)
        zresp.raise_for_status()
        with zipfile.ZipFile(io.BytesIO(zresp.content)) as zf:
            for member in zf.namelist():
                fname = Path(member).name
                if not fname:
                    continue
                lower = fname.lower()
                if lower == "lc0.exe" or lower.endswith(".dll"):
                    (BIN_DIR / fname).write_bytes(zf.read(member))
        if not DEFAULT_LC0_PATH.is_file():
            raise RuntimeError("Extraction de lc0.exe échouée.")

    if not weights_path.is_file():
        if progress_cb:
            progress_cb(f"Téléchargement des poids {weight_key}...")
        wresp = requests.get(MAIA_WEIGHTS_URLS[weight_key], timeout=60, allow_redirects=True)
        wresp.raise_for_status()
        weights_path.write_bytes(wresp.content)

    return DEFAULT_LC0_PATH, weights_path


def _score_to_cp_and_mate(score: chess.engine.PovScore, turn: chess.Color) -> tuple[int, Optional[int]]:
    rel = score.pov(turn)
    if rel.is_mate():
        m = rel.mate() or 1
        cp = 10000 - abs(m) * 100 if m > 0 else -10000 + abs(m) * 100
        return cp, m
    return rel.score(mate_score=10000) or 0, None


def _effective_elo_for_clock(target_elo: int, clock_sec: Optional[float]) -> int:
    """Apply realistic bullet/blitz time-pressure drift without throwing winning endgames."""
    if clock_sec is None:
        return target_elo
    penalty = 150 if clock_sec < 10.0 else (75 if clock_sec < 25.0 else (25 if clock_sec < 55.0 else 0))
    return max(750, target_elo - penalty)


def _is_forced_short_mate(
    mate: Optional[int],
    target_elo: Optional[int],
    clock_sec: Optional[float] = None,
) -> bool:
    """Return True when converting a forced #1..#4 mate should skip human slip randomization."""
    if mate is None or mate <= 0:
        return False
    if mate <= 2:
        return True
    elo = target_elo if target_elo is not None else 3500
    return mate <= 4 and (elo >= 1350 or (clock_sec is not None and clock_sec < 25.0))


def _is_opponent_repeating(board: chess.Board) -> bool:
    """Detect when opponent is oscillating pieces or repeating board positions (draw attempt)."""
    if len(board.move_stack) < 4:
        return False
    if board.is_repetition(2):
        return True
    opp_last = board.move_stack[-1]
    opp_prev = board.move_stack[-3]
    return (opp_last.from_square, opp_last.to_square) == (opp_prev.to_square, opp_prev.from_square)


def _repetition_hazard(board: chess.Board, mv: chess.Move) -> int:
    """
    Classify repetition risk of candidate move `mv`:
      0 = clean non-repeating move (or delivers checkmate)
      1 = directly reverses our preceding move (A->B then B->A ping-pong)
      2 = creates 2nd repetition OR allows opponent an immediate 3-fold draw reply
      3 = immediately claims/creates 3-fold repetition or 50-move draw
    """
    if len(board.move_stack) < 2 or board.halfmove_clock < 2:
        return 0
    after = board.copy(stack=True)
    after.push(mv)
    if after.is_checkmate():
        return 0
    if after.is_repetition(3) or after.can_claim_threefold_repetition() or after.is_fifty_moves():
        return 3
    if after.is_repetition(2):
        return 2
    if len(board.move_stack) >= 7 and after.halfmove_clock >= 6:
        for opp_mv in after.legal_moves:
            after.push(opp_mv)
            creates_3fold = after.is_repetition(3)
            after.pop()
            if creates_3fold:
                return 2
    my_prev = board.move_stack[-2]
    if (mv.from_square, mv.to_square) == (my_prev.to_square, my_prev.from_square):
        return 1
    return 0


def compute_adaptive_base_elo(
    target_elo: int,
    my_cp: Optional[int] = None,
    opp_acc: Optional[float] = None,
    opp_rating: Optional[int] = None,
    opp_moves_count: int = 0,
    my_mate: Optional[int] = None,
    anti_draw: bool = False,
    my_rating: Optional[int] = None,
    target_winrate: int = 90,
    game_roll: Optional[int] = None,
    apply_rating_ceiling: bool = True,
) -> int:
    """
    Soft natural dynamic adaptation:
      - Caps excessive slider ELO against the account's own rating & opponent's rating
        so a ~1950 account doesn't suddenly play 2540 Super-GM (7 ACPL) against 1900s.
      - Adapts to target_winrate (100/90/80/70):
          * 100%: converts winning leads cleanly without throwing endgames while staying under safe_ceiling.
          * 90/80/70%: plays a realistic soft/contested game in (100 - target_winrate)% of games.
      - Relaxes accuracy when clearly winning (+2.5 / +4.0 / +7.0+) for human endgames,
        except during a short forced mate (#1..#4) or active opponent draw repetition.
    """
    eff_base = target_elo
    safe_ceiling: Optional[int] = None
    in_short_mate = my_mate is not None and 1 <= my_mate <= 4
    if apply_rating_ceiling and my_rating is not None and my_rating > 0 and not in_short_mate:
        anchor = max(my_rating, opp_rating) if (opp_rating is not None and opp_rating > 0) else my_rating
        margin = 240 if (opp_acc is None or opp_acc < 86.0) else 280
        safe_ceiling = max(1100, anchor + margin)
        if eff_base > safe_ceiling:
            eff_base = safe_ceiling

    is_soft_game = (
        70 <= target_winrate <= 95
        and game_roll is not None
        and game_roll < (100 - target_winrate)
        and not in_short_mate
    )
    if is_soft_game:
        soft_drop = round(140 + max(0, 90 - target_winrate) * 4.5)
        if opp_rating is not None and opp_rating > 0:
            opp_off = round(35 - max(0, 90 - target_winrate) * 2.5)
            soft_cap = max(850, opp_rating + opp_off)
        else:
            soft_cap = max(850, eff_base - soft_drop)
        eff_base = min(eff_base, soft_cap)

    adj = 0
    skip_lead_relax = in_short_mate or (anti_draw and my_cp is not None and my_cp >= 50)
    if my_cp is not None and not skip_lead_relax:
        if target_winrate == 100 and not is_soft_game:
            if my_cp <= 40:
                adj += 100
            elif my_cp >= 400:
                adj -= 60
            elif my_cp >= 250:
                adj -= 35
            elif my_cp >= 150:
                adj -= 15
        else:
            if my_cp >= 700:
                adj -= 280
            elif my_cp >= 400:
                adj -= 210
            elif my_cp >= 250:
                adj -= 130
            elif my_cp >= 150:
                adj -= 55

    if opp_moves_count >= 6 and (my_cp is None or my_cp < 250):
        opp_delta = 0
        allow_boost = (my_cp is None or my_cp >= -160) or (target_winrate == 100 and not is_soft_game)
        if opp_acc is not None:
            if opp_acc < 66.0 and not (target_winrate == 100 and my_cp is not None and my_cp < 50):
                opp_delta -= 140
            elif opp_acc < 74.0 and not (target_winrate == 100 and my_cp is not None and my_cp < 50):
                opp_delta -= 85
            elif opp_acc >= 90.0 and allow_boost:
                opp_delta += 95
            elif opp_acc >= 85.0 and allow_boost:
                opp_delta += 60
        if opp_rating is not None and opp_delta <= 0:
            if opp_rating < eff_base - 180 and not (target_winrate == 100 and my_cp is not None and my_cp < 50):
                opp_delta -= min(120, (eff_base - opp_rating) // 3)
            elif opp_delta == 0 and opp_rating >= eff_base + 160 and allow_boost:
                opp_delta += 65
        adj += max(-180, min(100, opp_delta))

    adapted = eff_base + max(-320, min(100, adj))
    if safe_ceiling is not None:
        adapted = min(adapted, safe_ceiling)
    return max(850, adapted)


def _extract_engine_pid(engine: Optional[chess.engine.SimpleEngine]) -> Optional[int]:
    """Return the OS PID of a SimpleEngine child process without touching any other process."""
    if engine is None:
        return None
    try:
        proto = getattr(engine, "protocol", None)
        tr = getattr(proto, "transport", None) if proto is not None else None
        if tr is not None and hasattr(tr, "get_pid"):
            pid = tr.get_pid()
            return int(pid) if pid else None
    except Exception:
        pass
    return None


def _is_pid_alive(pid: int) -> bool:
    """Return True if process `pid` is still running."""
    if not pid or pid <= 0:
        return False
    if sys.platform == "win32":
        try:
            k32 = ctypes.windll.kernel32
            SYNCHRONIZE = 0x00100000
            PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
            h = k32.OpenProcess(SYNCHRONIZE | PROCESS_QUERY_LIMITED_INFORMATION, False, int(pid))
            if not h:
                return False
            try:
                code = ctypes.c_ulong(0)
                if k32.GetExitCodeProcess(h, ctypes.byref(code)):
                    return code.value == 259  # STILL_ACTIVE
                return False
            finally:
                k32.CloseHandle(h)
        except Exception:
            return False
    try:
        os.kill(int(pid), 0)
        return True
    except OSError:
        return False


def compute_gaming_cpu_mask(total_cpus: Optional[int] = None, *, gaming_mode: bool = True) -> int:
    """
    Build a Windows CPU affinity bitmask keeping Chess Pool threads off primary game cores.
    On 16-thread CPUs (e.g. Ryzen 7 5800X3D), reserves logical CPUs 0..9 cleanly for games.
    """
    n = max(1, int(total_cpus or os.cpu_count() or 8))
    if not gaming_mode or n < 4:
        return (1 << n) - 1
    keep_upper = max(2, min(6, n // 2))
    start_idx = max(1, n - keep_upper)
    mask = 0
    for idx in range(start_idx, n):
        mask |= (1 << idx)
    return mask or ((1 << n) - 1)


def apply_process_cpu_profile(pid: Optional[int], *, gaming_mode: bool) -> bool:
    """Apply live OS priority and CPU affinity for Gaming Mode without interrupting running games."""
    if not pid or pid <= 0 or sys.platform != "win32":
        return False
    try:
        k32 = ctypes.windll.kernel32
        PROCESS_SET_INFORMATION = 0x0200
        PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
        BELOW_NORMAL_PRIORITY_CLASS = 0x00004000
        NORMAL_PRIORITY_CLASS = 0x00000020
        h = k32.OpenProcess(PROCESS_SET_INFORMATION | PROCESS_QUERY_LIMITED_INFORMATION, False, int(pid))
        if not h:
            return False
        try:
            prio = BELOW_NORMAL_PRIORITY_CLASS if gaming_mode else NORMAL_PRIORITY_CLASS
            ok_p = bool(k32.SetPriorityClass(h, prio))
            mask = compute_gaming_cpu_mask(gaming_mode=gaming_mode)
            ok_a = bool(k32.SetProcessAffinityMask(h, ctypes.c_size_t(mask)))
            return ok_p or ok_a
        finally:
            k32.CloseHandle(h)
    except Exception:
        return False


def _terminate_pid_if_alive(pid: Optional[int], wait_sec: float = 0.35) -> None:
    """Wait briefly for `pid` to exit after quit(), then force-terminate ONLY that exact PID."""
    if not pid or pid <= 0:
        return
    deadline = time.monotonic() + max(0.0, wait_sec)
    while time.monotonic() < deadline:
        if not _is_pid_alive(pid):
            return
        time.sleep(0.05)
    if not _is_pid_alive(pid):
        return
    if sys.platform == "win32":
        try:
            k32 = ctypes.windll.kernel32
            PROCESS_TERMINATE = 0x0001
            h = k32.OpenProcess(PROCESS_TERMINATE, False, int(pid))
            if h:
                try:
                    k32.TerminateProcess(h, 1)
                finally:
                    k32.CloseHandle(h)
                return
        except Exception:
            pass
    try:
        os.kill(int(pid), getattr(signal, "SIGKILL", signal.SIGTERM))
    except Exception:
        pass


class StockfishManager:
    def __init__(self, exe_path: Path = DEFAULT_STOCKFISH_PATH) -> None:
        self.exe_path = exe_path
        self._engine: Optional[chess.engine.SimpleEngine] = None
        self._pid: Optional[int] = None
        self._last_elo: Optional[int] = None

    def is_available(self) -> bool:
        return self.exe_path.is_file()

    def _ensure_started(self, cfg: AppConfig, target_elo: Optional[int]) -> chess.engine.SimpleEngine:
        if self._engine is None:
            creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
            self._engine = chess.engine.SimpleEngine.popen_uci(
                str(self.exe_path),
                creationflags=creationflags,
            )
            self._pid = _extract_engine_pid(self._engine)
            gaming_on = bool(getattr(cfg, "gaming_mode_enabled", False))
            th_cnt = 1 if gaming_on else max(1, int(cfg.threads))
            hm_mb = min(32, max(16, int(cfg.hash_mb))) if gaming_on else max(16, int(cfg.hash_mb))
            self._engine.configure({"Threads": th_cnt, "Hash": hm_mb})
            if gaming_on:
                apply_process_cpu_profile(self._pid, gaming_mode=True)

        if target_elo != self._last_elo:
            if target_elo is not None and target_elo < 1320:
                skill = max(0, min(4, int((target_elo - 800) / 140)))
                self._engine.configure({"UCI_LimitStrength": False, "Skill Level": skill})
            elif target_elo is not None and target_elo < 3100:
                clamped = max(1320, min(3190, target_elo))
                self._engine.configure({"Skill Level": 20, "UCI_LimitStrength": True, "UCI_Elo": clamped})
            else:
                self._engine.configure({"Skill Level": 20, "UCI_LimitStrength": False})
            self._last_elo = target_elo
        return self._engine

    @staticmethod
    def _build_limit(
        cfg: AppConfig,
        target_elo: Optional[int],
        legal_count: int,
        clock_sec: Optional[float] = None,
    ) -> tuple[chess.engine.Limit, int]:
        depth = cfg.stockfish_depth
        ms = cfg.stockfish_movetime_ms
        mpv = cfg.multipv
        if target_elo is not None and target_elo < 1350:
            depth = min(depth, 6 + max(0, target_elo - 800) // 200)
            ms = min(ms, 130 + max(0, target_elo - 800) // 4)
            mpv = max(mpv, 10)
        elif target_elo is not None and target_elo < 1650:
            depth = min(depth, 8 + (target_elo - 1350) // 100)
            mpv = max(mpv, 8)
        elif target_elo is not None and target_elo < 2300:
            depth = min(depth, 11 + (target_elo - 1650) // 250)
            mpv = max(mpv, 6)
        # Fast engine budget under low clock / Bullet scramble to avoid flagging
        if cfg.result_based_strength:
            # Move selection uses eng.play(limit); MultiPV<=3 covers guards, anti-repetition & eval gap (~7x less CPU).
            mpv = min(mpv, 3)
        if bool(getattr(cfg, "gaming_mode_enabled", False)):
            # Gaming mode: lighter depth & brisk movetime so games never freeze Valorant or lose on time
            depth = min(depth, 11)
            ms = min(ms, 240)
            mpv = min(mpv, 3)
        if clock_sec is not None:
            if clock_sec <= 6.0:
                depth = min(depth, 7)
                ms = min(ms, 40)
                mpv = min(mpv, 3)
            elif clock_sec <= 15.0:
                depth = min(depth, 9)
                ms = min(ms, 75)
                mpv = min(mpv, 4)
            elif clock_sec <= 35.0:
                depth = min(depth, 11)
                ms = min(ms, 130)
            elif clock_sec <= 55.0:
                ms = min(ms, 230)
        return chess.engine.Limit(depth=depth, time=ms / 1000.0), min(mpv, max(1, legal_count))

    def analyze(
        self,
        board: chess.Board,
        cfg: AppConfig,
        target_elo: Optional[int] = None,
        clock_sec: Optional[float] = None,
    ) -> EngineResult:
        if not board.is_valid() or board.legal_moves.count() == 0:
            raise ValueError("Position transitoire ou partie terminée")

        t0 = time.perf_counter()
        legal_cnt = board.legal_moves.count()
        eff_target = _effective_elo_for_clock(target_elo, clock_sec) if (
            target_elo is not None and cfg.humanize_moves and not cfg.result_based_strength
        ) else target_elo
        try:
            eng = self._ensure_started(cfg, eff_target)
            limit, multipv = self._build_limit(cfg, eff_target, legal_cnt, clock_sec=clock_sec)
            infos = eng.analyse(board, limit, multipv=multipv)
        except (chess.engine.EngineError, chess.engine.EngineTerminatedError, BrokenPipeError):
            # Auto-recover if Stockfish crashed on a transient board state
            self.close()
            eng = self._ensure_started(cfg, eff_target)
            limit, multipv = self._build_limit(cfg, eff_target, legal_cnt, clock_sec=clock_sec)
            infos = eng.analyse(board, limit, multipv=multipv)

        if not isinstance(infos, list):
            infos = [infos]

        candidates: list[MoveCandidate] = []
        raw_pairs: list[tuple[chess.Move, int]] = []
        max_depth = 0
        nps = 0

        for info in infos:
            pv = info.get("pv") or []
            if not pv:
                continue
            mv = pv[0]
            score = info.get("score")
            cp, mate = _score_to_cp_and_mate(score, board.turn) if score else (0, None)
            max_depth = max(max_depth, info.get("depth", 0))
            nps = max(nps, info.get("nps", 0))
            candidates.append(
                MoveCandidate(
                    uci=mv.uci(),
                    san=board.san(mv),
                    eval_cp=cp,
                    mate=mate,
                    pv_uci=[m.uci() for m in pv[:5]],
                    source="Stockfish Local",
                )
            )
            raw_pairs.append((mv, cp))

        if not candidates:
            fallback = next(iter(board.legal_moves))
            return EngineResult(
                selected_move=fallback.uci(),
                candidates=[MoveCandidate(fallback.uci(), board.san(fallback), 0, None, [fallback.uci()], "Fallback")],
                source_label="Fallback",
            )

        eff_elo = target_elo if target_elo is not None else 3500
        _, temp_mult = STEALTH_PRESETS.get(cfg.stealth_preset, (1.0, 1.0))
        chosen: Optional[chess.Move] = None

        if cfg.result_based_strength:
            play_result = eng.play(board, limit)
            if not isinstance(play_result.move, chess.Move) or play_result.move not in board.legal_moves:
                raise chess.engine.EngineError("Stockfish returned an invalid calibrated move")
            chosen = play_result.move
            # Guard 1: Prevent erratic UCI_Elo opening self-sabotage (e.g. 2...h6, 6...Ng8) on early development
            if (
                board.ply() < 8
                and target_elo is not None
                and target_elo >= 1700
                and len(candidates) >= 2
                and candidates[0].eval_cp is not None
            ):
                best_cp = candidates[0].eval_cp
                chosen_uci = chosen.uci()
                matched = next((c for c in candidates if c.uci == chosen_uci and c.eval_cp is not None), None)
                sound_open = [c for c in candidates[:3] if c.eval_cp is not None and (best_cp - c.eval_cp) <= 35]
                if sound_open and (matched is None or (best_cp - matched.eval_cp) > 45):
                    chosen = chess.Move.from_uci(sound_open[0].uci)
            # Guard 2: Prevent accidental stalemate blunders when clearly winning (+1.50+)
            if candidates and candidates[0].eval_cp is not None and candidates[0].eval_cp >= 150:
                after_b = board.copy(stack=False)
                after_b.push(chosen)
                if after_b.is_stalemate():
                    for c in candidates:
                        alt = chess.Move.from_uci(c.uci)
                        if alt in board.legal_moves:
                            tmp_b = board.copy(stack=False)
                            tmp_b.push(alt)
                            if not tmp_b.is_stalemate() and (c.mate and c.mate > 0 or (c.eval_cp or 0) >= 80):
                                chosen = alt
                                break

        if chosen is None and _is_forced_short_mate(candidates[0].mate, eff_elo, clock_sec):
            chosen = chess.Move.from_uci(candidates[0].uci)

        # Use Stockfish's genuine UCI_Elo/Skill Level move picker via play() up to < 2250 ELO;
        # above 2250, pick_humanized_move handles tight human inaccuracies without 40ms/depth-10 blunders.
        if chosen is None and cfg.humanize_moves and eff_target is not None and eff_target < 2250 and board.ply() >= 4:
            play_prob = 0.65 if eff_target < 1700 else (0.50 if eff_target < 2050 else 0.30)
            if random.random() < play_prob:
                try:
                    play_depth = min(11, 6 + max(0, eff_target - 800) // 220)
                    play_limit = chess.engine.Limit(depth=play_depth, time=min(0.09, max(0.04, cfg.stockfish_movetime_ms / 1000.0 * 0.35)))
                    play_res = eng.play(board, play_limit)
                    if play_res and play_res.move in board.legal_moves:
                        chosen = play_res.move
                except Exception:
                    chosen = None

        if chosen is None:
            chosen = pick_humanized_move(
                raw_pairs,
                eff_elo,
                humanize=cfg.humanize_moves,
                temp_mult=temp_mult,
                ply=board.ply(),
                remaining_sec=clock_sec,
            )
        elapsed = int((time.perf_counter() - t0) * 1000)
        label = f"Stockfish ({target_elo} ELO)" if target_elo else "Stockfish Max"
        return EngineResult(
            selected_move=chosen.uci(),
            candidates=candidates,
            depth=max_depth,
            nps=nps,
            source_label=label,
            elapsed_ms=elapsed,
        )

    def close(self) -> None:
        eng = self._engine
        pid = self._pid or _extract_engine_pid(eng)
        self._engine = None
        self._pid = None
        self._last_elo = None
        if eng is not None:
            try:
                eng.quit()
            except Exception:
                try:
                    eng.close()
                except Exception:
                    pass
        if pid:
            _terminate_pid_if_alive(pid)


class StockfishAPIClient:
    """Online Stockfish 17 API client (chess-api.com + Lichess Cloud Eval fallback)."""

    def analyze(self, board: chess.Board, depth: int = 16) -> EngineResult:
        t0 = time.perf_counter()
        fen = board.fen()

        # Primary: chess-api.com
        try:
            resp = requests.post(
                "https://chess-api.com/v1",
                json={"fen": fen, "depth": min(18, max(8, depth)), "variants": 3},
                timeout=2.0,
            )
            if resp.ok:
                data = resp.json()
                move_uci = data.get("move") or data.get("lan")
                if move_uci:
                    mv = chess.Move.from_uci(move_uci[:4] + (move_uci[4:] if len(move_uci) > 4 else ""))
                    if mv in board.legal_moves:
                        eval_val = data.get("eval")
                        mate_val = data.get("mate")
                        cp = int(round(float(eval_val) * 100)) if eval_val is not None else None
                        cand = MoveCandidate(
                            uci=mv.uci(),
                            san=board.san(mv),
                            eval_cp=cp,
                            mate=int(mate_val) if mate_val is not None else None,
                            pv_uci=data.get("continuationArr", [mv.uci()])[:5],
                            source="chess-api.com",
                        )
                        return EngineResult(
                            selected_move=mv.uci(),
                            candidates=[cand],
                            depth=int(data.get("depth", depth)),
                            source_label="API Stockfish (chess-api.com)",
                            elapsed_ms=int((time.perf_counter() - t0) * 1000),
                        )
        except Exception:
            pass

        # Fallback: Lichess Cloud Eval
        try:
            resp = requests.get(
                "https://lichess.org/api/cloud-eval",
                params={"fen": fen, "multiPv": 3},
                timeout=2.0,
            )
            if resp.ok:
                data = resp.json()
                pvs = data.get("pvs") or []
                candidates: list[MoveCandidate] = []
                for p in pvs:
                    moves_str = p.get("moves", "").split()
                    if not moves_str:
                        continue
                    mv = chess.Move.from_uci(moves_str[0])
                    if mv in board.legal_moves:
                        candidates.append(
                            MoveCandidate(
                                uci=mv.uci(),
                                san=board.san(mv),
                                eval_cp=p.get("cp"),
                                mate=p.get("mate"),
                                pv_uci=moves_str[:5],
                                source="Lichess Cloud",
                            )
                        )
                if candidates:
                    return EngineResult(
                        selected_move=candidates[0].uci,
                        candidates=candidates,
                        depth=int(data.get("depth", 0)),
                        source_label="API Lichess Cloud",
                        elapsed_ms=int((time.perf_counter() - t0) * 1000),
                    )
        except Exception:
            pass

        raise RuntimeError("API Stockfish indisponible")


class LocalLLMAndGPUManager:
    """
    Runs either:
      1) Lc0 + Maia/Leela weights on GPU (recommended for 6GB VRAM), or
      2) Local LLM via Ollama (e.g. qwen2.5:7b-instruct-q4_K_M on 6GB VRAM)
    with legal-move verification via python-chess.
    """

    def __init__(self, stockfish_fallback: StockfishManager) -> None:
        self._sf = stockfish_fallback
        self._lc0_pool: OrderedDict[str, chess.engine.SimpleEngine] = OrderedDict()
        self._lc0_lock = threading.Lock()
        self._lc0_max_pool = 3

    def _try_lc0(self, board: chess.Board, cfg: AppConfig) -> Optional[EngineResult]:
        if not DEFAULT_LC0_PATH.is_file() or not cfg.lc0_weights or not Path(cfg.lc0_weights).is_file():
            return None

        t0 = time.perf_counter()
        wkey = str(cfg.lc0_weights)
        is_maia = "maia" in Path(wkey).name.lower()
        multipv = min(cfg.multipv, max(1, board.legal_moves.count()))
        maia_nodes = 18 if multipv > 1 else 1
        limit = chess.engine.Limit(nodes=maia_nodes) if is_maia else chess.engine.Limit(time=cfg.stockfish_movetime_ms / 1000.0)

        with self._lc0_lock:
            eng = self._lc0_pool.get(wkey)
            if eng is not None:
                self._lc0_pool.move_to_end(wkey)
            else:
                while len(self._lc0_pool) >= self._lc0_max_pool:
                    _, old_eng = self._lc0_pool.popitem(last=False)
                    try:
                        old_eng.quit()
                    except Exception:
                        pass
                creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
                eng = chess.engine.SimpleEngine.popen_uci(
                    str(DEFAULT_LC0_PATH),
                    creationflags=creationflags,
                )
                eng.configure({"WeightsFile": wkey})
                self._lc0_pool[wkey] = eng

            try:
                infos = eng.analyse(board, limit, multipv=multipv)
            except (chess.engine.EngineError, chess.engine.EngineTerminatedError, BrokenPipeError):
                self._lc0_pool.pop(wkey, None)
                try:
                    eng.quit()
                except Exception:
                    pass
                return None
            except Exception:
                try:
                    infos = eng.analyse(board, limit)
                except Exception:
                    self._lc0_pool.pop(wkey, None)
                    try:
                        eng.quit()
                    except Exception:
                        pass
                    return None
        if not isinstance(infos, list):
            infos = [infos]
        label = "Lc0 + Maia GPU (nodes=1)" if is_maia else "Lc0 GPU"
        candidates: list[MoveCandidate] = []
        max_depth = 1
        nps = 0
        for info in infos:
            pv = info.get("pv") or []
            if not pv:
                continue
            mv = pv[0]
            score = info.get("score")
            cp, mate = _score_to_cp_and_mate(score, board.turn) if score else (0, None)
            max_depth = max(max_depth, info.get("depth", 1))
            nps = max(nps, info.get("nps", 0))
            candidates.append(MoveCandidate(mv.uci(), board.san(mv), cp, mate, [m.uci() for m in pv[:5]], label))
        if not candidates:
            return None
        return EngineResult(
            selected_move=candidates[0].uci,
            candidates=candidates,
            depth=max_depth,
            nps=nps,
            source_label=label,
            elapsed_ms=int((time.perf_counter() - t0) * 1000),
        )

    def _try_ollama(self, board: chess.Board, cfg: AppConfig) -> Optional[EngineResult]:
        t0 = time.perf_counter()
        legal_uci = [m.uci() for m in board.legal_moves]
        legal_san = [board.san(m) for m in board.legal_moves]
        prompt = (
            "You are a strong chess engine. Pick the single best legal move in UCI format (e.g. e2e4).\n"
            f"FEN: {board.fen()}\n"
            f"Side to move: {'White' if board.turn == chess.WHITE else 'Black'}\n"
            f"Legal moves (UCI): {' '.join(legal_uci[:60])}\n"
            "Reply ONLY with the chosen UCI move, nothing else."
        )
        try:
            resp = requests.post(
                f"{cfg.ollama_url.rstrip('/')}/api/generate",
                json={
                    "model": cfg.ollama_model,
                    "prompt": prompt,
                    "stream": False,
                    "options": {"temperature": 0.15, "num_predict": 12},
                },
                timeout=2.5,
            )
            if not resp.ok:
                return None
            text = (resp.json().get("response") or "").strip()
            # Match UCI first, then SAN
            for tok in re.findall(r"[a-h][1-8][a-h][1-8][qrbn]?", text.lower()):
                mv = chess.Move.from_uci(tok)
                if mv in board.legal_moves:
                    return EngineResult(
                        selected_move=mv.uci(),
                        candidates=[MoveCandidate(mv.uci(), board.san(mv), None, None, [mv.uci()], f"Ollama ({cfg.ollama_model})")],
                        source_label=f"LLM Local ({cfg.ollama_model})",
                        elapsed_ms=int((time.perf_counter() - t0) * 1000),
                    )
            for tok in re.findall(r"[A-Za-z0-9+#=\-]+", text):
                if tok in legal_san:
                    mv = board.parse_san(tok)
                    return EngineResult(
                        selected_move=mv.uci(),
                        candidates=[MoveCandidate(mv.uci(), tok, None, None, [mv.uci()], f"Ollama ({cfg.ollama_model})")],
                        source_label=f"LLM Local ({cfg.ollama_model})",
                        elapsed_ms=int((time.perf_counter() - t0) * 1000),
                    )
        except Exception:
            return None
        return None

    def analyze(self, board: chess.Board, cfg: AppConfig) -> EngineResult:
        res = self._try_lc0(board, cfg)
        if res is not None:
            return res
        res = self._try_ollama(board, cfg)
        if res is not None:
            return res
        # Graceful fallback: Stockfish calibrated to ~1100 ELO if Ollama/Lc0 not running
        if self._sf.is_available():
            out = self._sf.analyze(board, cfg, target_elo=1320)
            out.source_label = "Fallback 1320 ELO (Ollama/Lc0 hors ligne)"
            return out
        raise RuntimeError("Ni Lc0, ni Ollama, ni Stockfish local disponible.")

    def close(self) -> None:
        with self._lc0_lock:
            while self._lc0_pool:
                _, eng = self._lc0_pool.popitem()
                try:
                    eng.quit()
                except Exception:
                    pass


class UnifiedEngineService:
    _CACHE_MAX = 128

    def __init__(self) -> None:
        self.sf = StockfishManager()
        self.ref_sf = StockfishManager()
        self.api = StockfishAPIClient()
        self.llm = LocalLLMAndGPUManager(self.sf)
        self._analysis_cache: OrderedDict[tuple, EngineResult] = OrderedDict()
        self._after_eval_cache: OrderedDict[tuple, tuple[Optional[int], Optional[int], Optional[str]]] = OrderedDict()

    def _attach_true_eval(
        self,
        board: chess.Board,
        res: EngineResult,
        cfg: AppConfig,
        clock_sec: Optional[float] = None,
    ) -> EngineResult:
        """
        Compute objective full-strength Stockfish evaluation & best move
        for accurate /10 move grading and material status, independent of ELO cap.
        """
        if (cfg.mode == EngineMode.STOCKFISH_MAX or (cfg.result_based_strength and not cfg.show_threats)) and res.candidates:
            res.true_eval_cp = res.candidates[0].eval_cp
            res.true_eval_mate = res.candidates[0].mate
            res.true_best_uci = res.candidates[0].uci
            self._detect_opp_threats(board, res, cfg)
            return res

        if not self.ref_sf.is_available() or not board.is_valid() or board.legal_moves.count() == 0 or (clock_sec is not None and clock_sec <= 45.0):
            if res.candidates:
                res.true_eval_cp = res.candidates[0].eval_cp
                res.true_eval_mate = res.candidates[0].mate
                res.true_best_uci = res.candidates[0].uci
            return res

        ref_depth = 8 if (clock_sec is not None and clock_sec <= 12.0) else (11 if (clock_sec is not None and clock_sec <= 28.0) else 16)
        ref_ms = 45 if (clock_sec is not None and clock_sec <= 12.0) else (95 if (clock_sec is not None and clock_sec <= 28.0) else 220)
        try:
            ref_cfg = AppConfig(
                mode=EngineMode.STOCKFISH_MAX,
                stockfish_depth=ref_depth,
                stockfish_movetime_ms=ref_ms,
                threads=max(1, cfg.threads // 2),
                hash_mb=128,
                multipv=1,
                humanize_moves=False,
            )
            ref = self.ref_sf.analyze(board, ref_cfg, target_elo=None)
            if ref.candidates:
                res.true_eval_cp = ref.candidates[0].eval_cp
                res.true_eval_mate = ref.candidates[0].mate
                res.true_best_uci = ref.candidates[0].uci
        except Exception:
            if res.candidates:
                res.true_eval_cp = res.candidates[0].eval_cp
                res.true_eval_mate = res.candidates[0].mate
                res.true_best_uci = res.candidates[0].uci

        self._detect_opp_threats(board, res, cfg)
        return res

    _PIECE_VAL_THREAT = {
        chess.PAWN: (1, "Pion"),
        chess.KNIGHT: (3, "Cavalier"),
        chess.BISHOP: (3, "Fou"),
        chess.ROOK: (5, "Tour"),
        chess.QUEEN: (9, "Dame"),
    }

    def _detect_opp_threats(self, board: chess.Board, res: EngineResult, cfg: AppConfig) -> None:
        """Detect forced mate threats or major hanging-piece capture threats on null move."""
        if not cfg.show_threats or board.is_check() or board.legal_moves.count() == 0:
            return
        try:
            null_b = board.copy(stack=False)
            null_b.push(chess.Move.null())
            # 1. Zero-cost Mate-in-1 check first
            for mv in null_b.legal_moves:
                tmp = null_b.copy(stack=False)
                tmp.push(mv)
                if tmp.is_checkmate():
                    res.opp_threat_mate = 1
                    res.opp_threat_uci = mv.uci()
                    return
            # 2. Fast shallow Mate-in-2 check when evaluation suggests severe tactical trouble
            if (res.true_eval_cp is not None and res.true_eval_cp < -120) and self.ref_sf.is_available():
                thr_cfg = AppConfig(
                    mode=EngineMode.STOCKFISH_MAX,
                    stockfish_depth=5,
                    stockfish_movetime_ms=25,
                    threads=1,
                    hash_mb=32,
                    multipv=1,
                    humanize_moves=False,
                )
                # Strip null move from stack so python-chess does not emit null-move UCI history warnings
                clean_null_b = chess.Board(null_b.fen())
                thr = self.ref_sf.analyze(clean_null_b, thr_cfg, target_elo=None)
                if thr.candidates and thr.candidates[0].mate and 0 < thr.candidates[0].mate <= 2:
                    res.opp_threat_mate = thr.candidates[0].mate
                    res.opp_threat_uci = thr.candidates[0].uci
                    return
            # 3. Hanging Queen / Rook or undefended minor piece threat check (< 0.5 ms)
            best_gain = 0
            best_mv: Optional[chess.Move] = None
            best_name = ""
            for mv in null_b.legal_moves:
                if not null_b.is_capture(mv) or null_b.is_en_passant(mv):
                    continue
                victim = null_b.piece_at(mv.to_square)
                attacker = null_b.piece_at(mv.from_square)
                if not victim or not attacker:
                    continue
                v_val, v_name = self._PIECE_VAL_THREAT.get(victim.piece_type, (0, ""))
                a_val, _ = self._PIECE_VAL_THREAT.get(attacker.piece_type, (9, ""))
                defended = null_b.is_attacked_by(board.turn, mv.to_square)
                net = v_val if not defended else (v_val - a_val)
                if (v_val >= 5 and net >= 2) or (not defended and v_val >= 3):
                    if net > best_gain:
                        best_gain = net
                        best_mv = mv
                        best_name = v_name
            if best_mv is not None and best_gain >= 3:
                res.opp_threat_uci = best_mv.uci()
                res.opp_threat_piece = best_name
                res.opp_threat_gain_cp = best_gain * 100
        except Exception:
            pass

    @staticmethod
    def _apply_repertoire_opening(board: chess.Board, res: EngineResult, cfg: AppConfig) -> EngineResult:
        """Keep first moves consistent with user's configured White/Black opening repertoire."""
        ply = board.ply()
        if ply == 0 and cfg.opening_repertoire_white != "auto":
            try:
                mv = board.parse_san(cfg.opening_repertoire_white)
                if mv in board.legal_moves:
                    res.selected_move = mv.uci()
                    res.source_label = f"Répertoire ({cfg.opening_repertoire_white})"
            except Exception:
                pass
        elif ply == 1 and cfg.opening_repertoire_black != "auto":
            try:
                mv = board.parse_san(cfg.opening_repertoire_black)
                if mv in board.legal_moves:
                    # Ensure chosen defense isn't an outright blunder against an unusual 1st move
                    best_cp = res.true_eval_cp if res.true_eval_cp is not None else 0
                    matched = next((c for c in res.candidates if c.uci == mv.uci()), None)
                    if matched is None or matched.eval_cp is None or (best_cp - matched.eval_cp) <= 75:
                        res.selected_move = mv.uci()
                        res.source_label = f"Répertoire ({cfg.opening_repertoire_black})"
            except Exception:
                pass
        return res

    @staticmethod
    def _select_maia_weight_for_elo(
        target_elo: int,
        clock_sec: Optional[float] = None,
        randomize: bool = False,
    ) -> Optional[Path]:
        """Select closest Maia human-policy weight file available in weights/, accounting for time pressure."""
        eff_elo = _effective_elo_for_clock(target_elo, clock_sec)
        if eff_elo < 1350:
            order = ("maia-1100.pb.gz", "maia-1500.pb.gz", "maia-1900.pb.gz")
        elif eff_elo < 1750:
            if randomize and eff_elo < 1560 and random.random() < 0.25:
                order = ("maia-1100.pb.gz", "maia-1500.pb.gz", "maia-1900.pb.gz")
            else:
                order = ("maia-1500.pb.gz", "maia-1900.pb.gz", "maia-1100.pb.gz")
        else:
            if randomize and eff_elo < 2040 and random.random() < 0.22:
                order = ("maia-1500.pb.gz", "maia-1900.pb.gz", "maia-1100.pb.gz")
            else:
                order = ("maia-1900.pb.gz", "maia-1500.pb.gz", "maia-1100.pb.gz")
        for fname in order:
            p = WEIGHTS_DIR / fname
            if p.is_file():
                return p
        return None

    def _apply_maia_hybrid(
        self,
        board: chess.Board,
        res: EngineResult,
        cfg: AppConfig,
        target_elo: int,
        clock_sec: Optional[float] = None,
    ) -> EngineResult:
        """
        Blend genuine human move policy from Maia with Stockfish anti-disaster protection.
        """
        eff_elo = _effective_elo_for_clock(target_elo, clock_sec)
        if not cfg.maia_hybrid or not cfg.humanize_moves or eff_elo > 2600 or not DEFAULT_LC0_PATH.is_file():
            return res
        if _is_forced_short_mate(res.true_eval_mate, target_elo, clock_sec):
            return res
        w_path = self._select_maia_weight_for_elo(target_elo, clock_sec=clock_sec, randomize=True)
        if w_path is None:
            return res
        try:
            maia_mpv = min(4 if board.ply() >= 4 else 1, max(1, board.legal_moves.count()))
            maia_cfg = AppConfig(
                mode=EngineMode.LLM_LOCAL,
                lc0_weights=str(w_path),
                multipv=maia_mpv,
                stockfish_movetime_ms=120,
            )
            maia_res = self.llm._try_lc0(board, maia_cfg)
            if not maia_res or not maia_res.candidates:
                return res
            maia_cands = maia_res.candidates
            # Sample probabilistically across Maia's top human policy candidates by ELO & clock pressure
            if len(maia_cands) > 1 and board.ply() >= 4:
                if eff_elo < 1350:
                    tier_w = (0.24, 0.26, 0.26, 0.24)
                elif eff_elo < 1650:
                    tier_w = (0.34, 0.28, 0.22, 0.16)
                elif eff_elo < 2050:
                    tier_w = (0.48, 0.26, 0.16, 0.10)
                elif eff_elo < 2350:
                    tier_w = (0.68, 0.20, 0.08, 0.04)
                else:
                    tier_w = (0.76, 0.16, 0.06, 0.02)
                n_c = len(maia_cands)
                sampled = random.choices(maia_cands, weights=list(tier_w[:n_c]), k=1)[0]
                ordered_try = [sampled] + [c for c in maia_cands if c.uci != sampled.uci]
            else:
                ordered_try = list(maia_cands)

            tier = w_path.name.replace(".pb.gz", "")
            best_cp = res.true_eval_cp if res.true_eval_cp is not None else (res.candidates[0].eval_cp if res.candidates else 0)
            # Allow Maia's genuine human inaccuracies/errors while guarding disasters; keep 100% WR tight
            if cfg.target_winrate == 100:
                blunder_cap = 35 if best_cp < 180 else 65
            else:
                blunder_cap = max(55, min(335, int(round(55 + max(0, 2550 - eff_elo) * 0.18))))

            for cand_try in ordered_try:
                maia_uci = cand_try.uci
                in_sf = next((c for c in res.candidates if c.uci == maia_uci and c.eval_cp is not None), None)
                if in_sf is not None:
                    loss_cp = max(0, best_cp - in_sf.eval_cp)
                    if loss_cp <= blunder_cap and not (cfg.target_winrate == 100 and best_cp >= 0 and in_sf.eval_cp < -20):
                        res.selected_move = maia_uci
                        res.source_label = f"Humain {tier} + Garde SF"
                        return res
                    continue

                mv = chess.Move.from_uci(maia_uci)
                if mv in board.legal_moves and self.ref_sf.is_available():
                    after_b = board.copy(stack=False)
                    after_b.push(mv)
                    if after_b.is_checkmate():
                        res.selected_move = maia_uci
                        res.source_label = f"Humain {tier} + Garde SF"
                        return res
                    ecp, emate, _ = self.true_eval_only(after_b)
                    if ecp is not None or emate is not None:
                        our_after_cp = -(ecp if ecp is not None else (10000 if (emate or 0) > 0 else -10000))
                        loss = max(0, best_cp - our_after_cp)
                        opp_fast_mate = emate is not None and (emate > 0 if cfg.target_winrate == 100 else (0 < emate <= 2))
                        if not opp_fast_mate and loss <= blunder_cap and not (cfg.target_winrate == 100 and best_cp >= 0 and our_after_cp < -20):
                            san = board.san(mv)
                            res.selected_move = maia_uci
                            res.candidates.insert(0, MoveCandidate(maia_uci, san, our_after_cp, None, [maia_uci], tier))
                            res.candidates = res.candidates[: cfg.multipv]
                            res.source_label = f"Humain {tier} + Garde SF"
                            return res
        except Exception:
            pass
        return res

    def _guard_anti_blunder(
        self,
        board: chess.Board,
        res: EngineResult,
        cfg: AppConfig,
        target_elo: int,
        clock_sec: Optional[float] = None,
    ) -> EngineResult:
        """
        Block outright disasters (forced mate / free Queen) without snapping back to #1 GM play.
        """
        if not cfg.humanize_moves or target_elo >= 2800 or not res.selected_move or not res.true_best_uci:
            return res
        if res.selected_move == res.true_best_uci:
            return res
        eff_elo = _effective_elo_for_clock(target_elo, clock_sec)
        best_cp = res.true_eval_cp if res.true_eval_cp is not None else 0
        if cfg.target_winrate == 100:
            is_endgame = len(board.piece_map()) <= 10
            anti_cap = 35 if (best_cp < 150 or is_endgame) else 70
        else:
            anti_cap = (
                360 if eff_elo < 1350
                else (275 if eff_elo < 1750
                else (185 if eff_elo < 2150
                else (105 if eff_elo < 2350 else 65)))
            )
        try:
            mv = chess.Move.from_uci(res.selected_move)
            if mv not in board.legal_moves or not self.ref_sf.is_available():
                return res
            after_b = board.copy(stack=False)
            after_b.push(mv)
            if after_b.is_checkmate():
                return res
            ecp, emate, _ = self.true_eval_only(after_b)
            if ecp is None and emate is None:
                return res
            our_after = -(ecp if ecp is not None else (10000 if (emate or 0) > 0 else -10000))
            opp_fast_mate = emate is not None and (emate > 0 if cfg.target_winrate == 100 else (0 < emate <= 2))
            loss = max(0, best_cp - our_after)
            if not opp_fast_mate and loss < anti_cap:
                return res
            # Prefer a sound human suboptimal alternative before reverting to #1 true_best_uci
            fallback_uci = res.true_best_uci
            if not (cfg.target_winrate == 100 and best_cp < 80):
                non_best_safe: list[str] = []
                for c in res.candidates:
                    if c.uci == res.selected_move or c.eval_cp is None:
                        continue
                    c_loss = best_cp - c.eval_cp
                    if 15 <= c_loss < anti_cap:
                        non_best_safe.append(c.uci)
                if non_best_safe and eff_elo < 2100:
                    fallback_uci = random.choice(non_best_safe)
                else:
                    for c in res.candidates:
                        if c.uci == res.selected_move or c.eval_cp is None:
                            continue
                        if (best_cp - c.eval_cp) < anti_cap:
                            fallback_uci = c.uci
                            break
            res.selected_move = fallback_uci
            if "Garde" not in res.source_label:
                res.source_label = f"{res.source_label} · Anti-gaffe"
        except Exception:
            pass
        return res

    def _guard_anti_repetition(
        self,
        board: chess.Board,
        res: EngineResult,
        cfg: AppConfig,
    ) -> EngineResult:
        """Counter opponent draw loops/repetitions when we hold a winning or better position."""
        if not res.selected_move or len(board.move_stack) < 2 or board.halfmove_clock < 2:
            return res
        try:
            sel_mv = chess.Move.from_uci(res.selected_move)
            if sel_mv not in board.legal_moves:
                return res
            opp_looping = _is_opponent_repeating(board)
            sel_haz = _repetition_hazard(board, sel_mv)
            if sel_haz < 2 and not (opp_looping and sel_haz >= 1):
                return res

            scored: list[tuple[str, int, int, Optional[int]]] = []
            seen_uci: set[str] = set()
            for c in res.candidates:
                if not c.uci or c.uci in seen_uci or (c.eval_cp is None and c.mate is None):
                    continue
                mv = chess.Move.from_uci(c.uci)
                if mv in board.legal_moves:
                    seen_uci.add(c.uci)
                    cp = c.eval_cp if c.eval_cp is not None else (9900 if (c.mate or 0) > 0 else -9900)
                    scored.append((c.uci, _repetition_hazard(board, mv), cp, c.mate))

            if res.true_best_uci and res.true_best_uci not in seen_uci and (res.true_eval_cp is not None or res.true_eval_mate is not None):
                bm = chess.Move.from_uci(res.true_best_uci)
                if bm in board.legal_moves:
                    cp = res.true_eval_cp if res.true_eval_cp is not None else (9900 if (res.true_eval_mate or 0) > 0 else -9900)
                    scored.append((res.true_best_uci, _repetition_hazard(board, bm), cp, res.true_eval_mate))

            if not scored:
                return res
            clean = [it for it in scored if it[1] == 0]
            if not clean and sel_haz >= 2:
                clean = [it for it in scored if it[1] <= 1]
            if not clean:
                return res

            clean.sort(key=lambda it: (1 if (it[3] or 0) > 0 else 0, it[2]), reverse=True)
            best_uci, _, best_cp, best_mate = clean[0]
            sel_cp = next((it[2] for it in scored if it[0] == res.selected_move), res.true_eval_cp or 0)
            # For actual board repetitions (haz >= 2), refuse draws whenever >= +0.50 or forced mate exists;
            # for mere move-reversals (haz == 1) during opp looping, only redirect if alternative holds up within 45 cp.
            worth_switching = (best_cp >= 50 or (best_mate is not None and best_mate > 0)) and (
                sel_haz >= 2 or (best_mate is not None and best_mate > 0) or best_cp >= (sel_cp - 45)
            )
            if worth_switching:
                if best_uci != res.selected_move:
                    res.selected_move = best_uci
                    if "Anti-nulle" not in res.source_label:
                        res.source_label = f"{res.source_label} · Anti-nulle"
        except Exception:
            pass
        return res

    def _apply_human_error_rate(
        self,
        board: chess.Board,
        res: EngineResult,
        cfg: AppConfig,
        target_elo: int,
        clock_sec: Optional[float] = None,
        is_soft_game: bool = False,
    ) -> EngineResult:
        """
        Model realistic ELO-specific middlegame/endgame inaccuracies & tactical slips (ply >= 6)
        calibrated against empirical Chess.com CAPS/ACPL bands and target_winrate.
        """
        if not cfg.humanize_moves or board.ply() < 6 or not res.candidates:
            return res
        eff_elo = _effective_elo_for_clock(target_elo, clock_sec)
        if eff_elo >= 2650 or (res.true_eval_mate is not None and 1 <= res.true_eval_mate <= 6):
            return res
        best_cp = res.true_eval_cp if res.true_eval_cp is not None else (res.candidates[0].eval_cp or 0)
        if best_cp >= 60 and _is_opponent_repeating(board):
            return res
        if len(res.candidates) >= 2 and res.candidates[1].eval_cp is not None:
            if (best_cp - res.candidates[1].eval_cp) >= 420 and not (clock_sec is not None and clock_sec < 10.0):
                return res

        # Calibrated probability of errors vs micro-inaccuracies up to 2649 ELO (realistic 13-22 ACPL at 2400-2550)
        if eff_elo < 2350:
            err_p = max(0.02, min(0.32, (2350 - eff_elo) * (0.00024 if eff_elo < 1400 else 0.00018)))
            inacc_p = max(0.05, min(0.28, (2350 - eff_elo) * 0.00022))
        else:
            err_p = max(0.015, min(0.06, (2650 - eff_elo) * 0.00015))
            inacc_p = max(0.05, min(0.18, (2650 - eff_elo) * 0.00042))
        if cfg.target_winrate == 100 and not is_soft_game:
            err_p = 0.0
            inacc_p = inacc_p * 0.45 if best_cp >= 35 else 0.0
        elif is_soft_game:
            mult = 1.35 if cfg.target_winrate == 90 else (1.55 if cfg.target_winrate == 80 else 1.80)
            err_p = min(0.45, err_p * mult)
            inacc_p = min(0.35, inacc_p * mult)
        roll = random.random()
        if roll < err_p:
            lo, hi = (85, 330) if eff_elo < 1400 else ((55, 235) if eff_elo < 1750 else ((45, 145) if eff_elo < 2350 else (35, 80)))
        elif roll < err_p + inacc_p:
            lo, hi = (28, 90) if eff_elo < 1650 else ((20, 65) if eff_elo < 2350 else (15, 42))
        else:
            return res

        pool = [c for c in res.candidates if c.eval_cp is not None and lo <= (best_cp - c.eval_cp) <= hi]
        if not pool and roll < err_p:
            # Fallback to suboptimal candidates available when position has no steep drop
            pool = [c for c in res.candidates if c.eval_cp is not None and 25 <= (best_cp - c.eval_cp) <= hi]
        if best_cp >= 60 and len(board.move_stack) >= 2:
            pool = [c for c in pool if _repetition_hazard(board, chess.Move.from_uci(c.uci)) < 2]
        if not pool:
            return res
        if roll < err_p and eff_elo < 1400 and len(pool) > 1:
            # Bias 1200-tier errors slightly toward real 100..250 cp slips rather than micro-inaccuracies
            pw = [max(1.0, float(best_cp - c.eval_cp)) for c in pool]
            chosen = random.choices(pool, weights=pw, k=1)[0]
        else:
            chosen = random.choice(pool)
        res.selected_move = chosen.uci
        return res

    def _analyze_human_elo(
        self,
        board: chess.Board,
        cfg: AppConfig,
        target_elo: int,
        clock_sec: Optional[float] = None,
        my_eval_cp: Optional[int] = None,
        opp_acc: Optional[float] = None,
        opp_rating: Optional[int] = None,
        opp_moves_count: int = 0,
        our_turn: bool = True,
        my_rating: Optional[int] = None,
        game_roll: Optional[int] = None,
    ) -> EngineResult:
        if cfg.result_based_strength:
            # One strength limiter only: UCI_Elo/Skill Level. Do not layer Maia,
            # random slips, position-based Elo drops or clock penalties on it.
            out = self._attach_true_eval(
                board, self.sf.analyze(board, cfg, target_elo=target_elo, clock_sec=clock_sec),
                cfg, clock_sec=clock_sec,
            )
            out.effective_elo = target_elo
            return out
        opp_looping = _is_opponent_repeating(board)
        is_soft_game = (
            70 <= cfg.target_winrate <= 95
            and game_roll is not None
            and game_roll < (100 - cfg.target_winrate)
        )
        pre_elo = (
            compute_adaptive_base_elo(
                target_elo,
                my_cp=my_eval_cp,
                opp_acc=opp_acc,
                opp_rating=opp_rating,
                opp_moves_count=opp_moves_count,
                anti_draw=opp_looping,
                my_rating=my_rating,
                target_winrate=cfg.target_winrate,
                game_roll=game_roll,
                apply_rating_ceiling=not cfg.result_based_strength,
            )
            if (our_turn and cfg.humanize_moves)
            else target_elo
        )
        out = self._attach_true_eval(board, self.sf.analyze(board, cfg, target_elo=pre_elo, clock_sec=clock_sec), cfg, clock_sec=clock_sec)
        if our_turn and out.true_eval_cp is not None:
            cur_my_cp: Optional[int] = out.true_eval_cp
        elif not our_turn and out.true_eval_cp is not None:
            cur_my_cp = -out.true_eval_cp
        else:
            cur_my_cp = my_eval_cp
        cur_my_mate: Optional[int] = None
        if our_turn and out.true_eval_mate is not None and out.true_eval_mate > 0:
            cur_my_mate = out.true_eval_mate
        elif not our_turn and out.true_eval_mate is not None and out.true_eval_mate < 0:
            cur_my_mate = -out.true_eval_mate
        post_elo = (
            compute_adaptive_base_elo(
                target_elo,
                my_cp=cur_my_cp,
                opp_acc=opp_acc,
                opp_rating=opp_rating,
                opp_moves_count=opp_moves_count,
                my_mate=cur_my_mate,
                anti_draw=opp_looping,
                my_rating=my_rating,
                target_winrate=cfg.target_winrate,
                game_roll=game_roll,
                apply_rating_ceiling=not cfg.result_based_strength,
            )
            if (our_turn and cfg.humanize_moves)
            else target_elo
        )
        out = self._apply_maia_hybrid(board, out, cfg, post_elo, clock_sec=clock_sec)
        out = self._apply_human_error_rate(board, out, cfg, post_elo, clock_sec=clock_sec, is_soft_game=is_soft_game)
        out = self._guard_anti_blunder(board, out, cfg, post_elo, clock_sec=clock_sec)
        if our_turn and cfg.humanize_moves and _is_forced_short_mate(out.true_eval_mate, target_elo, clock_sec) and out.true_best_uci:
            try:
                if chess.Move.from_uci(out.true_best_uci) in board.legal_moves:
                    out.selected_move = out.true_best_uci
                    out.source_label = f"Mat forcé #{out.true_eval_mate} (SF)"
            except Exception:
                pass
        out.effective_elo = _effective_elo_for_clock(post_elo, clock_sec) if (our_turn and cfg.humanize_moves) else target_elo
        return out

    def analyze(
        self,
        board: chess.Board,
        cfg: AppConfig,
        clock_sec: Optional[float] = None,
        my_eval_cp: Optional[int] = None,
        opp_acc: Optional[float] = None,
        opp_rating: Optional[int] = None,
        opp_moves_count: int = 0,
        our_turn: bool = True,
        my_rating: Optional[int] = None,
        game_roll: Optional[int] = None,
    ) -> EngineResult:
        mode = cfg.mode
        opp_looping = _is_opponent_repeating(board)
        is_soft_game = (
            70 <= cfg.target_winrate <= 95
            and game_roll is not None
            and game_roll < (100 - cfg.target_winrate)
        )
        adapt_bucket = 0
        if our_turn and cfg.humanize_moves and not cfg.result_based_strength and mode in (EngineMode.ELO_1500, EngineMode.ELO_2000, EngineMode.ELO_CUSTOM):
            base_e = 1500 if mode == EngineMode.ELO_1500 else (2000 if mode == EngineMode.ELO_2000 else cfg.custom_elo)
            adapt_bucket = compute_adaptive_base_elo(
                base_e,
                my_cp=my_eval_cp,
                opp_acc=opp_acc,
                opp_rating=opp_rating,
                opp_moves_count=opp_moves_count,
                anti_draw=opp_looping,
                my_rating=my_rating,
                target_winrate=cfg.target_winrate,
                game_roll=game_roll,
                apply_rating_ceiling=not cfg.result_based_strength,
            ) // 50
        recent_tail = tuple(m.uci() for m in board.move_stack[-4:]) if board.move_stack else ()
        cache_key = (
            board.board_fen(),
            board.turn,
            board.castling_rights,
            board.ep_square,
            len(board.move_stack),
            recent_tail,
            1 if board.is_repetition(2) else 0,
            mode.value,
            cfg.custom_elo if mode == EngineMode.ELO_CUSTOM else 0,
            cfg.stockfish_depth,
            cfg.lc0_weights if mode == EngineMode.LLM_LOCAL else "",
            cfg.show_threats,
            cfg.maia_hybrid,
            cfg.stealth_preset,
            cfg.target_winrate,
            cfg.result_based_strength,
            is_soft_game,
            adapt_bucket,
            cfg.opening_repertoire_white if board.ply() == 0 else "",
            cfg.opening_repertoire_black if board.ply() == 1 else "",
        )
        if cache_key in self._analysis_cache:
            cached = self._analysis_cache[cache_key]
            self._analysis_cache.move_to_end(cache_key)
            return EngineResult(
                selected_move=cached.selected_move,
                candidates=list(cached.candidates),
                depth=cached.depth,
                nps=cached.nps,
                source_label=f"{cached.source_label} · cache" if "cache" not in cached.source_label else cached.source_label,
                elapsed_ms=0,
                true_eval_cp=cached.true_eval_cp,
                true_eval_mate=cached.true_eval_mate,
                true_best_uci=cached.true_best_uci,
                opp_threat_mate=cached.opp_threat_mate,
                opp_threat_uci=cached.opp_threat_uci,
                opp_threat_piece=cached.opp_threat_piece,
                opp_threat_gain_cp=cached.opp_threat_gain_cp,
                effective_elo=cached.effective_elo,
            )

        res: EngineResult
        if mode == EngineMode.STOCKFISH_API:
            try:
                res = self.api.analyze(board, cfg.stockfish_depth)
            except Exception:
                if self.sf.is_available():
                    res = self.sf.analyze(board, cfg, target_elo=None)
                else:
                    raise
            out = self._attach_true_eval(board, res, cfg)
        elif mode == EngineMode.STOCKFISH_MAX:
            if self.sf.is_available():
                res = self.sf.analyze(board, cfg, target_elo=None)
            elif cfg.use_api_fallback:
                res = self.api.analyze(board, cfg.stockfish_depth)
            else:
                raise RuntimeError("Stockfish local introuvable.")
            out = self._attach_true_eval(board, res, cfg)
        elif mode == EngineMode.ELO_1500:
            out = self._analyze_human_elo(
                board, cfg, 1500, clock_sec=clock_sec,
                my_eval_cp=my_eval_cp, opp_acc=opp_acc, opp_rating=opp_rating,
                opp_moves_count=opp_moves_count, our_turn=our_turn, my_rating=my_rating, game_roll=game_roll,
            )
        elif mode == EngineMode.ELO_2000:
            out = self._analyze_human_elo(
                board, cfg, 2000, clock_sec=clock_sec,
                my_eval_cp=my_eval_cp, opp_acc=opp_acc, opp_rating=opp_rating,
                opp_moves_count=opp_moves_count, our_turn=our_turn, my_rating=my_rating, game_roll=game_roll,
            )
        elif mode == EngineMode.ELO_CUSTOM:
            out = self._analyze_human_elo(
                board, cfg, cfg.custom_elo, clock_sec=clock_sec,
                my_eval_cp=my_eval_cp, opp_acc=opp_acc, opp_rating=opp_rating,
                opp_moves_count=opp_moves_count, our_turn=our_turn, my_rating=my_rating, game_roll=game_roll,
            )
        elif mode == EngineMode.LLM_LOCAL:
            out = self._attach_true_eval(board, self.llm.analyze(board, cfg), cfg)
        else:
            out = self._analyze_human_elo(
                board, cfg, 1500, clock_sec=clock_sec,
                my_eval_cp=my_eval_cp, opp_acc=opp_acc, opp_rating=opp_rating,
                opp_moves_count=opp_moves_count, our_turn=our_turn, my_rating=my_rating, game_roll=game_roll,
            )

        if board.ply() < 2 and mode != EngineMode.STOCKFISH_MAX:
            out = self._apply_repertoire_opening(board, out, cfg)
        elif our_turn and mode != EngineMode.STOCKFISH_MAX:
            out = self._guard_anti_repetition(board, out, cfg)

        self._analysis_cache[cache_key] = out
        if len(self._analysis_cache) > self._CACHE_MAX:
            self._analysis_cache.popitem(last=False)
        return out

    def true_eval_only(self, board: chess.Board) -> tuple[Optional[int], Optional[int], Optional[str]]:
        """Fast full-strength single-PV evaluation for backfilling & anti-blunder checks."""
        if not self.ref_sf.is_available() or not board.is_valid() or board.legal_moves.count() == 0:
            return None, None, None
        after_key = (board.board_fen(), board.turn, board.castling_rights, board.ep_square)
        if after_key in self._after_eval_cache:
            self._after_eval_cache.move_to_end(after_key)
            return self._after_eval_cache[after_key]
        try:
            ref_cfg = AppConfig(
                mode=EngineMode.STOCKFISH_MAX,
                stockfish_depth=14,
                stockfish_movetime_ms=115,
                threads=2,
                hash_mb=64,
                multipv=1,
                humanize_moves=False,
            )
            ref = self.ref_sf.analyze(board, ref_cfg, target_elo=None)
            if ref.candidates:
                c = ref.candidates[0]
                val = (c.eval_cp, c.mate, c.uci)
                self._after_eval_cache[after_key] = val
                if len(self._after_eval_cache) > 128:
                    self._after_eval_cache.popitem(last=False)
                return val
        except Exception:
            pass
        return None, None, None

    def warm_up(self, cfg: AppConfig) -> None:
        """Pre-start local engines in background to eliminate first-move startup delay."""
        try:
            if self.sf.is_available():
                self.sf._ensure_started(cfg, None)
            if self.ref_sf.is_available() and cfg.mode != EngineMode.STOCKFISH_MAX and not (cfg.result_based_strength and not cfg.show_threats):
                self.ref_sf._ensure_started(cfg, None)
            w_path = None
            if cfg.mode == EngineMode.LLM_LOCAL and cfg.lc0_weights and Path(cfg.lc0_weights).is_file():
                w_path = Path(cfg.lc0_weights)
            elif cfg.maia_hybrid and not cfg.result_based_strength and cfg.mode in (EngineMode.ELO_1500, EngineMode.ELO_2000, EngineMode.ELO_CUSTOM):
                elo = 1500 if cfg.mode == EngineMode.ELO_1500 else (2000 if cfg.mode == EngineMode.ELO_2000 else cfg.custom_elo)
                w_path = self._select_maia_weight_for_elo(elo)
            if DEFAULT_LC0_PATH.is_file() and w_path is not None:
                self.llm._try_lc0(chess.Board(), AppConfig(mode=EngineMode.LLM_LOCAL, lc0_weights=str(w_path)))
        except Exception:
            pass

    def get_active_pids(self) -> list[int]:
        """Return active Stockfish child PIDs owned by this engine service."""
        out: list[int] = []
        for mgr in (self.sf, self.ref_sf):
            pid = getattr(mgr, "_pid", None) or _extract_engine_pid(getattr(mgr, "_engine", None))
            if pid and _is_pid_alive(int(pid)):
                out.append(int(pid))
        return out

    def apply_live_gaming_mode(
        self,
        gaming_mode: bool,
        normal_threads: int = 2,
        base_threads: Optional[int] = None,
    ) -> list[int]:
        """Apply live CPU affinity, priority, and Stockfish Threads for Gaming Mode without stopping games."""
        eff_normal = normal_threads if base_threads is None else base_threads
        applied: list[int] = []
        for mgr in (self.sf, self.ref_sf):
            eng = getattr(mgr, "_engine", None)
            pid = getattr(mgr, "_pid", None) or _extract_engine_pid(eng)
            if eng is not None:
                try:
                    eng.configure({"Threads": 1 if gaming_mode else max(1, int(eff_normal or 2))})
                except Exception:
                    pass
            if pid and _is_pid_alive(int(pid)):
                apply_process_cpu_profile(int(pid), gaming_mode=bool(gaming_mode))
                applied.append(int(pid))
        return applied

    def close(self) -> None:
        self.sf.close()
        self.ref_sf.close()
        self.llm.close()
