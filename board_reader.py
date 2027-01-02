# Chess Assistant Pro - board_reader.py
from __future__ import annotations

import json
import logging
import math
import random
import re
import shutil
import subprocess
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Optional
from urllib.parse import urlsplit

import chess
import psutil
import requests
from websockets.sync.client import ClientConnection, connect

PROFILE_DIR = Path(__file__).resolve().parent / "browser_profile"


def normalize_chrome_proxy_server(raw: str) -> str:
    """Return a Chrome `--proxy-server` value: scheme://host:port, without slash or credentials."""
    text = str(raw or "").strip().strip('"').strip("'")
    if not text or any(ch.isspace() for ch in text):
        return ""
    candidate = text if "://" in text else f"http://{text}"
    try:
        parts = urlsplit(candidate)
        scheme = (parts.scheme or "http").lower()
        host = parts.hostname or ""
        port = parts.port
    except Exception:
        return ""
    if scheme not in {"http", "https", "socks4", "socks5"}:
        return ""
    if not host or not port:
        return ""
    netloc = f"[{host}]:{int(port)}" if ":" in host else f"{host}:{int(port)}"
    return f"{scheme}://{netloc}"


def _find_chrome_executable() -> tuple[Optional[str], str]:
    candidates = [
        (r"C:\Program Files\Google\Chrome\Application\chrome.exe", "chrome"),
        (r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe", "chrome"),
        (r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe", "msedge"),
        (r"C:\Program Files\Microsoft\Edge\Application\msedge.exe", "msedge"),
    ]
    exe_path, ch_name = next(((p, n) for p, n in candidates if Path(p).is_file()), (None, "chrome"))
    if exe_path is None:
        exe_path = shutil.which("chrome") or shutil.which("msedge")
    return exe_path, ch_name


def _detect_chrome_version(exe_path: str) -> str:
    try:
        flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        out = subprocess.check_output([exe_path, "--version"], stderr=subprocess.DEVNULL, text=True, timeout=2.5, creationflags=flags).strip()
        m = re.search(r"(\d+\.\d+\.\d+\.\d+)", out)
        if m:
            return m.group(1)
    except Exception:
        pass
    return "158.0.8127.108"


_CHROMIUM_EXE_NAMES = frozenset({"chrome.exe", "msedge.exe", "chrome", "msedge"})
_CHROMIUM_CMDLINE_CACHE: dict[str, Any] = {"t": 0.0, "rows": []}
_CHROMIUM_CMDLINE_TTL_SEC = 0.45


def _iter_chromium_cmdlines() -> list[tuple[Optional[psutil.Process], list[str]]]:
    """Return `(process, cmdline)` ONLY for Chromium/Edge processes without reading unrelated process memory."""
    now = time.monotonic()
    cached_rows = _CHROMIUM_CMDLINE_CACHE.get("rows") or []
    if cached_rows and (now - float(_CHROMIUM_CMDLINE_CACHE.get("t") or 0.0)) < _CHROMIUM_CMDLINE_TTL_SEC:
        return list(cached_rows)
    out: list[tuple[Optional[psutil.Process], list[str]]] = []
    try:
        for proc in psutil.process_iter(["name"]):
            name = (proc.info.get("name") or "").lower()
            if name not in _CHROMIUM_EXE_NAMES:
                continue
            try:
                args = proc.cmdline() or []
            except Exception:
                continue
            if args:
                out.append((proc, args))
    except Exception:
        pass
    _CHROMIUM_CMDLINE_CACHE["t"] = now
    _CHROMIUM_CMDLINE_CACHE["rows"] = out
    return list(out)


def _find_cdp_port_owning_dir(target_dir: Path) -> Optional[int]:
    """Return any active CDP port currently holding a lock on `target_dir`."""
    resolved = target_dir.resolve()
    for _proc, args in _iter_chromium_cmdlines():
        p_dir: Optional[Path] = None
        p_port: Optional[int] = None
        for a in args:
            if a.startswith("--user-data-dir="):
                val = a.split("=", 1)[1].strip().strip('"')
                if val:
                    p_dir = Path(val).resolve()
            elif a.startswith("--remote-debugging-port="):
                try:
                    p_port = int(a.split("=", 1)[1].strip())
                except Exception:
                    pass
        if p_dir == resolved and p_port is not None:
            return p_port
    return None


def _is_cdp_port_headless(port: int) -> Optional[bool]:
    """Inspect Chrome command line on `port` to check if it was launched headless."""
    flag = f"--remote-debugging-port={port}"
    for _proc, args in _iter_chromium_cmdlines():
        if any(a == flag for a in args):
            return any(a.startswith("--headless") for a in args)
    return None


def get_running_cdp_user_data_dir(port: int = 9229) -> Optional[Path]:
    """Return resolved --user-data-dir of the Chromium instance currently owning CDP `port`."""
    port_flag = f"--remote-debugging-port={port}"
    for _proc, args in _iter_chromium_cmdlines():
        if not any(a == port_flag for a in args):
            continue
        for a in args:
            if a.startswith("--user-data-dir="):
                val = a.split("=", 1)[1].strip().strip('"')
                if val:
                    return Path(val).resolve()
    return None


def persist_chesscom_session_cookies(
    cdp_url: str = "http://127.0.0.1:9229",
    allow_phpsessid_only: bool = False,
) -> int:
    """
    Ensure active authenticated Chess.com session cookies (e.g. PHPSESSID after Google OAuth or signup)
    have a persistent expiration so Chrome does not wipe the user's login when closing or switching ports.
    """
    persisted = 0
    try:
        targets = requests.get(f"{cdp_url.rstrip('/')}/json", timeout=0.7).json()
        page_ws = next(
            (t["webSocketDebuggerUrl"] for t in (targets or []) if t.get("type") == "page" and t.get("webSocketDebuggerUrl")),
            None,
        )
        if not page_ws:
            return 0
        with connect(page_ws, open_timeout=1.2, close_timeout=0.5) as ws:
            ws.send(json.dumps({"id": 1, "method": "Network.getCookies", "params": {"urls": ["https://www.chess.com", "https://chess.com"]}}))
            raw = ws.recv(timeout=1.5)
            cookies = json.loads(raw).get("result", {}).get("cookies") or []
            has_access = any(
                (c.get("name") == "ACCESS_TOKEN" or (allow_phpsessid_only and c.get("name") in ("PHPSESSID", "chess_remember")))
                and c.get("value")
                for c in cookies
            )
            if not has_access:
                return 0
            exp_ts = time.time() + 14 * 86400
            msg_id = 2
            for c in cookies:
                if c.get("name") in ("PHPSESSID", "ACCESS_TOKEN") and c.get("session") and c.get("value"):
                    params = {
                        "name": c["name"],
                        "value": c["value"],
                        "domain": c.get("domain") or ".chess.com",
                        "path": c.get("path") or "/",
                        "secure": bool(c.get("secure", True)),
                        "httpOnly": bool(c.get("httpOnly", True)),
                        "expires": exp_ts,
                    }
                    if c.get("sameSite"):
                        params["sameSite"] = c["sameSite"]
                    ws.send(json.dumps({"id": msg_id, "method": "Network.setCookie", "params": params}))
                    try:
                        resp = json.loads(ws.recv(timeout=1.0))
                        if resp.get("result", {}).get("success"):
                            persisted += 1
                    except Exception:
                        pass
                    msg_id += 1
    except Exception:
        pass
    return persisted


def _terminate_cdp_port_processes(port: int) -> None:
    """Force-terminate any hung Chrome/Edge process strictly bound to `--remote-debugging-port={port}`."""
    flag = f"--remote-debugging-port={port}"
    matched: list[psutil.Process] = [
        proc for proc, args in _iter_chromium_cmdlines() if any(a == flag for a in args)
    ]
    if not matched:
        return
    for proc in matched:
        try:
            proc.terminate()
        except Exception:
            pass
    try:
        _gone, alive = psutil.wait_procs(matched, timeout=0.6)
    except Exception:
        alive = matched
    for proc in alive:
        try:
            proc.kill()
        except Exception:
            pass


def close_cdp_browser(cdp_url: str = "http://127.0.0.1:9229", timeout: float = 5.0) -> None:
    """Cleanly close ONLY the Chromium instance listening on `cdp_url` and wait for profile flush."""
    try:
        port = int(cdp_url.rsplit(":", 1)[-1].split("/")[0])
    except Exception:
        port = 9229
    persist_chesscom_session_cookies(cdp_url)
    closed_gracefully = False
    try:
        resp = requests.get(f"{cdp_url}/json/version", timeout=0.6)
        if resp.ok:
            ws_url = (resp.json() or {}).get("webSocketDebuggerUrl")
            if ws_url:
                ws = connect(ws_url, open_timeout=1.0, close_timeout=0.5)
                try:
                    ws.send(json.dumps({"id": 1, "method": "Browser.close"}))
                    try:
                        ws.recv(timeout=0.8)
                    except Exception:
                        pass
                    closed_gracefully = True
                finally:
                    try:
                        ws.close()
                    except Exception:
                        pass
    except Exception:
        pass

    if closed_gracefully:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            cdp_gone = False
            try:
                r = requests.get(f"{cdp_url}/json/version", timeout=0.35)
                cdp_gone = not r.ok
            except Exception:
                cdp_gone = True
            if cdp_gone and get_running_cdp_user_data_dir(port) is None:
                time.sleep(0.30)
                return
            time.sleep(0.15)

    # Clear any hung/zombie Chromium owning this specific debugging port
    if get_running_cdp_user_data_dir(port) is not None:
        _terminate_cdp_port_processes(port)
        time.sleep(0.30)

# Read-only DOM extraction script: inspects Chess.com board pieces & screen rect
# without injecting any DOM nodes, listeners, or window globals.
_READ_BOARD_JS = """
() => {
  const candidates = Array.from(document.querySelectorAll(
    'wc-chess-board, chess-board, #board-single, #board-vs-personalities, .board'
  ));
  if (candidates.length === 0) return { found: false, reason: 'no_board_el' };

  let board = null;
  let rect = null;
  let bestScore = -1;
  for (const el of candidates) {
    const r = el.getBoundingClientRect();
    if (!r || r.width < 80 || r.height < 80) continue;
    const rt = el.shadowRoot || el;
    const pCount = rt.querySelectorAll('.piece').length;
    const score = (pCount >= 2 ? 1e7 : 0) + (r.width * r.height);
    if (score > bestScore) {
      bestScore = score;
      board = el;
      rect = r;
    }
  }
  if (!board || !rect) {
    return { found: false, reason: 'board_too_small' };
  }

  const flipped = board.classList.contains('flipped');
  const pieces = [];
  let wKings = 0;
  let bKings = 0;
  const root = board.shadowRoot || board;
  const pieceEls = root.querySelectorAll('.piece');
  for (const el of pieceEls) {
    if (el.classList.contains('dragging')) {
      return { found: false, reason: 'dragging' };
    }
    let pType = null;
    let sq = null;
    for (const cls of el.classList) {
      if (/^[wb][pnbrqk]$/.test(cls)) pType = cls;
      else if (/^square-\\d\\d$/.test(cls)) sq = cls.slice(7);
    }
    if (pType && sq) {
      if (pType === 'wk') wKings++;
      else if (pType === 'bk') bKings++;
      pieces.push({ p: pType, s: sq });
    }
  }
  if (wKings !== 1 || bKings !== 1) {
    return { found: false, reason: 'incomplete_kings' };
  }

  // Extract exact SAN list from .main-line-ply nodes (preserving data-figurine order, ignoring timestamps)
  const sanList = [];
  const sanNodes = document.querySelectorAll('wc-simple-move-list .main-line-ply, .move-list-wrapper .main-line-ply');
  for (const n of sanNodes) {
    let out = '';
    const walk = (el) => {
      for (const ch of el.childNodes) {
        if (ch.nodeType === 3) {
          out += ch.textContent;
        } else if (ch.nodeType === 1) {
          const fig = ch.getAttribute && ch.getAttribute('data-figurine');
          if (fig) {
            out += fig;
          } else {
            const cls = (ch.className && typeof ch.className === 'string') ? ch.className : '';
            if (cls.includes('icon-font-chess')) {
              if (cls.includes('queen')) out += 'Q';
              else if (cls.includes('rook')) out += 'R';
              else if (cls.includes('bishop')) out += 'B';
              else if (cls.includes('knight')) out += 'N';
              else if (cls.includes('king')) out += 'K';
              else walk(ch);
            } else {
              walk(ch);
            }
          }
        }
      }
    };
    walk(n);
    const cleaned = out.replace(/\\s+/g, '');
    if (cleaned) sanList.push(cleaned);
  }

  let plyCount = sanList.length;
  if (plyCount === 0) {
    const plyEls = document.querySelectorAll('[data-ply]');
    if (plyEls.length > 0) {
      let maxPly = 0;
      for (const n of plyEls) {
        const dp = parseInt(n.getAttribute('data-ply') || '0', 10);
        if (dp > maxPly) maxPly = dp;
      }
      plyCount = maxPly;
    } else {
      const moveNodes = document.querySelectorAll(
        'wc-simple-move-list .node, vertical-move-list .node, .move-list-wrapper .node'
      );
      plyCount = moveNodes.length;
    }
  }

  const whiteClockTurn = !!document.querySelector('.clock-white.clock-player-turn');
  const blackClockTurn = !!document.querySelector('.clock-black.clock-player-turn');
  const bottomActive = !!document.querySelector('.clock-bottom.clock-player-turn, .player-bottom .clock-player-turn');
  const topActive = !!document.querySelector('.clock-top.clock-player-turn, .player-top .clock-player-turn');

  const bottomClockEl = document.querySelector('.clock-bottom .clock-time-monospace, .player-bottom .clock-time-monospace, .clock-bottom');
  const topClockEl = document.querySelector('.clock-top .clock-time-monospace, .player-top .clock-time-monospace, .clock-top');
  const bottomClockText = bottomClockEl ? (bottomClockEl.textContent || '').trim() : '';
  const topClockText = topClockEl ? (topClockEl.textContent || '').trim() : '';

  const bottomIsWhite = !!document.querySelector(
    '.clock-bottom.clock-white, .player-bottom .clock-white, .board-layout-bottom .clock-white, .player-bottom .cc-user-rating-white'
  );
  const bottomIsBlack = !!document.querySelector(
    '.clock-bottom.clock-black, .player-bottom .clock-black, .board-layout-bottom .clock-black, .player-bottom .cc-user-rating-black'
  );
  const topIsWhite = !!document.querySelector(
    '.clock-top.clock-white, .player-top .clock-white, .board-layout-top .clock-white, .player-top .cc-user-rating-white'
  );
  const topIsBlack = !!document.querySelector(
    '.clock-top.clock-black, .player-top .clock-black, .board-layout-top .clock-black, .player-top .cc-user-rating-black'
  );
  let myColorDom = '';
  if ((bottomIsWhite && !bottomIsBlack) || (topIsBlack && !topIsWhite)) myColorDom = 'w';
  else if ((bottomIsBlack && !bottomIsWhite) || (topIsWhite && !topIsBlack)) myColorDom = 'b';
  const myIsBlack = myColorDom ? (myColorDom === 'b') : flipped;

  let gameOverResult = '';
  const parseResText = (rawTxt) => {
    const txt = (rawTxt || '').toLowerCase();
    if (!txt) return '';
    if (txt.includes('aborted') || txt.includes('annul')) return 'ABORTED';
    if (txt.includes('white won') || txt.includes('les blancs gagnent') || txt.includes('blancs ont gagn')) return '1-0';
    if (txt.includes('black won') || txt.includes('les noirs gagnent') || txt.includes('noirs ont gagn')) return '0-1';
    if (txt.includes('1/2') || txt.includes('½') || txt.includes('draw') || txt.includes('nulle') || txt.includes('égalité') || txt.includes('répétition') || txt.includes('repetition') || txt.includes('pat') || txt.includes('stalemate')) return '1/2-1/2';
    if (txt.includes('you won') || txt.includes('vous avez gagn') || txt.includes('tu as gagn') || txt.includes('victoire')) return myIsBlack ? '0-1' : '1-0';
    if (txt.includes('you lost') || txt.includes('vous avez perd') || txt.includes('tu as perd') || txt.includes('défaite')) return myIsBlack ? '1-0' : '0-1';
    if (txt.includes('1-0') || txt.includes('1 - 0')) return '1-0';
    if (txt.includes('0-1') || txt.includes('0 - 1')) return '0-1';
    return '';
  };
  const resEl = document.querySelector(
    'wc-simple-move-list .result-message, wc-simple-move-list .result, .move-list-wrapper .result-message, .move-list-wrapper .result, .vertical-move-list-component .result, .game-result, [data-cy="move-list-result"]'
  );
  if (resEl) gameOverResult = parseResText(resEl.textContent);
  if (!gameOverResult) {
    const modalEl = document.querySelector(
      '.modal-game-over-component, .game-over-modal-content, .modal-game-over-header-component, .game-over-header-component, .game-over-modal-container, .board-modal-header-component, .board-modal-container, [data-cy="game-over-modal"], [class*="game-over-modal"]'
    );
    if (modalEl) gameOverResult = parseResText(modalEl.textContent);
  }

  const readPlayerMeta = (sel) => {
    const rootEl = document.querySelector(sel);
    if (!rootEl) return { name: '', rating: null };
    const nameEl = rootEl.querySelector(
      '.user-username-component, .cc-user-username-component, [data-test-element="user-tagline-username"], .bot-name, a[href*="/member/"]'
    );
    const name = nameEl ? (nameEl.textContent || '').trim().split(/\\s+/)[0].slice(0, 32) : '';
    const rEl = rootEl.querySelector(
      '[data-cy="user-tagline-rating"], .user-tagline-rating, .rating-score-rating, .cc-user-rating-white, .cc-user-rating-black, .user-rating'
    );
    let rating = null;
    if (rEl) {
      const digits = (rEl.textContent || '').replace(/\\D+/g, '');
      const parsed = parseInt(digits, 10);
      if (parsed >= 200 && parsed <= 4000) rating = parsed;
    }
    return { name, rating };
  };

  const botMeta = readPlayerMeta('.player-bottom, .board-layout-bottom');
  const topMeta = readPlayerMeta('.player-top, .board-layout-top');
  const gameUrl = window.location.href || '';
  const isBot = (
    gameUrl.includes('/play/computer') ||
    gameUrl.includes('/bots') ||
    !!document.querySelector('#board-vs-personalities, [data-cy="bot-personality"], .player-top .bot-badge')
  );

  const chromeTop = (window.outerHeight - window.innerHeight);
  const chromeLeft = (window.outerWidth - window.innerWidth) / 2;

  return {
    found: true,
    flipped,
    pieces,
    plyCount,
    sanList,
    whiteClockTurn,
    blackClockTurn,
    bottomActive,
    topActive,
    bottomClockText,
    topClockText,
    bottomUsername: botMeta.name,
    bottomRating: botMeta.rating,
    topUsername: topMeta.name,
    topRating: topMeta.rating,
    isBot,
    gameUrl,
    gameOverResult,
    myColorDom,
    rect: {
      left: window.screenX + chromeLeft + rect.left,
      top: window.screenY + chromeTop + rect.top,
      width: rect.width,
      height: rect.height
    },
    viewportRect: {
      left: rect.left,
      top: rect.top,
      width: rect.width,
      height: rect.height
    }
  };
}
"""

_READ_BOARD_EXPR = f"({_READ_BOARD_JS.strip()})()"


def _parse_clock_seconds(text: str) -> Optional[float]:
    if not text:
        return None
    cleaned = "".join(ch for ch in text.strip() if ch.isdigit() or ch in ":.")
    if not cleaned:
        return None
    parts = cleaned.split(":")
    try:
        if len(parts) == 3:
            return int(parts[0]) * 3600 + int(parts[1]) * 60 + float(parts[2])
        if len(parts) == 2:
            return int(parts[0]) * 60 + float(parts[1])
        return float(parts[0])
    except ValueError:
        return None


@dataclass
class BoardSnapshot:
    fen_placement: str
    turn: chess.Color
    flipped: bool
    ply_count: int
    screen_rect: tuple[float, float, float, float]
    castling_fen: str = "KQkq"
    san_moves: list[str] = None
    my_clock_sec: Optional[float] = None
    opp_clock_sec: Optional[float] = None
    my_clock_str: str = ""
    opp_clock_str: str = ""
    my_username: str = ""
    my_rating: Optional[int] = None
    opp_username: str = ""
    opp_rating: Optional[int] = None
    is_bot_game: bool = False
    game_url: str = ""
    game_result: str = ""
    my_color_hint: Optional[chess.Color] = None
    viewport_rect: Optional[tuple[float, float, float, float]] = None
    position_source: str = "fen"

    def __post_init__(self) -> None:
        if self.san_moves is None:
            self.san_moves = []

    def to_board(self, ep_square: Optional[str] = None) -> chess.Board:
        if self.san_moves:
            try:
                replayed = chess.Board()
                for s in self.san_moves:
                    replayed.push_san(s)
                if replayed.board_fen() == self.fen_placement:
                    return replayed
            except Exception:
                pass
        turn_char = "w" if self.turn == chess.WHITE else "b"
        ep = ep_square or "-"
        board = chess.Board(f"{self.fen_placement} {turn_char} {self.castling_fen or '-'} {ep} 0 1")
        board.castling_rights = board.clean_castling_rights()
        if board.status() & chess.STATUS_INVALID_EP_SQUARE:
            board.ep_square = None
        return board

    def square_center_xy(self, square: chess.Square) -> tuple[float, float]:
        x, y, w, h = self.screen_rect
        sq_w = w / 8.0
        sq_h = h / 8.0
        file_idx = chess.square_file(square)
        rank_idx = chess.square_rank(square)
        if self.flipped:
            col = 7 - file_idx
            row = rank_idx
        else:
            col = file_idx
            row = 7 - rank_idx
        return x + (col + 0.5) * sq_w, y + (row + 0.5) * sq_h

    def viewport_square_center_xy(self, square: chess.Square) -> tuple[float, float]:
        rect = self.viewport_rect or self.screen_rect
        x, y, w, h = rect
        sq_w = w / 8.0
        sq_h = h / 8.0
        file_idx = chess.square_file(square)
        rank_idx = chess.square_rank(square)
        if self.flipped:
            col = 7 - file_idx
            row = rank_idx
        else:
            col = file_idx
            row = 7 - rank_idx
        return x + (col + 0.5) * sq_w, y + (row + 0.5) * sq_h


_UNICODE_FIGURINES = str.maketrans({
    "♔": "K", "♕": "Q", "♖": "R", "♗": "B", "♘": "N",
    "♚": "K", "♛": "Q", "♜": "R", "♝": "B", "♞": "N",
})


_FRENCH_PROMO = {"D": "Q", "T": "R", "F": "B", "C": "N"}


def _normalize_san(raw: str) -> str:
    s = str(raw).strip().translate(_UNICODE_FIGURINES).rstrip("!?")
    s = s.replace("0-0-0", "O-O-O").replace("0-0", "O-O").replace("==", "=")
    # Handle promotion DOM order where figurine appears before '=' (e.g. b8Q= or b8Q=+)
    s = re.sub(r"^([a-h](?:x[a-h])?[18])([QRBN])=([+#]?)$", r"\1=\2\3", s)
    # Handle French promotion letters on Chess.com FR (e.g. h8=D+ -> h8=Q+)
    s = re.sub(
        r"^([a-h](?:x[a-h])?[18])=?([DTFC])([+#]?)$",
        lambda m: f"{m.group(1)}={_FRENCH_PROMO[m.group(2)]}{m.group(3)}",
        s,
    )
    return s


def _pieces_to_fen_placement(pieces: list[dict]) -> str:
    grid = [["" for _ in range(8)] for _ in range(8)]
    type_map = {
        "wp": "P", "wn": "N", "wb": "B", "wr": "R", "wq": "Q", "wk": "K",
        "bp": "p", "bn": "n", "bb": "b", "br": "r", "bq": "q", "bk": "k",
    }
    for item in pieces:
        p = item.get("p", "")
        s = item.get("s", "")
        if len(s) != 2 or p not in type_map:
            continue
        file_num = int(s[0]) - 1
        rank_num = int(s[1]) - 1
        if 0 <= file_num < 8 and 0 <= rank_num < 8:
            grid[7 - rank_num][file_num] = type_map[p]

    rows = []
    for r in range(8):
        empty = 0
        row_str = ""
        for c in range(8):
            ch = grid[r][c]
            if ch == "":
                empty += 1
            else:
                if empty > 0:
                    row_str += str(empty)
                    empty = 0
                row_str += ch
        if empty > 0:
            row_str += str(empty)
        rows.append(row_str)
    return "/".join(rows)


class ChessComReader:
    """
    Lightweight direct CDP WebSocket reader.
    Targets strictly top-level 'page' targets (never ad iframes) and never closes user tabs.
    """

    def __init__(self) -> None:
        self._cdp_url: str = "http://127.0.0.1:9229"
        self._ws: Optional[ClientConnection] = None
        self._msg_id: int = 0
        self._connected: bool = False
        self._miss_count: int = 0
        self._san_desync_count: int = 0
        self._last_diag_reason: str = ""
        self._last_cdp_xy: tuple[float, float] = (520.0, 420.0)
        self._is_headless: bool = False
        self._viewport_size: tuple[int, int] = (1920, 1080)
        self._chrome_version: str = "158.0.8127.108"
        self._in_stealth: bool = False
        self._replay_board: Optional[chess.Board] = None
        self._replay_sans: list[str] = []
        self._replay_game_url = ""
        self.last_diagnostics: dict = {}

    def _reconstruct_position(
        self, sans: list[str], placement: str, game_url: str,
    ) -> Optional[tuple[chess.Board, list[str], str]]:
        game_key = game_url.split("?")[0].rstrip("/")
        match = re.search(r"/game/(?:live/)?(\d+)", game_key)
        if match:
            game_key = match.group(1)
        if game_key != self._replay_game_url:
            self._replay_board = None
            self._replay_sans = []
            self._replay_game_url = game_key
        if not sans and placement == chess.STARTING_BOARD_FEN:
            self._replay_board = chess.Board()
            self._replay_sans = []
            return self._replay_board, [], "start"
        if sans:
            try:
                replayed = chess.Board()
                for san in sans:
                    replayed.push_san(san)
                if replayed.board_fen() == placement:
                    self._replay_board = replayed
                    self._replay_sans = list(sans)
                    return replayed, list(sans), "san"
            except ValueError:
                pass
        previous = self._replay_board
        if previous is None:
            return None
        if previous.board_fen() == placement:
            return previous, list(self._replay_sans), "reconstructed"
        # Infer up to two missed half-moves from a previously verified position.
        # No guesses about side to move, piece identity or a different game.
        successors = []
        for move in previous.legal_moves:
            board = previous.copy(stack=False)
            board.push(move)
            if board.board_fen() == placement:
                sans = self._replay_sans + [previous.san(move)]
                self._replay_board, self._replay_sans = board, sans
                return board, list(sans), "reconstructed"
            successors.append((move, board))
        checked = 0
        for first, middle in successors:
            for second in middle.legal_moves:
                checked += 1
                if checked > 3000:
                    return None
                board = middle.copy(stack=False)
                board.push(second)
                if board.board_fen() == placement:
                    sans = self._replay_sans + [previous.san(first), middle.san(second)]
                    self._replay_board, self._replay_sans = board, sans
                    return board, list(sans), "reconstructed"
        return None

    def launch_stealth_browser(
        self,
        url: str = "https://www.chess.com/play/online",
        profile_dir: Optional[Path] = None,
        headless: bool = False,
        cdp_port: Optional[int] = None,
        bring_front: bool = True,
        proxy_server: str = "",
    ) -> str:
        target_dir = (profile_dir or PROFILE_DIR).resolve()
        if cdp_port is not None:
            self._cdp_url = f"http://127.0.0.1:{int(cdp_port)}"
        try:
            port = int(self._cdp_url.rsplit(":", 1)[-1].split("/")[0])
        except Exception:
            port = 9229
        self._is_headless = bool(headless)

        cdp_alive = False
        try:
            ver = requests.get(f"{self._cdp_url}/json/version", timeout=0.6)
            cdp_alive = ver.ok
        except Exception:
            cdp_alive = False

        if cdp_alive:
            running_dir = get_running_cdp_user_data_dir(port)
            running_headless = _is_cdp_port_headless(port)
            if running_dir is not None and running_dir == target_dir and (running_headless is None or running_headless == bool(headless)):
                try:
                    tabs = requests.get(f"{self._cdp_url}/json", timeout=0.8).json()
                    has_chess = any(
                        isinstance(t, dict) and t.get("type") == "page" and "chess.com" in (t.get("url") or "").lower()
                        for t in (tabs or [])
                    )
                    if not has_chess:
                        requests.put(f"{self._cdp_url}/json/new?{url}", timeout=1.2)
                except Exception:
                    pass
                self.attach_cdp(self._cdp_url)
                if bring_front and not headless:
                    self.bring_to_front()
                return "cdp-existant"
            self.close()
            close_cdp_browser(self._cdp_url)

        # Ensure target_dir isn't locked on another local CDP port (e.g. :9229 vs :9231)
        other_port = _find_cdp_port_owning_dir(target_dir)
        if other_port is not None and other_port != port:
            close_cdp_browser(f"http://127.0.0.1:{other_port}")

        self.close()
        target_dir.mkdir(parents=True, exist_ok=True)

        exe_path, ch_name = _find_chrome_executable()
        if exe_path is None:
            raise RuntimeError("Chrome/Edge introuvable.")
        self._chrome_version = _detect_chrome_version(exe_path)

        cmd = [
            exe_path,
            f"--remote-debugging-port={port}",
            f"--user-data-dir={target_dir}",
            "--no-first-run",
            "--no-default-browser-check",
            "--disable-notifications",
            "--disable-blink-features=AutomationControlled",
            "--mute-audio",
        ]
        clean_proxy = normalize_chrome_proxy_server(proxy_server)
        if clean_proxy:
            cmd.append(f"--proxy-server={clean_proxy}")
        if headless:
            self._viewport_size = (1920, 1080)
            ua = (
                f"Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                f"AppleWebKit/537.36 (KHTML, like Gecko) "
                f"Chrome/{self._chrome_version} Safari/537.36"
            )
            cmd.extend([
                "--headless=new",
                "--window-size=1920,1080",
                "--lang=fr-FR",
                f"--user-agent={ua}",
                "--disable-background-timer-throttling",
                "--disable-renderer-backgrounding",
                "--disable-backgrounding-occluded-windows",
                "--disable-ipc-flooding-protection",
                "--disable-hang-monitor",
                "--disable-extensions",
                "--disable-default-apps",
                "--disable-sync",
                "--no-pings",
                "--disable-component-update",
            ])
            # Open about:blank first so stealth & device metrics apply BEFORE loading target URL
            cmd.append("about:blank")
        else:
            cmd.append("--start-maximized")
            cmd.append(url)

        creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0) if headless else 0
        proc = subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, creationflags=creationflags)
        self._browser_pid = int(getattr(proc, "pid", 0) or 0)
        for _ in range(36):
            time.sleep(0.25)
            try:
                self.attach_cdp(self._cdp_url)
                if headless and url and url != "about:blank":
                    self.navigate(url)
                return ch_name
            except Exception:
                continue
        raise RuntimeError(f"Le navigateur a démarré mais le port CDP :{port} ne répond pas.")

    def bring_to_front(self) -> None:
        if self._ws is None:
            return
        try:
            self._msg_id += 1
            mid = self._msg_id
            self._ws.send(json.dumps({"id": mid, "method": "Page.bringToFront"}))
            self._ws.recv(timeout=0.5)
        except Exception:
            pass

    def read_logged_in_username(self) -> str:
        """Read-only check of currently signed-in Chess.com username even outside an active board."""
        if not self._connected:
            return ""
        try:
            val = self._evaluate_js(
                "(() => {"
                " const bad = new Set(['opponent','adversaire','player','joueur','guest','invité','invite','anonymous','anonyme','computer','ordinateur','bot','chess','chesscom','login','register','signup','unknown','user','utilisateur']);"
                " const clean = (s) => { const t = String(s || '').trim(); return (!t || t.length < 2 || t.length > 40 || /\\s/.test(t) || bad.has(t.toLowerCase())) ? '' : t; };"
                " try {"
                "  if (window.context && window.context.user && window.context.user.username) {"
                "    const u = clean(window.context.user.username); if (u) return u;"
                "  }"
                "  const el = document.querySelector('#sb [data-user-activity], #sb [data-username], .nav-user-header [data-username], .nav-user-header .user-username-component, [data-test-element=\"user-popover-username\"], .home-user-info .user-username-component, #sb a.nav-link-component[href*=\"/member/\"]');"
                "  if (el) {"
                "    const ds = el.getAttribute('data-username'); const u1 = clean(ds); if (u1) return u1;"
                "    const hr = el.getAttribute('href') || ''; const m = hr.match(/\\/member\\/([^/?#]+)/i); if (m) { const u2 = clean(m[1]); if (u2) return u2; }"
                "    const u3 = clean(el.textContent); if (u3) return u3;"
                "  }"
                " } catch {}"
                " return '';"
                "})()"
            )
            return str(val).strip()[:40] if isinstance(val, str) else ""
        except Exception:
            return ""

    @staticmethod
    def _tab_board_score(ws_url: str) -> int:
        """Return 2 for active live board, 1 for board with game-over modal, 0 otherwise."""
        try:
            ws = connect(ws_url, open_timeout=0.7, close_timeout=0.4)
            try:
                ws.send(json.dumps({
                    "id": 1,
                    "method": "Runtime.evaluate",
                    "params": {
                        "expression": (
                            "(() => {"
                            " const bs = document.querySelectorAll('wc-chess-board, chess-board, #board-single, #board-vs-personalities, .board');"
                            " let best = 0;"
                            " const hasOver = !!document.querySelector('.game-over-modal-content, .modal-game-over-header-component, .game-over-header-component');"
                            " for (const b of bs) {"
                            "   const r = b.getBoundingClientRect();"
                            "   if (!r || r.width < 80 || r.height < 80) continue;"
                            "   const rt = b.shadowRoot || b;"
                            "   let wk = 0, bk = 0;"
                            "   for (const p of rt.querySelectorAll('.piece')) {"
                            "     if (p.classList.contains('wk')) wk++;"
                            "     else if (p.classList.contains('bk')) bk++;"
                            "   }"
                            "   if (wk === 1 && bk === 1) best = Math.max(best, hasOver ? 1 : 2);"
                            " }"
                            " return best;"
                            "})()"
                        ),
                        "returnByValue": True,
                    },
                }))
                raw = ws.recv(timeout=0.7)
                msg = json.loads(raw)
                val = msg.get("result", {}).get("result", {}).get("value")
                return int(val) if isinstance(val, (int, float)) else 0
            finally:
                try:
                    ws.close()
                except Exception:
                    pass
        except Exception:
            return 0

    def _find_chess_ws_url(self, cdp_url: str) -> str:
        resp = requests.get(f"{cdp_url.rstrip('/')}/json", timeout=0.6)
        resp.raise_for_status()
        targets = resp.json()
        pages = [t for t in targets if t.get("type") == "page" and t.get("webSocketDebuggerUrl")]
        if not pages:
            raise RuntimeError("Aucun onglet trouvé sur le port CDP.")

        def _url_priority(t: dict) -> tuple[int, int, int]:
            u = (t.get("url") or "").lower()
            tl = (t.get("title") or "").lower()
            is_err = 1 if any(code in tl for code in ("421 ", "403 ", "502 ", "503 ", "504 ", "misdirected")) else 0
            is_chess = 0 if "chess.com" in u else 1
            if "/game/" in u or "/play/online" in u or "/play/computer" in u or "/play/" in u:
                sub = 0
            elif "chess.com" in u:
                sub = 1
            else:
                sub = 2
            return (is_err, is_chess, sub)

        ordered = sorted(pages, key=_url_priority)
        chess_pages = [p for p in ordered if "chess.com" in (p.get("url") or "").lower()]
        if len(chess_pages) > 1:
            best_ws = ""
            best_score = 0
            for p in chess_pages:
                sc = self._tab_board_score(p["webSocketDebuggerUrl"])
                if sc > best_score:
                    best_score = sc
                    best_ws = p["webSocketDebuggerUrl"]
                if best_score == 2:
                    break
            if best_ws:
                return best_ws
        if chess_pages:
            return chess_pages[0]["webSocketDebuggerUrl"]
        return ordered[0]["webSocketDebuggerUrl"]

    def _apply_headless_stealth(self) -> None:
        if not self._is_headless or self._ws is None or self._in_stealth:
            return
        self._in_stealth = True
        try:
            major = self._chrome_version.split(".")[0] or "158"
            vw, vh = self._viewport_size
            ua = (
                f"Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                f"AppleWebKit/537.36 (KHTML, like Gecko) "
                f"Chrome/{self._chrome_version} Safari/537.36"
            )
            if self.send_cdp("Page.enable", timeout=1.2) is None:
                return
            self.send_cdp("Emulation.setFocusEmulationEnabled", {"enabled": True}, timeout=1.2)
            self.send_cdp(
                "Emulation.setDeviceMetricsOverride",
                {"width": vw, "height": vh, "deviceScaleFactor": 1, "mobile": False},
                timeout=1.2,
            )
            self.send_cdp(
                "Emulation.setUserAgentOverride",
                {
                    "userAgent": ua,
                    "acceptLanguage": "fr-FR,fr;q=0.9,en-US;q=0.8,en;q=0.7",
                    "platform": "Win32",
                    "userAgentMetadata": {
                        "brands": [
                            {"brand": "Chromium", "version": major},
                            {"brand": "Not-A.Brand", "version": "24"},
                            {"brand": "Google Chrome", "version": major},
                        ],
                        "fullVersionList": [
                            {"brand": "Chromium", "version": self._chrome_version},
                            {"brand": "Not-A.Brand", "version": "24.0.0.0"},
                            {"brand": "Google Chrome", "version": self._chrome_version},
                        ],
                        "platform": "Windows",
                        "platformVersion": "15.0.0",
                        "architecture": "x86",
                        "bitness": "64",
                        "model": "",
                        "mobile": False,
                        "wow64": False,
                    },
                },
                timeout=1.2,
            )
            stealth_js = (
                "try {"
                " Object.defineProperty(navigator, 'webdriver', { get: () => undefined, configurable: true });"
                " Object.defineProperty(navigator, 'languages', { get: () => ['fr-FR', 'fr', 'en-US', 'en'], configurable: true });"
                " Object.defineProperty(document, 'hidden', { get: () => false, configurable: true });"
                " Object.defineProperty(document, 'visibilityState', { get: () => 'visible', configurable: true });"
                " if (typeof document.hasFocus === 'function') document.hasFocus = () => true;"
                f" if (!window.outerWidth) Object.defineProperty(window, 'outerWidth', {{ get: () => window.innerWidth || {vw}, configurable: true }});"
                f" if (!window.outerHeight) Object.defineProperty(window, 'outerHeight', {{ get: () => window.innerHeight || {vh}, configurable: true }});"
                "} catch {}"
            )
            self.send_cdp("Page.addScriptToEvaluateOnNewDocument", {"source": stealth_js}, timeout=1.2)
            self._evaluate_js(stealth_js)
        finally:
            self._in_stealth = False

    def attach_cdp(self, cdp_url: str = "http://127.0.0.1:9229") -> None:
        self.close()
        self._cdp_url = cdp_url
        ws_url = self._find_chess_ws_url(cdp_url)
        self._ws = connect(ws_url, open_timeout=2.0, close_timeout=1.0)
        self._connected = True
        if self._is_headless:
            self._apply_headless_stealth()

    def connect(self, cdp_url: str = "http://127.0.0.1:9229", prefer_chess_tab: bool = True) -> bool:
        """Attach to an existing Chrome CDP endpoint and return True if connected."""
        try:
            self.attach_cdp(cdp_url)
            return bool(self.is_connected())
        except Exception:
            self._connected = False
            return False

    def is_connected(self) -> bool:
        return self._connected

    def persist_session_cookies(self, allow_phpsessid_only: bool = False) -> int:
        if not self._connected:
            return 0
        return persist_chesscom_session_cookies(self._cdp_url, allow_phpsessid_only=allow_phpsessid_only)

    def pump_events(self) -> None:
        pass

    def send_cdp(self, method: str, params: Optional[dict] = None, timeout: float = 2.0) -> Optional[dict]:
        for attempt in range(2):
            try:
                if self._ws is None:
                    ws_url = self._find_chess_ws_url(self._cdp_url)
                    self._ws = connect(ws_url, open_timeout=1.5, close_timeout=1.0)
                    if self._is_headless and not self._in_stealth and attempt == 0:
                        self._apply_headless_stealth()
                        if self._ws is None:
                            return None
                self._msg_id += 1
                mid = self._msg_id
                self._ws.send(json.dumps({"id": mid, "method": method, "params": params or {}}))
                deadline = time.monotonic() + timeout
                while True:
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        raise TimeoutError(f"CDP response deadline exceeded: {method}")
                    raw = self._ws.recv(timeout=remaining)
                    msg = json.loads(raw)
                    if msg.get("id") == mid:
                        if "error" in msg:
                            return None
                        return msg.get("result") or {}
            except Exception:
                try:
                    if self._ws is not None:
                        self._ws.close()
                except Exception:
                    pass
                self._ws = None
                if attempt == 1:
                    self._connected = False
                    return None
        return None

    def navigate(self, url: str) -> bool:
        return self.send_cdp("Page.navigate", {"url": url}, timeout=3.0) is not None

    def evaluate_js(self, expr: str, timeout: float = 0.0) -> Optional[object]:
        if timeout and float(timeout) > 0:
            res = self.send_cdp("Runtime.evaluate", {"expression": expr, "returnByValue": True}, timeout=float(timeout))
            if not res or "exceptionDetails" in res:
                return None
            return (res.get("result") or {}).get("value")
        return self._evaluate_js(expr)

    @staticmethod
    def _human_square_point(
        center_xy: tuple[float, float],
        from_xy: Optional[tuple[float, float]] = None,
        square_w: float = 75.0,
        jitter_px: int = 8,
    ) -> tuple[float, float]:
        """Compute natural off-center landing point (Fitts's Law entry bias + Gaussian scatter)."""
        max_off = max(float(jitter_px), min(16.0, square_w * 0.22))
        ox = max(-max_off, min(max_off, random.gauss(0.0, max(1.4, max_off * 0.48))))
        oy = max(-max_off, min(max_off, random.gauss(0.0, max(1.4, max_off * 0.48))))
        if from_xy is not None:
            dx = center_xy[0] - from_xy[0]
            dy = center_xy[1] - from_xy[1]
            dist = math.hypot(dx, dy)
            if dist > 24.0:
                pull = random.uniform(0.08, 0.20) * max_off
                ox -= (dx / dist) * pull
                oy -= (dy / dist) * pull
        tx = max(8.0, min(16000.0, center_xy[0] + ox))
        ty = max(8.0, min(16000.0, center_xy[1] + oy))
        return tx, ty

    def _cdp_dispatch_mouse(self, ev_type: str, x: float, y: float, button: str = "none", buttons: int = 0, click_count: int = 0, wait_ack: bool = True) -> None:
        if not self._connected:
            return
        max_x = float(self._viewport_size[0] - 2) if self._is_headless else 16000.0
        max_y = float(self._viewport_size[1] - 2) if self._is_headless else 16000.0
        params: dict = {
            "type": ev_type,
            "x": round(float(max(2.0, min(max_x, x))), 1),
            "y": round(float(max(2.0, min(max_y, y))), 1),
            "button": button,
            "buttons": buttons,
        }
        if click_count > 0:
            params["clickCount"] = click_count
        if not wait_ack and ev_type == "mouseMoved" and self._ws is not None:
            try:
                self._msg_id += 1
                self._ws.send(json.dumps({"id": self._msg_id, "method": "Input.dispatchMouseEvent", "params": params}))
                # Drain buffered mouseMoved ACKs non-blockingly so subsequent DOM reads never lag
                for _ in range(8):
                    try:
                        self._ws.recv(timeout=0.0)
                    except Exception:
                        break
                return
            except Exception:
                self._ws = None
        self.send_cdp("Input.dispatchMouseEvent", params, timeout=1.0)

    def _cdp_raw_curve(
        self,
        target_x: float,
        target_y: float,
        duration: float,
        button: str = "none",
        buttons: int = 0,
        cancel_event=None,
    ) -> bool:
        cx, cy = self._last_cdp_xy
        dx = target_x - cx
        dy = target_y - cy
        dist = math.hypot(dx, dy)
        if dist < 2.0:
            return True
        # Natural wrist arc: slight perpendicular bow + asymmetric cubic Bezier
        perp_x, perp_y = -dy / dist, dx / dist
        arc_dir = random.choice((-1.0, 1.0))
        arc_mag = max(6.0, min(68.0, dist * random.uniform(0.08, 0.22))) * arc_dir
        jitter_s = max(5.0, min(28.0, dist * 0.08))
        c1 = (
            cx + dx * random.uniform(0.22, 0.36) + perp_x * arc_mag * random.uniform(0.6, 1.1) + random.uniform(-jitter_s, jitter_s),
            cy + dy * random.uniform(0.22, 0.36) + perp_y * arc_mag * random.uniform(0.6, 1.1) + random.uniform(-jitter_s, jitter_s),
        )
        c2 = (
            cx + dx * random.uniform(0.64, 0.80) + perp_x * arc_mag * random.uniform(0.3, 0.8) + random.uniform(-jitter_s, jitter_s),
            cy + dy * random.uniform(0.64, 0.80) + perp_y * arc_mag * random.uniform(0.3, 0.8) + random.uniform(-jitter_s, jitter_s),
        )
        steps = max(10, min(28, int(duration * random.randint(55, 80))))
        for i in range(1, steps + 1):
            if cancel_event is not None and cancel_event.is_set():
                return False
            raw_t = i / steps
            # Minimum-jerk velocity trajectory (human bell-shaped speed)
            t = (raw_t**3) * (10.0 + raw_t * (-15.0 + 6.0 * raw_t))
            u = 1.0 - t
            px = u**3 * cx + 3 * u**2 * t * c1[0] + 3 * u * t**2 * c2[0] + t**3 * target_x
            py = u**3 * cy + 3 * u**2 * t * c1[1] + 3 * u * t**2 * c2[1] + t**3 * target_y
            env = math.sin(math.pi * raw_t)
            if env > 0.05:
                px += random.gauss(0.0, 0.65 * env)
                py += random.gauss(0.0, 0.65 * env)
            self._cdp_dispatch_mouse("mouseMoved", px, py, button=button, buttons=buttons, wait_ack=(i == steps))
            self._last_cdp_xy = (px, py)
            # Slightly slower at start & end of motion
            weight = 1.25 - 0.5 * env
            time.sleep((duration / steps) * weight * random.uniform(0.82, 1.18))
        return True

    def _cdp_glide_to(
        self,
        target_x: float,
        target_y: float,
        duration: Optional[float] = None,
        button: str = "none",
        buttons: int = 0,
        cancel_event=None,
        allow_overshoot: bool = True,
        speed_mult: float = 1.0,
    ) -> bool:
        cx, cy = self._last_cdp_xy
        dx = target_x - cx
        dy = target_y - cy
        dist = math.hypot(dx, dy)
        sp = max(0.20, min(1.5, float(speed_mult)))
        if duration is None:
            # Fitts's Law duration scaling with distance & cadence/clock urgency
            base_d = (0.11 + 0.082 * math.log2(1.0 + dist / 34.0)) * random.uniform(0.84, 1.24)
            duration = max(0.042, min(0.54, base_d * sp))

        if allow_overshoot and sp >= 0.65 and dist >= 150.0 and random.random() < 0.24:
            over_px = random.uniform(4.0, 11.5)
            max_x = float(self._viewport_size[0] - 8) if self._is_headless else 16000.0
            max_y = float(self._viewport_size[1] - 8) if self._is_headless else 16000.0
            ox = max(8.0, min(max_x, target_x + (dx / dist) * over_px + random.uniform(-3.0, 3.0)))
            oy = max(8.0, min(max_y, target_y + (dy / dist) * over_px + random.uniform(-3.0, 3.0)))
            if not self._cdp_raw_curve(ox, oy, duration * 0.85, button=button, buttons=buttons, cancel_event=cancel_event):
                return False
            if cancel_event is not None and cancel_event.is_set():
                return False
            time.sleep(random.uniform(0.015, 0.04) * sp)
            return self._cdp_raw_curve(target_x, target_y, random.uniform(0.055, 0.11) * sp, button=button, buttons=buttons, cancel_event=cancel_event)

        return self._cdp_raw_curve(target_x, target_y, duration, button=button, buttons=buttons, cancel_event=cancel_event)

    def human_cdp_idle_glance(
        self,
        viewport_rect: tuple[float, float, float, float],
        cancel_event=None,
    ) -> None:
        """Subtle natural pointer drift over the board while thinking (no clicks)."""
        if not self._connected or not viewport_rect:
            return
        bx, by, bw, bh = viewport_rect
        if bw < 80 or bh < 80:
            return
        tx = bx + bw * random.uniform(0.22, 0.78)
        ty = by + bh * random.uniform(0.25, 0.82)
        self._cdp_glide_to(tx, ty, duration=random.uniform(0.28, 0.62), cancel_event=cancel_event, allow_overshoot=False)

    def human_cdp_click(self, xy: tuple[float, float], jitter_px: int = 4, cancel_event=None, speed_mult: float = 1.0) -> bool:
        if not self._connected:
            return False
        sp = max(0.20, min(1.5, float(speed_mult)))
        tx, ty = self._human_square_point(xy, from_xy=self._last_cdp_xy, square_w=36.0, jitter_px=jitter_px)
        if not self._cdp_glide_to(tx, ty, cancel_event=cancel_event, speed_mult=sp):
            return False
        time.sleep(max(0.012, random.uniform(0.03, 0.085) * sp))
        self._cdp_dispatch_mouse("mousePressed", tx, ty, button="left", buttons=1, click_count=1)
        time.sleep(max(0.015, random.uniform(0.038, 0.095) * sp))
        self._cdp_dispatch_mouse("mouseReleased", tx, ty, button="left", buttons=0, click_count=1)
        self._last_cdp_xy = (tx, ty)
        return True

    def human_cdp_move(
        self,
        src_xy: tuple[float, float],
        dst_xy: tuple[float, float],
        jitter_px: int = 8,
        drag_ratio: float = 0.30,
        square_w: float = 75.0,
        cancel_event=None,
        speed_mult: float = 1.0,
    ) -> bool:
        if not self._connected:
            return False
        sp = max(0.20, min(1.5, float(speed_mult)))
        sx, sy = self._human_square_point(src_xy, from_xy=self._last_cdp_xy, square_w=square_w, jitter_px=jitter_px)
        dx, dy = self._human_square_point(dst_xy, from_xy=(sx, sy), square_w=square_w, jitter_px=jitter_px)

        use_drag = random.random() < drag_ratio
        if not self._cdp_glide_to(sx, sy, cancel_event=cancel_event, speed_mult=sp):
            return False
        time.sleep(max(0.012, random.uniform(0.03, 0.085) * sp))
        self._cdp_dispatch_mouse("mousePressed", sx, sy, button="left", buttons=1, click_count=1)

        if use_drag:
            time.sleep(max(0.015, random.uniform(0.045, 0.115) * sp))
            if sp >= 0.50:
                self._cdp_dispatch_mouse("mouseMoved", sx + random.uniform(-1.5, 1.5), sy + random.uniform(-1.5, 1.5), button="left", buttons=1)
            if not self._cdp_glide_to(dx, dy, button="left", buttons=1, cancel_event=cancel_event, speed_mult=sp):
                self._cdp_dispatch_mouse("mouseReleased", self._last_cdp_xy[0], self._last_cdp_xy[1], button="left", buttons=0, click_count=1)
                return False
            time.sleep(max(0.012, random.uniform(0.03, 0.075) * sp))
            self._cdp_dispatch_mouse("mouseReleased", dx, dy, button="left", buttons=0, click_count=1)
        else:
            time.sleep(max(0.012, random.uniform(0.04, 0.095) * sp))
            self._cdp_dispatch_mouse("mouseReleased", sx, sy, button="left", buttons=0, click_count=1)
            hesitate = random.uniform(0.14, 0.28) if (sp >= 0.70 and random.random() < 0.22) else random.uniform(0.055, 0.145)
            time.sleep(max(0.015, hesitate * sp))
            if not self._cdp_glide_to(dx, dy, cancel_event=cancel_event, speed_mult=sp):
                return False
            time.sleep(max(0.012, random.uniform(0.025, 0.075) * sp))
            self._cdp_dispatch_mouse("mousePressed", dx, dy, button="left", buttons=1, click_count=1)
            time.sleep(max(0.012, random.uniform(0.038, 0.095) * sp))
            self._cdp_dispatch_mouse("mouseReleased", dx, dy, button="left", buttons=0, click_count=1)
        self._last_cdp_xy = (dx, dy)
        return True

    def read_manual_search_state(self) -> Optional[dict]:
        """Lightweight read-only inspection of lobby search/game state on manual browser."""
        if not self._connected:
            return None
        val = self._evaluate_js(
            "(() => {"
            " try {"
            "  const norm = (s) => String(s || '').replace(/\\s+/g, ' ').trim().toLowerCase();"
            "  const url = window.location.href || '';"
            "  const urlLow = url.toLowerCase();"
            "  const isAnalysis = urlLow.includes('/analysis') || urlLow.includes('/review');"
            "  const hasGameUrl = !isAnalysis && /\\/game\\/|\\/live#/i.test(urlLow);"
            "  const vis = (el) => { if (!el) return false; const r = el.getBoundingClientRect(); if (!r || r.width < 10 || r.height < 10) return false; const st = window.getComputedStyle(el); return st && st.display !== 'none' && st.visibility !== 'hidden'; };"
            "  const cancelEl = document.querySelector('[data-cy=\"new-game-index-cancel\"], button.cancel-seeking-button, button[class*=\"cancel-seeking\"]');"
            "  let searching = vis(cancelEl);"
            "  if (!searching && !hasGameUrl) {"
            "    const body = norm((document.body && document.body.innerText) ? document.body.innerText.slice(0, 1800) : '');"
            "    if (body.includes('recherche') || body.includes('seeking') || body.includes('waiting for opponent') || body.includes('en attente')) {"
            "      for (const b of document.querySelectorAll('button, a')) {"
            "        const t = norm(b.textContent);"
            "        if ((t === 'annuler' || t === 'cancel' || t === 'annuler la recherche') && vis(b)) { searching = true; break; }"
            "      }"
            "    }"
            "  }"
            "  let selectedTime = '';"
            "  for (const tBtn of document.querySelectorAll('[data-cy=\"new-game-time-selector-button\"], button.selector-button-button, .time-selector-button-component button, button.cc-dropdown-button-component, button[class*=\"cc-dropdown-button\"]')) {"
            "    if (!vis(tBtn)) continue;"
            "    const txt = norm(tBtn.textContent);"
            "    if (/\\d/.test(txt) || txt.includes('min') || txt.includes('|') || txt.includes('+')) { selectedTime = txt; break; }"
            "  }"
            "  let hasPlayBtn = false;"
            "  if (!hasGameUrl && !searching) {"
            "    for (const pb of document.querySelectorAll('[data-cy=\"new-game-index-play\"], button.cc-button-primary, button[class*=\"cc-button-primary\"], button')) {"
            "      if (!vis(pb)) continue;"
            "      const pt = norm(pb.textContent);"
            "      if (pt === 'commencer la partie' || pt === 'start game' || pt === 'jouer' || pt === 'play') { hasPlayBtn = true; break; }"
            "    }"
            "  }"
            "  let hasBoard = false;"
            "  for (const b of document.querySelectorAll('wc-chess-board, chess-board, #board-single, .board')) {"
            "    if (!vis(b)) continue;"
            "    const rt = b.shadowRoot || b;"
            "    if (rt.querySelector('.piece.wk') && rt.querySelector('.piece.bk')) { hasBoard = true; break; }"
            "  }"
            "  const inGame = hasBoard && (hasGameUrl || (!hasPlayBtn && !selectedTime && !searching));"
            "  const u = (window.context && window.context.user && window.context.user.username) ? String(window.context.user.username).trim() : '';"
            "  return { searching, inGame, selectedTime, username: u };"
            " } catch { return null; }"
            "})()"
        )
        return val if isinstance(val, dict) else None

    def cdp_click_promotion_piece(self, promo_char: str, is_white: bool) -> bool:
        """Click the exact matching .promotion-piece element in Chess.com DOM via CDP."""
        if not self._connected:
            return False
        col = "w" if is_white else "b"
        pc = (promo_char or "q").lower()
        target_cls = f"{col}{pc}"
        rect = self._evaluate_js(
            f"(() => {{"
            f" const win = document.querySelector('.promotion-window, .promotion-menu');"
            f" if (!win) return null;"
            f" const el = win.querySelector('.{target_cls}, .{target_cls}-piece, [class*=\"{target_cls}\"]') || win.querySelector('.promotion-piece');"
            f" if (!el) return null;"
            f" const r = el.getBoundingClientRect();"
            f" if (!r || r.width < 10 || r.height < 10) return null;"
            f" return {{ x: r.left + r.width / 2, y: r.top + r.height / 2 }};"
            f"}})()"
        )
        if isinstance(rect, dict) and isinstance(rect.get("x"), (int, float)):
            return self.human_cdp_click((float(rect["x"]), float(rect["y"])), jitter_px=4)
        return False

    def _evaluate_js(self, expr: str) -> Optional[dict]:
        for attempt in range(2):
            try:
                if self._ws is None:
                    ws_url = self._find_chess_ws_url(self._cdp_url)
                    self._ws = connect(ws_url, open_timeout=1.5, close_timeout=1.0)
                self._msg_id += 1
                mid = self._msg_id
                self._ws.send(
                    json.dumps(
                        {
                            "id": mid,
                            "method": "Runtime.evaluate",
                            "params": {"expression": expr, "returnByValue": True},
                        }
                    )
                )
                deadline = time.monotonic() + 1.5
                while True:
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        raise TimeoutError("CDP evaluation response deadline exceeded")
                    raw = self._ws.recv(timeout=remaining)
                    msg = json.loads(raw)
                    if msg.get("id") == mid:
                        if "error" in msg:
                            raise RuntimeError(msg["error"])
                        return msg.get("result", {}).get("result", {}).get("value")
            except Exception:
                try:
                    if self._ws is not None:
                        self._ws.close()
                except Exception:
                    pass
                self._ws = None
                if attempt == 1:
                    self._connected = False
                    return None
        return None

    def read_snapshot(self, color_override: str = "auto") -> Optional[BoardSnapshot]:
        if not self._connected:
            return None
        data = self._evaluate_js(_READ_BOARD_EXPR)
        if not isinstance(data, dict) or not data.get("found") or not data.get("pieces"):
            reason = data.get("reason", "eval_failed") if isinstance(data, dict) else "eval_none"
            self.last_diagnostics = {"reason": reason, "miss_count": self._miss_count + 1}
            if reason == "dragging":
                # Active move mid-drag: keep WebSocket alive without resetting it
                return None
            self._miss_count += 1
            if reason != self._last_diag_reason and (reason != "incomplete_kings" or self._miss_count >= 3):
                self._last_diag_reason = reason
                logging.info("Board reader waiting: %s", reason)
            miss_threshold = 12 if reason == "incomplete_kings" else 3
            if self._miss_count >= miss_threshold:
                # Re-discover active Chess.com tab on new game, modal, or navigation
                self._miss_count = 0
                if self._ws is not None:
                    try:
                        self._ws.close()
                    except Exception:
                        pass
                    self._ws = None
            return None
        self._miss_count = 0
        self._last_diag_reason = ""

        fen_placement = _pieces_to_fen_placement(data["pieces"])
        ply_count = int(data.get("plyCount") or 0)
        flipped = bool(data.get("flipped", False))
        my_color_dom = str(data.get("myColorDom") or "").strip().lower()
        my_color_hint: Optional[chess.Color] = (
            chess.WHITE if my_color_dom == "w" else (chess.BLACK if my_color_dom == "b" else None)
        )
        eff_bottom_black = (my_color_hint == chess.BLACK) if my_color_hint is not None else flipped
        san_list = [_normalize_san(s) for s in (data.get("sanList") or []) if s]
        is_start_pos = (not san_list) and (fen_placement == chess.STARTING_BOARD_FEN)

        if color_override == "w":
            turn = chess.WHITE
        elif color_override == "b":
            turn = chess.BLACK
        elif is_start_pos:
            # White always moves first from the starting position; ignore stale clock highlights.
            turn = chess.WHITE
        elif data.get("whiteClockTurn") and not data.get("blackClockTurn"):
            turn = chess.WHITE
        elif data.get("blackClockTurn") and not data.get("whiteClockTurn"):
            turn = chess.BLACK
        elif data.get("bottomActive"):
            turn = chess.BLACK if eff_bottom_black else chess.WHITE
        elif data.get("topActive"):
            turn = chess.WHITE if eff_bottom_black else chess.BLACK
        elif ply_count > 0:
            turn = chess.WHITE if (ply_count % 2 == 0) else chess.BLACK
        else:
            turn = chess.WHITE

        castling = "KQkq"
        replayed_ok = False
        position_source = "fen"
        reconstructed = self._reconstruct_position(san_list, fen_placement, str(data.get("gameUrl") or ""))
        if reconstructed:
            rb, san_list, position_source = reconstructed
            castling = rb.castling_xfen()
            replayed_ok = True
            if color_override == "auto":
                turn = rb.turn

        # If san_list exists and disagrees with fen_placement, wait up to 2 frames for DOM animation;
        # afterwards fall back cleanly to FEN + clocks so analysis never cuts out mid-game.
        if san_list and not replayed_ok:
            self._san_desync_count += 1
            if self._san_desync_count < 3:
                return None
            if self._san_desync_count == 3:
                logging.warning("SAN replay fallback to FEN after %d frames (last=%s)", self._san_desync_count, san_list[-1])
            san_list = []
            if fen_placement == chess.STARTING_BOARD_FEN:
                is_start_pos = True
                if color_override == "auto":
                    turn = chess.WHITE
        else:
            self._san_desync_count = 0

        my_clk_raw = str(data.get("bottomClockText") or "").strip()
        opp_clk_raw = str(data.get("topClockText") or "").strip()
        my_clk_sec = _parse_clock_seconds(my_clk_raw)
        opp_clk_sec = _parse_clock_seconds(opp_clk_raw)
        replay_floor = len(self._replay_sans) if (self._replay_game_url and str(data.get("gameUrl") or "").find(self._replay_game_url) != -1) else 0
        eff_ply = len(san_list) if san_list else (0 if is_start_pos else max(1, ply_count, replay_floor))
        self.last_diagnostics = {
            "position_source": position_source, "placement": fen_placement,
            "turn": "w" if turn else "b", "dom_ply": ply_count,
            "reconstructed_ply": eff_ply, "san_tail": san_list[-10:],
        }

        raw_my_u = str(data.get("bottomUsername") or "").strip()
        bad_handles = {
            "opponent", "adversaire", "player", "joueur", "guest", "invité", "invite",
            "anonymous", "anonyme", "computer", "ordinateur", "bot", "chess", "chesscom",
            "login", "register", "signup", "unknown", "user", "utilisateur",
        }
        clean_my_u = raw_my_u if (len(raw_my_u) >= 2 and not any(ch.isspace() for ch in raw_my_u) and raw_my_u.lower() not in bad_handles) else ""
        r = data["rect"]
        vr = data.get("viewportRect") or r
        return BoardSnapshot(
            fen_placement=fen_placement,
            turn=turn,
            flipped=flipped,
            ply_count=eff_ply,
            screen_rect=(float(r["left"]), float(r["top"]), float(r["width"]), float(r["height"])),
            viewport_rect=(float(vr["left"]), float(vr["top"]), float(vr["width"]), float(vr["height"])),
            castling_fen=castling,
            position_source=position_source,
            san_moves=san_list,
            my_clock_sec=my_clk_sec,
            opp_clock_sec=opp_clk_sec,
            my_clock_str=my_clk_raw,
            opp_clock_str=opp_clk_raw,
            my_username=clean_my_u,
            my_rating=int(data["bottomRating"]) if isinstance(data.get("bottomRating"), int) else None,
            opp_username=str(data.get("topUsername") or "").strip(),
            opp_rating=int(data["topRating"]) if isinstance(data.get("topRating"), int) else None,
            is_bot_game=bool(data.get("isBot", False)),
            game_url=str(data.get("gameUrl") or ""),
            game_result=str(data.get("gameOverResult") or ""),
            my_color_hint=my_color_hint,
        )

    def ensure_board_in_viewport(self) -> bool:
        """Scroll the active Chess.com board cleanly into viewport if clipped in headless/small windows."""
        if not self._connected:
            return False
        res = self._evaluate_js(
            "(() => {"
            " const bs = document.querySelectorAll('wc-chess-board, chess-board, #board-single, .board');"
            " for (const b of bs) {"
            "   const r = b.getBoundingClientRect();"
            "   if (!r || r.width < 80 || r.height < 80) continue;"
            "   if (r.top < 4 || r.bottom > (window.innerHeight - 4)) {"
            "     b.scrollIntoView({ behavior: 'instant', block: 'center', inline: 'center' });"
            "     return true;"
            "   }"
            "   return false;"
            " }"
            " return false;"
            "})()"
        )
        return bool(res)

    def scroll_y_into_viewport(self, y: float) -> bool:
        """Scroll page if a target Y coordinate falls outside visible viewport bounds (common in headless)."""
        if not self._connected:
            return False
        try:
            y_val = float(y)
        except Exception:
            return False
        res = self._evaluate_js(
            f"(() => {{"
            f" const vh = window.innerHeight || {self._viewport_size[1]};"
            f" if ({y_val} >= 14 && {y_val} <= (vh - 16)) return false;"
            f" const beforeY = window.scrollY;"
            f" window.scrollBy({{ top: Math.round({y_val} - vh / 2), behavior: 'instant' }});"
            f" return Math.abs(window.scrollY - beforeY) > 1;"
            f"}})()"
        )
        return bool(res)

    def has_promotion_popup(self) -> bool:
        """Return True if Chess.com's piece promotion dialog is currently visible."""
        if not self._connected:
            return False
        res = self._evaluate_js("!!document.querySelector('.promotion-window, .promotion-menu')")
        return bool(res)

    def close(self) -> None:
        if self._ws is not None:
            try:
                self._ws.close()
            except Exception:
                pass
            self._ws = None
        self._miss_count = 0
        self._san_desync_count = 0
        self._last_diag_reason = ""
        self._connected = False
