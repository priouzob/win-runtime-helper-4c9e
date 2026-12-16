# Chess Assistant Pro - overlay.py
from __future__ import annotations

import ctypes
import math
from typing import Optional

import chess
from PySide6.QtCore import QPointF, QRectF, Qt
from PySide6.QtGui import QBrush, QColor, QFont, QPainter, QPen, QPolygonF
from PySide6.QtWidgets import QWidget

from board_reader import BoardSnapshot
from engines import EngineResult

GWL_EXSTYLE = -20
WS_EX_LAYERED = 0x00080000
WS_EX_TRANSPARENT = 0x00000020
WS_EX_NOACTIVATE = 0x08000000
WDA_NONE = 0x00000000
WDA_EXCLUDEFROMCAPTURE = 0x00000011


class BoardOverlay(QWidget):
    """
    Click-through, non-activating transparent overlay aligned over Chess.com's board.
    Zero DOM injection and never steals focus from the browser window.
    """

    def __init__(self) -> None:
        super().__init__()
        self.setWindowFlags(
            Qt.WindowType.FramelessWindowHint
            | Qt.WindowType.WindowStaysOnTopHint
            | Qt.WindowType.Tool
            | Qt.WindowType.WindowTransparentForInput
            | Qt.WindowType.WindowDoesNotAcceptFocus
        )
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)
        self.setAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating, True)

        self._snapshot: Optional[BoardSnapshot] = None
        self._result: Optional[EngineResult] = None
        self._our_turn: bool = True
        self._opacity: float = 0.90
        self._show_threats: bool = True
        self._exclude_capture: bool = True
        self._preview_uci: str = ""
        self._apply_win32_exstyle()

    _GUTTER = 28.0
    _PROMO_FR = {"q": "D", "r": "T", "b": "F", "n": "C"}

    def set_capture_excluded(self, excluded: bool) -> None:
        self._exclude_capture = bool(excluded)
        try:
            hwnd = int(self.winId())
            flag = WDA_EXCLUDEFROMCAPTURE if self._exclude_capture else WDA_NONE
            ctypes.windll.user32.SetWindowDisplayAffinity(hwnd, flag)
        except Exception:
            pass

    def set_preview_move(self, uci: str) -> None:
        self._preview_uci = (uci or "").strip()
        if self.isVisible():
            self.update()

    def _apply_win32_exstyle(self) -> None:
        try:
            hwnd = int(self.winId())
            user32 = ctypes.windll.user32
            style = user32.GetWindowLongW(hwnd, GWL_EXSTYLE)
            user32.SetWindowLongW(
                hwnd,
                GWL_EXSTYLE,
                style | WS_EX_LAYERED | WS_EX_TRANSPARENT | WS_EX_NOACTIVATE,
            )
            flag = WDA_EXCLUDEFROMCAPTURE if self._exclude_capture else WDA_NONE
            user32.SetWindowDisplayAffinity(hwnd, flag)
        except Exception:
            pass

    def update_overlay(
        self,
        snapshot: Optional[BoardSnapshot],
        result: Optional[EngineResult],
        enabled: bool,
        our_turn: bool = True,
        opacity: float = 0.90,
        show_threats: bool = True,
    ) -> None:
        if not enabled or snapshot is None or result is None:
            self.hide()
            return

        self._snapshot = snapshot
        self._result = result
        self._our_turn = our_turn
        self._opacity = max(0.35, min(1.0, float(opacity)))
        self._show_threats = bool(show_threats)
        x, y, w, h = snapshot.screen_rect
        g = int(self._GUTTER)
        self.setGeometry(int(x) - g, int(y), int(w) + g, int(h))
        if not self.isVisible():
            self.show()
            self._apply_win32_exstyle()
        try:
            hwnd = int(self.winId())
            # HWND_TOPMOST = -1; SWP_NOSIZE|SWP_NOMOVE|SWP_NOACTIVATE = 0x0013
            ctypes.windll.user32.SetWindowPos(hwnd, -1, 0, 0, 0, 0, 0x0013)
        except Exception:
            pass
        self.update()

    def _square_local_center(self, sq_name: str) -> Optional[QPointF]:
        if self._snapshot is None or len(sq_name) < 2:
            return None
        sq = chess.parse_square(sq_name[:2])
        file_idx = chess.square_file(sq)
        rank_idx = chess.square_rank(sq)
        _, _, w, h = self._snapshot.screen_rect
        sq_w = w / 8.0
        sq_h = h / 8.0
        col = (7 - file_idx) if self._snapshot.flipped else file_idx
        row = rank_idx if self._snapshot.flipped else (7 - rank_idx)
        return QPointF(self._GUTTER + (col + 0.5) * sq_w, (row + 0.5) * sq_h)

    def _draw_arrow(
        self,
        painter: QPainter,
        p1: QPointF,
        p2: QPointF,
        color: QColor,
        width: float,
        dashed: bool = False,
        outline: bool = True,
    ) -> None:
        dx = p2.x() - p1.x()
        dy = p2.y() - p1.y()
        dist = math.hypot(dx, dy)
        if dist < 5.0:
            return
        ux, uy = dx / dist, dy / dist
        head_len = min(26.0, max(14.0, width * 2.4))
        head_w = head_len * 0.75

        end_line = QPointF(p2.x() - ux * (head_len * 0.65), p2.y() - uy * (head_len * 0.65))
        style = Qt.PenStyle.DashLine if dashed else Qt.PenStyle.SolidLine
        perp_x, perp_y = -uy, ux
        tip = p2
        left = QPointF(p2.x() - ux * head_len + perp_x * head_w, p2.y() - uy * head_len + perp_y * head_w)
        right = QPointF(p2.x() - ux * head_len - perp_x * head_w, p2.y() - uy * head_len - perp_y * head_w)

        if outline:
            shadow = QColor(10, 14, 20, min(170, int(color.alpha() * 0.65)))
            painter.setPen(QPen(shadow, width + 3.0, style, Qt.PenCapStyle.RoundCap))
            painter.drawLine(p1, end_line)
            o_hl = head_len + 2.5
            o_hw = head_w + 2.0
            o_tip = QPointF(p2.x() + ux * 1.5, p2.y() + uy * 1.5)
            o_left = QPointF(p2.x() - ux * o_hl + perp_x * o_hw, p2.y() - uy * o_hl + perp_y * o_hw)
            o_right = QPointF(p2.x() - ux * o_hl - perp_x * o_hw, p2.y() - uy * o_hl - perp_y * o_hw)
            painter.setPen(Qt.PenStyle.NoPen)
            painter.setBrush(QBrush(shadow))
            painter.drawPolygon(QPolygonF([o_tip, o_left, o_right]))

        pen = QPen(color, width, style, Qt.PenCapStyle.RoundCap)
        painter.setPen(pen)
        painter.drawLine(p1, end_line)

        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(QBrush(color))
        painter.drawPolygon(QPolygonF([tip, left, right]))

    def paintEvent(self, event) -> None:
        if self._snapshot is None or self._result is None:
            return

        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        painter.setOpacity(self._opacity)

        _, _, w, h = self._snapshot.screen_rect
        sq_w = w / 8.0

        # Draw eval bar + compact numeric pill using objective full-strength eval when available
        if self._result.candidates:
            top = self._result.candidates[0]
            cp = self._result.true_eval_cp if self._result.true_eval_cp is not None else (top.eval_cp if top.eval_cp is not None else 0)
            mate_w = self._result.true_eval_mate if self._result.true_eval_mate is not None else top.mate
            if self._snapshot.turn == chess.BLACK:
                cp = -cp
                if mate_w is not None:
                    mate_w = -mate_w
            ratio = 0.5 + max(-0.45, min(0.45, cp / 1600.0))
            bar_x, bar_w = 8.0, 10.0
            painter.fillRect(QRectF(bar_x, 0, bar_w, h), QColor(30, 30, 35, 200))
            white_h = h * ratio
            painter.fillRect(QRectF(bar_x, h - white_h, bar_w, white_h), QColor(235, 235, 240, 220))
            if mate_w is not None:
                ev_txt = f"M{abs(mate_w)}"
            else:
                pawns = cp / 100.0
                ev_txt = f"{pawns:+.1f}" if abs(pawns) < 10.0 else f"{pawns:+.0f}"
            white_ahead = (mate_w > 0) if mate_w is not None else (cp >= 0)
            my_white = self._snapshot.my_color_hint != chess.BLACK if self._snapshot.my_color_hint is not None else (not self._snapshot.flipped)
            ev_at_top = white_ahead != my_white
            ey = 3.0 if ev_at_top else max(3.0, h - 18.0)
            ev_rect = QRectF(1.0, ey, self._GUTTER - 3.0, 15.0)
            painter.setPen(QPen(QColor(255, 255, 255, 55), 1.0))
            painter.setBrush(QBrush(QColor(225, 228, 235, 230) if white_ahead else QColor(24, 28, 36, 235)))
            painter.drawRoundedRect(ev_rect, 4.0, 4.0)
            painter.setPen(QColor(15, 20, 28) if white_ahead else QColor(240, 246, 252))
            painter.setFont(QFont("Segoe UI", 7, QFont.Weight.Bold))
            painter.drawText(ev_rect, Qt.AlignmentFlag.AlignCenter, ev_txt)

        palette = [
            QColor(0, 230, 118, 215),   # Primary selected move: vivid green
            QColor(0, 188, 212, 145),   # #2 sound alternative: cyan
            QColor(255, 193, 7, 130),   # #3 sound alternative: amber
        ]

        sel = self._result.selected_move

        if not self._our_turn:
            # Opponent's turn: draw up to 3 distinct dashed violet/indigo/lavender arrows
            opp_palette = [
                QColor(175, 135, 255, 195),  # #1 opponent prediction: bright violet
                QColor(115, 165, 255, 145),  # #2 opponent prediction: periwinkle blue
                QColor(210, 150, 255, 120),  # #3 opponent prediction: soft lavender
            ]
            cands = self._result.candidates[:3]
            if not cands and self._result.true_best_uci:
                pred = self._result.true_best_uci
                p1 = self._square_local_center(pred[:2])
                p2 = self._square_local_center(pred[2:4])
                if p1 and p2:
                    self._draw_arrow(painter, p1, p2, opp_palette[0], max(5.0, sq_w * 0.13), dashed=True)
                return

            for idx in reversed(range(len(cands))):
                uci = cands[idx].uci
                if len(uci) < 4:
                    continue
                p1 = self._square_local_center(uci[:2])
                p2 = self._square_local_center(uci[2:4])
                if p1 and p2:
                    w = max(4.5, sq_w * (0.14 if idx == 0 else 0.095))
                    self._draw_arrow(painter, p1, p2, opp_palette[idx], w, dashed=True)
            return

        # Check if selected move is mate-in-1 or forced mate
        sel_mate: Optional[int] = None
        for cand in self._result.candidates:
            if cand.uci == sel and cand.mate is not None and cand.mate > 0:
                sel_mate = cand.mate
                break
        if sel_mate is None and self._result.true_best_uci == sel and self._result.true_eval_mate is not None and self._result.true_eval_mate > 0:
            sel_mate = self._result.true_eval_mate

        is_mate_1 = sel_mate == 1
        is_forced_mate = sel_mate is not None and sel_mate > 0

        # Highlight primary selected move squares (gold for mate-in-1, emerald otherwise)
        if len(sel) >= 4:
            c_src = self._square_local_center(sel[:2])
            c_dst = self._square_local_center(sel[2:4])
            hl_color = QColor(255, 200, 45, 72) if is_mate_1 else QColor(0, 230, 118, 45)
            if c_src and c_dst:
                for pt in (c_src, c_dst):
                    rect = QRectF(pt.x() - sq_w * 0.48, pt.y() - sq_w * 0.48, sq_w * 0.96, sq_w * 0.96)
                    painter.fillRect(rect, hl_color)

        # Only draw secondary arrows (#2/#3) if they don't blunder (> 60 cp loss vs #1)
        top_cp = self._result.candidates[0].eval_cp if self._result.candidates else None
        alt_draws = []
        color_slot = 1
        for cand in self._result.candidates:
            if cand.uci == sel or len(cand.uci) < 4:
                continue
            if top_cp is not None and cand.eval_cp is not None and (top_cp - cand.eval_cp) > 60:
                continue
            if color_slot <= 2:
                alt_draws.append((cand.uci, palette[color_slot], max(5.0, sq_w * 0.10)))
                color_slot += 1

        for uci, col, width in reversed(alt_draws):
            p1 = self._square_local_center(uci[:2])
            p2 = self._square_local_center(uci[2:4])
            if p1 and p2:
                self._draw_arrow(painter, p1, p2, col, width)

        if len(sel) >= 4:
            p1 = self._square_local_center(sel[:2])
            p2 = self._square_local_center(sel[2:4])
            if p1 and p2:
                if is_mate_1:
                    # Distinct golden glow + crisp gold arrow for Mate in 1
                    self._draw_arrow(painter, p1, p2, QColor(255, 195, 25, 110), max(10.0, sq_w * 0.24))
                    self._draw_arrow(painter, p1, p2, QColor(255, 225, 65, 240), max(6.0, sq_w * 0.16))
                else:
                    self._draw_arrow(painter, p1, p2, palette[0], max(6.0, sq_w * 0.16))

                if is_forced_mate:
                    badge_txt = "MAT !" if is_mate_1 else f"MAT M{sel_mate}"
                    bw = max(48.0, sq_w * 0.72)
                    bh = max(20.0, sq_w * 0.28)
                    bx = p2.x() - bw / 2.0
                    by = max(2.0, p2.y() - sq_w * 0.44)
                    badge_rect = QRectF(bx, by, bw, bh)
                    painter.setPen(QPen(QColor(255, 225, 90, 235), 1.6))
                    painter.setBrush(QBrush(QColor(180, 35, 35, 230) if is_mate_1 else QColor(20, 90, 45, 225)))
                    painter.drawRoundedRect(badge_rect, bh / 2.0, bh / 2.0)
                    painter.setPen(QColor(255, 255, 255))
                    painter.setFont(QFont("Segoe UI", max(9, int(sq_w * 0.14)), QFont.Weight.Bold))
                    painter.drawText(badge_rect, Qt.AlignmentFlag.AlignCenter, badge_txt)

                if len(sel) >= 5 and sel[4].lower() in self._PROMO_FR:
                    promo_txt = f"={self._PROMO_FR[sel[4].lower()]}"
                    pw = max(28.0, sq_w * 0.42)
                    ph = max(18.0, sq_w * 0.25)
                    px = min(self._GUTTER + w - pw - 2.0, p2.x() + sq_w * 0.08)
                    py = min(h - ph - 2.0, p2.y() + sq_w * 0.14)
                    p_rect = QRectF(px, py, pw, ph)
                    painter.setPen(QPen(QColor(63, 185, 80, 230), 1.4))
                    painter.setBrush(QBrush(QColor(13, 17, 23, 235)))
                    painter.drawRoundedRect(p_rect, ph / 2.0, ph / 2.0)
                    painter.setPen(QColor(167, 243, 181))
                    painter.setFont(QFont("Segoe UI", max(8, int(sq_w * 0.13)), QFont.Weight.Bold))
                    painter.drawText(p_rect, Qt.AlignmentFlag.AlignCenter, promo_txt)

        # Draw immediate opponent checkmate or hanging-piece threat alert
        thr_uci = getattr(self._result, "opp_threat_uci", None)
        thr_mate = getattr(self._result, "opp_threat_mate", None)
        thr_piece = getattr(self._result, "opp_threat_piece", "")
        if self._show_threats and thr_uci and len(thr_uci) >= 4 and (thr_mate or thr_piece):
            tp1 = self._square_local_center(thr_uci[:2])
            tp2 = self._square_local_center(thr_uci[2:4])
            if tp1 and tp2:
                is_mate_thr = bool(thr_mate)
                arrow_col = QColor(248, 81, 73, 195) if is_mate_thr else QColor(240, 150, 45, 195)
                border_col = QColor(255, 190, 185, 230) if is_mate_thr else QColor(255, 225, 165, 230)
                fill_col = QColor(175, 30, 35, 225) if is_mate_thr else QColor(155, 85, 12, 225)
                badge_text = f"MENACE M{thr_mate}" if is_mate_thr else f"PRISE {thr_piece.upper()}"

                self._draw_arrow(
                    painter,
                    tp1,
                    tp2,
                    arrow_col,
                    max(4.5, sq_w * 0.11),
                    dashed=True,
                )
                tbw = max(68.0, sq_w * 0.92)
                tbh = max(18.0, sq_w * 0.24)
                tbx = tp2.x() - tbw / 2.0
                tby = min(h - tbh - 2.0, tp2.y() + sq_w * 0.20)
                t_rect = QRectF(tbx, tby, tbw, tbh)
                painter.setPen(QPen(border_col, 1.3))
                painter.setBrush(QBrush(fill_col))
                painter.drawRoundedRect(t_rect, tbh / 2.0, tbh / 2.0)
                painter.setPen(QColor(255, 255, 255))
                painter.setFont(QFont("Segoe UI", max(8, int(sq_w * 0.12)), QFont.Weight.Bold))
                painter.drawText(t_rect, Qt.AlignmentFlag.AlignCenter, badge_text)

        # Draw PV hover preview emphasis when user hovers a candidate row in the app
        if self._preview_uci and len(self._preview_uci) >= 4:
            pp1 = self._square_local_center(self._preview_uci[:2])
            pp2 = self._square_local_center(self._preview_uci[2:4])
            if pp1 and pp2:
                self._draw_arrow(painter, pp1, pp2, QColor(125, 240, 255, 245), max(7.0, sq_w * 0.19))
