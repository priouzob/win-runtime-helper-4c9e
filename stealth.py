# Chess Assistant Pro - stealth.py
from __future__ import annotations

import ctypes
import math
import random
import time
from dataclasses import dataclass
from typing import Optional

import chess

# Win32 SendInput constants for OS-level mouse movement (no DOM MouseEvent injection)
INPUT_MOUSE = 0
MOUSEEVENTF_MOVE = 0x0001
MOUSEEVENTF_LEFTDOWN = 0x0002
MOUSEEVENTF_LEFTUP = 0x0004
MOUSEEVENTF_ABSOLUTE = 0x8000


class _MOUSEINPUT(ctypes.Structure):
    _fields_ = [
        ("dx", ctypes.c_long),
        ("dy", ctypes.c_long),
        ("mouseData", ctypes.c_ulong),
        ("dwFlags", ctypes.c_ulong),
        ("time", ctypes.c_ulong),
        ("dwExtraInfo", ctypes.POINTER(ctypes.c_ulong)),
    ]


class _INPUT_UNION(ctypes.Union):
    _fields_ = [("mi", _MOUSEINPUT)]


class _INPUT(ctypes.Structure):
    _fields_ = [("type", ctypes.c_ulong), ("union", _INPUT_UNION)]


@dataclass
class TimingRecommendation:
    delay_sec: float
    reason: str
    complexity_score: float


STEALTH_PRESETS: dict[str, tuple[float, float]] = {
    # (time_multiplier, softmax_temp_multiplier)
    "ultra_discret": (1.38, 1.30),
    "balanced": (1.0, 1.0),
    "rapide": (0.52, 0.85),
}


def compute_human_delay(
    board: chess.Board,
    eval_gap_cp: int = 50,
    adaptive: bool = True,
    remaining_sec: Optional[float] = None,
    preset: str = "balanced",
    opponent_surprise: bool = False,
    recent_delays: Optional[list[float]] = None,
    time_control_cat: str = "",
    opp_remaining_sec: Optional[float] = None,
) -> TimingRecommendation:
    """
    Estimate a realistic human think time based on time-control category (bullet/blitz/rapid),
    clock budget & opponent clock comparison, position complexity, surprise, and cadence entropy.
    Prevents flagging while preserving believable differences between Bullet, Blitz, and Rapid.
    """
    if not adaptive:
        return TimingRecommendation(delay_sec=0.0, reason="Immédiat", complexity_score=0.0)

    time_mult, _ = STEALTH_PRESETS.get(preset, (1.0, 1.0))

    # Infer cadence category if caller didn't explicitly provide it
    cat = (time_control_cat or "").strip().lower()
    if cat not in ("bullet", "blitz", "rapid"):
        ref_clk = max(remaining_sec or 0.0, opp_remaining_sec or 0.0)
        if ref_clk > 0.0:
            cat = "bullet" if ref_clk <= 140.0 else ("blitz" if ref_clk <= 420.0 else "rapid")
        else:
            cat = "rapid"

    cat_cfg = {
        # (speed_scale, opening_cap, recapture_cap, std_max, est_game_moves)
        "bullet": (0.34, 0.65, 0.48, 2.10, 38),
        "blitz": (0.76, 1.35, 0.95, 9.80, 42),
        "rapid": (1.15, 2.80, 1.75, 16.50, 46),
    }[cat]
    cat_scale, open_cap, recap_cap, std_cap, est_moves = cat_cfg

    if remaining_sec is not None:
        if remaining_sec <= 4.0:
            delay = random.uniform(0.05, 0.13)
            return TimingRecommendation(round(delay, 2), "Zeitnot critique (< 4s)", 0.98)
        if remaining_sec <= 10.0:
            delay = random.uniform(0.12, 0.30)
            return TimingRecommendation(round(delay, 2), "Zeitnot (< 10s)", 0.95)

    legal_count = board.legal_moves.count()
    if legal_count <= 1:
        delay = random.uniform(0.10, 0.32 if cat == "bullet" else 0.45)
        return TimingRecommendation(round(delay, 2), "Coup forcé (1 légal)", 0.05)

    # Detect obvious recapture on the last destination square
    is_recapture = False
    if board.move_stack:
        last_move = board.peek()
        for mv in board.legal_moves:
            if mv.to_square == last_move.to_square and board.is_capture(mv):
                is_recapture = True
                break

    ply = board.ply()
    piece_cnt = len(board.piece_map())
    eff_mult = time_mult * cat_scale
    if ply <= 1:
        delay = random.uniform(0.14, 0.42 if cat == "bullet" else (0.72 if cat == "blitz" else 1.15))
        return TimingRecommendation(round(delay, 2), "Premier coup rapide", 0.1)
    if ply < 8 and not opponent_surprise:
        # Book / familiar setup moves should come out noticeably quicker than middlegame calculates
        delay = random.lognormvariate(math.log(max(0.10, 0.36 * eff_mult)), 0.55)
        delay = max(0.08 if cat != "rapid" else 0.18, min(delay, open_cap * time_mult))
        label, comp = "Ouverture", 0.2
    elif is_recapture and eval_gap_cp > 110:
        delay = random.lognormvariate(math.log(max(0.09, 0.30 * eff_mult)), 0.50)
        delay = max(0.08 if cat != "rapid" else 0.15, min(delay, recap_cap * time_mult))
        label, comp = "Reprise évidente", 0.25
    elif piece_cnt <= 10 and eval_gap_cp > 170:
        delay = random.lognormvariate(math.log(max(0.11, 0.42 * eff_mult)), 0.48)
        delay = max(0.10 if cat != "rapid" else 0.20, min(delay, max(recap_cap, 0.9) * time_mult))
        label, comp = "Finale claire", 0.3
    else:
        captures = sum(1 for m in board.legal_moves if board.is_capture(m))
        complexity = min(1.0, (legal_count / 45.0) * 0.5 + (captures / 8.0) * 0.3)
        if eval_gap_cp < 35:
            complexity = min(1.0, complexity + 0.26)
        elif eval_gap_cp > 260:
            # Forced or dominant conversion lines can be played more intuitively
            complexity = max(0.10, complexity - 0.15)
        if board.is_check():
            complexity = min(1.0, complexity + 0.14)

        has_healthy_clock = (remaining_sec is None) or (
            remaining_sec >= (28.0 if cat == "bullet" else (55.0 if cat == "blitz" else 130.0))
        )
        # Skewed human think distribution: mix quick intuitive moves with genuine deeper pauses on sharp turns
        if eval_gap_cp >= 220 and not opponent_surprise and random.random() < 0.42:
            delay = random.uniform(0.18, 0.85) * time_mult
            label = "Coup naturel"
        elif has_healthy_clock and (complexity >= 0.55 or opponent_surprise) and random.random() < (0.34 if opponent_surprise else 0.24):
            deep_lo, deep_hi = (1.1, 2.0) if cat == "bullet" else ((3.4, 8.6) if cat == "blitz" else (5.0, 14.5))
            delay = random.uniform(deep_lo, deep_hi) * time_mult
            label = "Réflexion critique"
        else:
            base_mean = (0.78 + complexity * 3.15) * eff_mult
            if opponent_surprise:
                base_mean += random.uniform(0.55, 1.85) * eff_mult
            delay = random.lognormvariate(math.log(max(0.16, base_mean)), 0.58)
            label = "Position critique" if (complexity > 0.65 or opponent_surprise) else "Jeu standard"
        delay = max(0.10 if cat != "rapid" else 0.22, min(delay, std_cap * time_mult))
        comp = complexity

    # Adjust subtly for clock race vs opponent (speed up when trailing on time!)
    if remaining_sec is not None and opp_remaining_sec is not None:
        clk_diff = remaining_sec - opp_remaining_sec
        if clk_diff <= -15.0:
            delay *= 0.66 if cat != "rapid" else 0.78
            if label == "Jeu standard":
                label = "Rattrapage pendule"
        elif clk_diff >= 25.0 and remaining_sec > 75.0:
            delay *= 1.12

    # Cadence de-correlation: nudge if almost identical to the last delay
    if recent_delays:
        last_d = recent_delays[-1]
        if abs(delay - last_d) < (0.16 if cat == "bullet" else 0.30):
            step = random.uniform(0.18, 0.45) if cat == "bullet" else random.uniform(0.35, 1.15)
            delay = max(0.08, delay + random.choice((-1.0, 1.0)) * step)

    # Anti-flagging budget guard: allow healthy natural variance when clock > 55s,
    # tighten smoothly below 45s so blitz games never scramble into 0.1s timeouts.
    if remaining_sec is not None:
        moves_left = max(18, est_moves - (ply // 2))
        if remaining_sec < 12.0:
            cap = random.uniform(0.06, min(0.22, max(0.08, remaining_sec * 0.020)))
            delay = min(delay, cap)
            label = "Pression temps (< 12s)"
        elif remaining_sec < 25.0:
            cap = random.uniform(0.12, min(0.42, max(0.16, remaining_sec * 0.022)))
            delay = min(delay, cap)
            label = "Pression temps (< 25s)"
        elif remaining_sec < 48.0:
            cap = max(0.25, remaining_sec * 0.032)
            delay = min(delay, cap)
            if cat != "bullet":
                label = "Cadence serrée"
        else:
            # Cap single-move spikes dynamically without flattening every healthy-clock move to ~2.7s
            spike_cap = max(std_cap * 0.55, (remaining_sec / moves_left) * 1.65)
            delay = min(delay, min(std_cap * time_mult, spike_cap))

    return TimingRecommendation(round(max(0.05, delay), 2), label, comp)


def pick_humanized_move(
    candidates: list[tuple[chess.Move, int]],
    target_elo: int,
    humanize: bool = True,
    temp_mult: float = 1.0,
    ply: int = 99,
    remaining_sec: Optional[float] = None,
) -> chess.Move:
    """
    Select a move from [(move, eval_cp), ...] using Elo-calibrated softmax sampling.
    Models realistic clock-pressure drift and missed mid-sized tactics while
    keeping opening plies (ply < 4) locked to the selected repertoire.
    """
    if not candidates:
        raise ValueError("No candidate moves provided")
    if not humanize or target_elo >= 2800 or len(candidates) == 1 or ply < 4:
        return candidates[0][0]

    # Model realistic bullet/blitz time pressure on calculation quality
    clock_penalty = 0
    if remaining_sec is not None:
        if remaining_sec < 12.0:
            clock_penalty = 240
        elif remaining_sec < 28.0:
            clock_penalty = 135
        elif remaining_sec < 65.0:
            clock_penalty = 55
    eff_elo = max(750, target_elo - clock_penalty)

    best_cp = candidates[0][1]
    if best_cp >= 9600:
        # Always convert short forced mates (#1..#4) cleanly instead of dragging them into draws/timeouts
        return candidates[0][0]
    if eff_elo < 1450:
        temp_scale = 0.135
    elif eff_elo < 1850:
        temp_scale = 0.082
    elif eff_elo < 2350:
        temp_scale = 0.030
    else:
        temp_scale = 0.045
    temp = max(18.0, (2850 - eff_elo) * temp_scale * temp_mult)
    # Continuous ceiling calibrated to real human CAPS/ACPL ranges (guards true disasters while allowing errors)
    max_loss = max(45, min(320, int(round(48 + max(0, 2550 - eff_elo) * 0.17))))

    # Only lock trivial free-piece / mate tactics deterministically; allow human misses on mid-sized tactics
    already_crushing = best_cp >= 320 and candidates[1][1] >= 180 and best_cp < 9000
    if len(candidates) >= 2 and not already_crushing:
        gap = best_cp - candidates[1][1]
        if gap >= 420:
            return candidates[0][0]
        gap_thresh = 250 if eff_elo < 1450 else 220
        if gap >= gap_thresh:
            miss_prob = max(0.0, min(0.28, (2250 - eff_elo) * 0.00025))
            if clock_penalty >= 135:
                miss_prob = min(0.36, miss_prob + 0.08)
            if random.random() >= miss_prob:
                return candidates[0][0]

    weights = []
    slip_pool = []
    min_slip = 20 if eff_elo < 1450 else (28 if eff_elo < 1850 else (20 if eff_elo < 2350 else 15))
    for mv, cp in candidates:
        loss = max(0, best_cp - cp)
        if loss > max_loss:
            weights.append(0.0)
        else:
            weights.append(math.exp(-loss / temp))
            if min_slip <= loss <= max_loss:
                slip_pool.append((mv, loss))

    # Realistic ELO inaccuracy/error rate calibrated up to 2620 ELO (prevents 7-ACPL bot play at 2400-2550)
    if eff_elo < 2620 and slip_pool:
        if eff_elo < 2350:
            slip_slope = 0.00056 if eff_elo < 1850 else 0.00038
            slip_prob = max(0.04, min(0.76, (2400 - eff_elo) * slip_slope))
            target_center = min(195, max(32, (2400 - eff_elo) * 0.145))
        else:
            slip_prob = max(0.05, min(0.20, (2650 - eff_elo) * 0.00055))
            target_center = min(42, max(20, (2650 - eff_elo) * 0.12))
        if random.random() < slip_prob:
            slip_w = [max(0.22, 1.0 - abs(l - target_center) / 190.0) for _, l in slip_pool]
            return random.choices([m for m, _ in slip_pool], weights=slip_w, k=1)[0]

    total = sum(weights)
    if total <= 0:
        return candidates[0][0]
    probs = [w / total for w in weights]
    return random.choices([c[0] for c in candidates], weights=probs, k=1)[0]


def _get_screen_metrics() -> tuple[int, int]:
    user32 = ctypes.windll.user32
    return user32.GetSystemMetrics(0), user32.GetSystemMetrics(1)


def _send_mouse_abs(x: float, y: float, flags: int) -> None:
    sw, sh = _get_screen_metrics()
    nx = int(max(0, min(65535, (x / max(1, sw - 1)) * 65535)))
    ny = int(max(0, min(65535, (y / max(1, sh - 1)) * 65535)))
    inp = _INPUT(
        type=INPUT_MOUSE,
        union=_INPUT_UNION(
            mi=_MOUSEINPUT(
                dx=nx,
                dy=ny,
                mouseData=0,
                dwFlags=MOUSEEVENTF_ABSOLUTE | flags,
                time=0,
                dwExtraInfo=None,
            )
        ),
    )
    ctypes.windll.user32.SendInput(1, ctypes.byref(inp), ctypes.sizeof(_INPUT))


def _get_cursor_pos() -> tuple[int, int]:
    class POINT(ctypes.Structure):
        _fields_ = [("x", ctypes.c_long), ("y", ctypes.c_long)]

    pt = POINT()
    ctypes.windll.user32.GetCursorPos(ctypes.byref(pt))
    return pt.x, pt.y


def _cubic_bezier(p0: tuple[float, float], p1: tuple[float, float], p2: tuple[float, float], p3: tuple[float, float], t: float) -> tuple[float, float]:
    u = 1.0 - t
    x = u**3 * p0[0] + 3 * u**2 * t * p1[0] + 3 * u * t**2 * p2[0] + t**3 * p3[0]
    y = u**3 * p0[1] + 3 * u**2 * t * p1[1] + 3 * u * t**2 * p2[1] + t**3 * p3[1]
    return x, y


def _gauss_offset(jitter_px: int) -> float:
    return max(-float(jitter_px), min(float(jitter_px), random.gauss(0.0, max(1.0, jitter_px * 0.45))))


def human_move_mouse(
    src_xy: tuple[float, float],
    dst_xy: tuple[float, float],
    jitter_px: int = 8,
    drag_ratio: float = 0.25,
) -> None:
    """
    Execute a human-like move via OS SendInput along a cubic Bezier curve,
    mixing click-click and drag-drop gestures with Gaussian square offsets.
    """
    sx = src_xy[0] + _gauss_offset(jitter_px)
    sy = src_xy[1] + _gauss_offset(jitter_px)
    dx = dst_xy[0] + _gauss_offset(jitter_px)
    dy = dst_xy[1] + _gauss_offset(jitter_px)

    def glide_to(target_x: float, target_y: float, duration: float) -> None:
        cx, cy = _get_cursor_pos()
        dist = math.hypot(target_x - cx, target_y - cy)
        spread = max(14.0, min(95.0, dist * random.uniform(0.18, 0.30)))
        c1 = (
            cx + (target_x - cx) * random.uniform(0.24, 0.38) + random.uniform(-spread, spread),
            cy + (target_y - cy) * random.uniform(0.24, 0.38) + random.uniform(-spread, spread),
        )
        c2 = (
            cx + (target_x - cx) * random.uniform(0.62, 0.78) + random.uniform(-spread, spread),
            cy + (target_y - cy) * random.uniform(0.62, 0.78) + random.uniform(-spread, spread),
        )
        steps = max(15, int(duration * random.randint(82, 105)))
        for i in range(1, steps + 1):
            raw_t = i / steps
            t = raw_t * raw_t * (3.0 - 2.0 * raw_t)
            px, py = _cubic_bezier((cx, cy), c1, c2, (target_x, target_y), t)
            if 0.1 < raw_t < 0.9:
                px += random.gauss(0, 0.65)
                py += random.gauss(0, 0.65)
            _send_mouse_abs(px, py, MOUSEEVENTF_MOVE)
            time.sleep((duration / steps) * random.uniform(0.85, 1.15))

    use_drag = random.random() < drag_ratio
    glide_to(sx, sy, random.uniform(0.13, 0.27))
    time.sleep(random.uniform(0.025, 0.07))
    _send_mouse_abs(sx, sy, MOUSEEVENTF_LEFTDOWN)

    if use_drag:
        time.sleep(random.uniform(0.04, 0.09))
        glide_to(dx, dy, random.uniform(0.18, 0.34))
        time.sleep(random.uniform(0.025, 0.065))
        _send_mouse_abs(dx, dy, MOUSEEVENTF_LEFTUP)
    else:
        time.sleep(random.uniform(0.04, 0.085))
        _send_mouse_abs(sx, sy, MOUSEEVENTF_LEFTUP)
        time.sleep(random.uniform(0.06, 0.16))
        glide_to(dx, dy, random.uniform(0.15, 0.31))
        time.sleep(random.uniform(0.025, 0.07))
        _send_mouse_abs(dx, dy, MOUSEEVENTF_LEFTDOWN)
        time.sleep(random.uniform(0.035, 0.085))
        _send_mouse_abs(dx, dy, MOUSEEVENTF_LEFTUP)


def human_click_xy(xy: tuple[float, float], jitter_px: int = 4) -> None:
    """Click cleanly near target coordinates (used for promotion picker when needed)."""
    tx = xy[0] + _gauss_offset(jitter_px)
    ty = xy[1] + _gauss_offset(jitter_px)
    _send_mouse_abs(tx, ty, MOUSEEVENTF_MOVE)
    time.sleep(random.uniform(0.03, 0.07))
    _send_mouse_abs(tx, ty, MOUSEEVENTF_LEFTDOWN)
    time.sleep(random.uniform(0.035, 0.08))
    _send_mouse_abs(tx, ty, MOUSEEVENTF_LEFTUP)
