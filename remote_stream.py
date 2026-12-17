import json
import logging
import queue
import re
import secrets
import shutil
import socket
import subprocess
import threading
import time
import urllib.request
from base64 import b64decode
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Callable, Optional
from urllib.parse import parse_qs, urlparse

from websockets.sync.client import connect as ws_connect


_MOBILE_VIEWER_HTML = """<!doctype html>
<html lang="fr">
<head>
  <meta charset="UTF-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1.0, maximum-scale=1.0, user-scalable=no, viewport-fit=cover" />
  <title>Chess Assistant · Live Mobile</title>
  <style>
    :root { color-scheme: dark; --bg:#0b0f14; --card:#161b22; --bd:#2b323b; --txt:#e6edf3; --muted:#8b949e; --green:#3fb950; --cyan:#39c5cf; }
    * { box-sizing: border-box; }
    html, body { margin:0; padding:0; width:100%; height:100dvh; overflow:hidden; background:var(--bg); color:var(--txt); font-family:-apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif; }
    body { display:flex; flex-direction:column; gap:6px; padding:6px; padding-bottom:max(6px, env(safe-area-inset-bottom)); }
    .hdr { height:40px; flex:0 0 40px; display:flex; align-items:center; justify-content:space-between; gap:6px; background:var(--card); border:1px solid var(--bd); border-radius:9px; padding:0 9px; overflow:hidden; }
    .title { font-weight:700; font-size:13px; display:flex; align-items:center; gap:6px; min-width:0; flex:1; }
    .title span:last-child { white-space:nowrap; overflow:hidden; text-overflow:ellipsis; }
    .dot { width:8px; height:8px; flex:0 0 8px; border-radius:50%; background:var(--green); box-shadow:0 0 7px var(--green); }
    .hdr-right { display:flex; align-items:center; gap:5px; flex:0 0 auto; }
    .acc-pill, .fs-btn { background:#21262d; color:var(--txt); border:1px solid var(--bd); border-radius:6px; padding:4px 8px; font-size:11px; font-weight:600; cursor:pointer; white-space:nowrap; }
    .acc-pill.active { background:rgba(63,185,80,0.2); border-color:var(--green); color:#fff; }
    .acc-tabs { display:grid; grid-template-columns:repeat(2, minmax(0, 1fr)); gap:6px; flex:0 0 48px; }
    .acc-tabs[hidden] { display:none; }
    .acc-tabs .acc-pill { min-width:0; display:grid; grid-template-columns:minmax(0, 1fr) auto; align-items:center; gap:2px 6px; text-align:left; }
    .acc-name { grid-column:1 / -1; overflow:hidden; text-overflow:ellipsis; }
    .acc-score, .acc-progress { font-variant-numeric:tabular-nums; }
    .acc-progress { color:var(--muted); justify-self:end; }
    .hud { height:56px; flex:0 0 56px; display:grid; grid-template-columns:repeat(3, minmax(0, 1fr)); gap:6px; }
    .cell { background:var(--card); border:1px solid var(--bd); border-radius:9px; padding:6px 8px; min-width:0; overflow:hidden; display:flex; flex-direction:column; justify-content:center; }
    .lbl { font-size:9px; line-height:1.1; text-transform:uppercase; letter-spacing:0.03em; color:var(--muted); white-space:nowrap; overflow:hidden; text-overflow:ellipsis; }
    .val { font-size:13px; line-height:1.2; font-weight:700; font-variant-numeric:tabular-nums; margin-top:2px; white-space:nowrap; overflow:hidden; text-overflow:ellipsis; }
    .sub { font-size:10px; line-height:1.15; color:var(--muted); font-variant-numeric:tabular-nums; margin-top:2px; white-space:nowrap; overflow:hidden; text-overflow:ellipsis; }
    .stage { flex:1 1 0; min-height:0; width:100%; background:#000; border:1px solid var(--bd); border-radius:9px; overflow:hidden; position:relative; display:flex; align-items:center; justify-content:center; }
    .stage img { width:100%; height:100%; object-fit:contain; display:none; }
    .stage-wait { color:var(--muted); font-size:13px; text-align:center; padding:16px; }
    .logs-drawer { position:fixed; left:6px; right:6px; bottom:6px; max-height:42dvh; background:rgba(13,17,23,0.96); border:1px solid var(--bd); border-radius:10px; padding:8px 10px; font-family:ui-monospace, monospace; font-size:11px; overflow-y:auto; display:none; flex-direction:column; gap:3px; color:#c9d1d9; z-index:20; backdrop-filter:blur(6px); }
    .logs-drawer.open { display:flex; }
    .log-ok { color:var(--green); } .log-err { color:#ff7b72; }
  </style>
</head>
<body>
  <div class="hdr">
    <div class="title"><span class="dot"></span><span id="apUser">Autopilot Live</span></div>
    <div class="hdr-right">
      <button class="fs-btn" id="btnLogs" type="button">Logs</button>
      <button class="fs-btn" id="btnFs" type="button">Plein écran</button>
    </div>
  </div>
  <div class="acc-tabs" id="accTabs" role="group" aria-label="Compteurs des comptes actifs" hidden></div>
  <div class="hud">
    <div class="cell"><span class="lbl">ELO</span><span class="val" id="apElo">—</span><span class="sub" id="apGoal">Objectif —</span></div>
    <div class="cell"><span class="lbl">Session</span><span class="val" id="apWdl">0V · 0N · 0D</span><span class="sub" id="apGames">0 / 0</span></div>
    <div class="cell"><span class="lbl">Coup analysé</span><span class="val" id="apMove" style="color:var(--green);">—</span><span class="sub" id="apMeta">—</span></div>
  </div>
  <div class="stage">
    <div class="stage-wait" id="stageWait">En attente du flux du compte sélectionné...</div>
    <img id="liveImg" alt="Flux Chess.com" />
  </div>
  <div class="logs-drawer" id="apLogs"></div>
  <script>
    const tok = new URLSearchParams(location.search).get('t') || '';
    const img = document.getElementById('liveImg');
    const stageWait = document.getElementById('stageWait');
    const logsEl = document.getElementById('apLogs');
    const tabs = document.getElementById('accTabs');
    let activePort = 0;
    let inFlight = false;
    let frameId = 0;
    let prevObjUrl = '';
    let activeAbort = null;
    let nextTimer = 0;

    document.getElementById('btnLogs').onclick = () => logsEl.classList.toggle('open');
    document.getElementById('btnFs').onclick = () => {
      if (!document.fullscreenElement) {
        (document.documentElement.requestFullscreen || document.body.requestFullscreen).call(document.documentElement).catch(() => {});
      } else {
        document.exitFullscreen().catch(() => {});
      }
    };

    async function fetchFrame() {
      if (inFlight) return;
      inFlight = true;
      const requestId = ++frameId;
      if (activeAbort) { try { activeAbort.abort(); } catch {} }
      const ctrl = new AbortController();
      activeAbort = ctrl;
      const killer = setTimeout(() => { try { ctrl.abort(); } catch {} }, 6000);
      let ok = false;
      try {
        const pq = activePort ? ('&port=' + activePort) : '';
        const url = '/frame.jpg?t=' + encodeURIComponent(tok) + pq + '&_=' + Date.now();
        const r = await fetch(url, { signal: ctrl.signal, cache: 'no-store' });
        if (r.ok && requestId === frameId) {
          const blob = await r.blob();
          if (blob && blob.size > 0 && requestId === frameId) {
            const objUrl = URL.createObjectURL(blob);
            img.onload = () => {
              if (prevObjUrl && prevObjUrl !== objUrl) URL.revokeObjectURL(prevObjUrl);
              prevObjUrl = objUrl;
              img.style.display = 'block';
              if (stageWait) stageWait.style.display = 'none';
            };
            img.src = objUrl;
            ok = true;
          }
        }
      } catch {}
      clearTimeout(killer);
      if (activeAbort === ctrl) activeAbort = null;
      if (requestId === frameId) {
        inFlight = false;
        clearTimeout(nextTimer);
        nextTimer = setTimeout(fetchFrame, ok ? 200 : 600);
      }
    }
    function selectPort(port) {
      if (port === activePort) return;
      activePort = port;
      clearTimeout(nextTimer);
      if (activeAbort) { try { activeAbort.abort(); } catch {} }
      inFlight = false;
      fetchFrame();
    }
    fetchFrame();

    function sessionScore(st) {
      const wins = st.wins || 0, draws = st.draws || 0, losses = st.losses || 0;
      const pending = Math.max(0, (st.games_played || 0) - wins - draws - losses);
      return `${wins}V · ${draws}N · ${losses}D` + (pending ? ` · ${pending}?` : '');
    }
    const sessionProgress = st => `${st.games_played || 0} / ${st.max_games || 0}`;
    const accountCards = new Map();
    function renderCounters(accounts) {
      tabs.hidden = accounts.length < 2;
      const currentPorts = new Set(accounts.map(a => Number(a.port)));
      for (const [port, card] of accountCards) {
        if (!currentPorts.has(port)) {
          card.button.remove();
          accountCards.delete(port);
        }
      }
      accounts.forEach((account, idx) => {
        const port = Number(account.port);
        const state = account.state || {};
        let card = accountCards.get(port);
        if (!card) {
          const button = document.createElement('button');
          button.type = 'button';
          button.className = 'acc-pill';
          const name = document.createElement('span');
          name.className = 'acc-name';
          const score = document.createElement('span');
          score.className = 'acc-score';
          const progress = document.createElement('span');
          progress.className = 'acc-progress';
          button.append(name, score, progress);
          button.onclick = () => { selectPort(port); refreshHud(); };
          tabs.appendChild(button);
          card = {button, name, score, progress};
          accountCards.set(port, card);
        }
        card.name.textContent = state.username || ('Compte ' + (idx + 1));
        card.score.textContent = sessionScore(state);
        card.progress.textContent = sessionProgress(state);
        card.button.classList.toggle('active', port === activePort);
        card.button.setAttribute('aria-pressed', String(port === activePort));
      });
    }

    async function refreshHud() {
      try {
        const r = await fetch('/status.json?t=' + encodeURIComponent(tok));
        if (!r.ok) return;
        const d = await r.json();
        const accounts = Array.isArray(d.accounts) ? d.accounts : [];
        let st = d.state || {};
        if (accounts.length > 0) {
          if (!activePort || !accounts.some(a => Number(a.port) === Number(activePort))) {
            selectPort(Number(accounts[0].port || 0));
          }
          const sel = accounts.find(a => Number(a.port) === Number(activePort)) || accounts[0];
          st = sel.state || st;
        } else {
          selectPort(0);
        }
        renderCounters(accounts);
        document.getElementById('apUser').textContent = (st.username ? (st.username + ' · ') : '') + (st.status || 'En ligne');
        document.getElementById('apElo').textContent = st.current_rating ?? '—';
        document.getElementById('apGoal').textContent = 'Objectif ' + (st.target_elo || '—');
        document.getElementById('apWdl').textContent = sessionScore(st);
        document.getElementById('apGames').textContent = sessionProgress(st);
        document.getElementById('apMove').textContent = st.current_move_text || st.current_eval_text || '—';
        document.getElementById('apMeta').textContent = st.current_source_text || '—';
        logsEl.innerHTML = '';
        for (const item of (d.logs || []).slice(-14)) {
          const div = document.createElement('div');
          div.className = item.kind === 'ok' ? 'log-ok' : (item.kind === 'error' ? 'log-err' : '');
          div.textContent = item.line || '';
          logsEl.appendChild(div);
        }
      } catch {}
    }
    refreshHud();
    setInterval(refreshHud, 1000);
  </script>
</body>
</html>
"""


def _get_lan_ip() -> str:
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.connect(("8.8.8.8", 80))
        ip = s.getsockname()[0]
        s.close()
        return ip
    except Exception:
        return "127.0.0.1"


def _ensure_tunnel_ssh_key() -> str:
    """Return path to a persistent local ed25519 key for stable SSH tunnel subdomains."""
    key_dir = Path(__file__).resolve().parent / ".tunnel_ssh"
    key_path = key_dir / "id_ed25519"
    if key_path.is_file():
        return str(key_path)
    try:
        key_dir.mkdir(parents=True, exist_ok=True)
        subprocess.run(
            ["ssh-keygen", "-t", "ed25519", "-N", "", "-f", str(key_path)],
            check=True,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            timeout=10,
        )
        if key_path.is_file():
            return str(key_path)
    except Exception as exc:
        logging.warning("Génération clé SSH tunnel impossible: %s", exc)
    return ""


class RemoteStreamServer:
    """On-demand CDP Chrome window live stream + secure temporary mobile HTTPS tunnel."""

    def __init__(
        self,
        get_status_fn: Callable[[], dict],
        get_cdp_ports_fn: Callable[[], list[int]],
        on_update_fn: Optional[Callable[[dict], None]] = None,
    ) -> None:
        self._get_status = get_status_fn
        self._get_cdp_ports = get_cdp_ports_fn
        self._on_update = on_update_fn
        self._token = ""
        self._port = 0
        self._httpd: Optional[ThreadingHTTPServer] = None
        self._http_thread: Optional[threading.Thread] = None
        self._tunnel_proc: Optional[subprocess.Popen] = None
        self._tunnel_base = ""
        self._public_url = ""
        self._local_url = ""
        self._running = False
        self._tunnel_lock = threading.Lock()
        self._cap_lock = threading.Lock()
        self._ws = None
        self._ws_url = ""
        self._last_port = 0
        self._msg_id = 0
        self._frames_by_port: dict[int, tuple[float, bytes]] = {}

    @property
    def running(self) -> bool:
        return self._running

    def info(self) -> dict:
        return {
            "running": self._running,
            "public_url": self._public_url,
            "local_url": self._local_url,
        }

    def _capture_jpeg(self, req_port: int = 0) -> Optional[bytes]:
        with self._cap_lock:
            available = self._get_cdp_ports()
            if not available:
                return None
            if req_port:
                ports_order = [req_port, *[p for p in available if p != req_port]]
            else:
                ports_order = list(available)
            capture_port = ports_order[0]
            cached = self._frames_by_port.get(capture_port)
            if cached and time.monotonic() - cached[0] < 0.16:
                return cached[1]
            for attempt in range(2):
                try:
                    if self._ws is None or self._last_port not in ports_order:
                        if self._ws is not None:
                            try:
                                self._ws.close()
                            except Exception:
                                pass
                            self._ws = None
                        ws_target = ""
                        chosen_port = 0
                        for port in ports_order:
                            try:
                                raw = urllib.request.urlopen(f"http://127.0.0.1:{port}/json/list", timeout=1.0).read()
                                tabs = json.loads(raw)
                                page = next(
                                    (t for t in tabs if t.get("type") == "page" and "chess.com" in (t.get("url") or "").lower() and t.get("webSocketDebuggerUrl")),
                                    None,
                                ) or next((t for t in tabs if t.get("type") == "page" and t.get("webSocketDebuggerUrl")), None)
                                if page:
                                    ws_target = page["webSocketDebuggerUrl"]
                                    chosen_port = port
                                    break
                            except Exception:
                                continue
                        if not ws_target:
                            break
                        self._ws = ws_connect(ws_target, open_timeout=1.5, close_timeout=1.0)
                        self._ws_url = ws_target
                        self._last_port = chosen_port
                    self._msg_id += 1
                    mid = self._msg_id
                    self._ws.send(json.dumps({
                        "id": mid,
                        "method": "Page.captureScreenshot",
                        "params": {"format": "jpeg", "quality": 65, "fromSurface": True, "optimizeForSpeed": True},
                    }))
                    while True:
                        msg = json.loads(self._ws.recv(timeout=2.8))
                        if msg.get("id") == mid:
                            if "error" in msg:
                                raise RuntimeError(str(msg["error"]))
                            b64 = (msg.get("result") or {}).get("data")
                            if b64:
                                raw_jpg = b64decode(b64)
                                if len(raw_jpg) >= 2200:
                                    self._frames_by_port[self._last_port] = (time.monotonic(), raw_jpg)
                                    return raw_jpg
                                # Blank/transition frame: reset WS on next attempt without flashing black
                                raise RuntimeError("blank frame")
                            break
                except Exception:
                    try:
                        if self._ws is not None:
                            self._ws.close()
                    except Exception:
                        pass
                    self._ws = None
            return cached[1] if cached and time.monotonic() - cached[0] < 2 else None

    def start(self) -> dict:
        if self._running:
            return self.info()
        self._token = secrets.token_urlsafe(14)
        outer = self

        class _Handler(BaseHTTPRequestHandler):
            def log_message(self, _fmt, *_args):
                return

            def _auth_ok(self) -> bool:
                qs = parse_qs(urlparse(self.path).query)
                return (qs.get("t") or [""])[0] == outer._token

            def do_GET(self):
                if not self._auth_ok():
                    self.send_response(403)
                    self.end_headers()
                    self.wfile.write(b"Forbidden")
                    return
                path = urlparse(self.path).path
                if path == "/status.json":
                    payload = json.dumps(outer._get_status(), ensure_ascii=False).encode("utf-8")
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json; charset=utf-8")
                    self.send_header("Cache-Control", "no-store")
                    self.end_headers()
                    self.wfile.write(payload)
                    return
                if path == "/frame.jpg":
                    qs = parse_qs(urlparse(self.path).query)
                    try:
                        req_port = int((qs.get("port") or ["0"])[0] or 0)
                    except Exception:
                        req_port = 0
                    jpg = outer._capture_jpeg(req_port=req_port)
                    if not jpg:
                        self.send_response(503)
                        self.end_headers()
                        return
                    self.send_response(200)
                    self.send_header("Content-Type", "image/jpeg")
                    self.send_header("Cache-Control", "no-store")
                    self.end_headers()
                    self.wfile.write(jpg)
                    return
                if path == "/stream.mjpg":
                    self.send_response(200)
                    self.send_header("Content-Type", "multipart/x-mixed-replace; boundary=frame")
                    self.send_header("Cache-Control", "no-store")
                    self.end_headers()
                    try:
                        while outer._running:
                            jpg = outer._capture_jpeg()
                            if jpg:
                                hdr = (
                                    f"--frame\r\nContent-Type: image/jpeg\r\nContent-Length: {len(jpg)}\r\n\r\n"
                                ).encode("ascii")
                                self.wfile.write(hdr + jpg + b"\r\n")
                                self.wfile.flush()
                            time.sleep(0.28)
                    except Exception:
                        return
                    return

                body = _MOBILE_VIEWER_HTML.encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                self.wfile.write(body)

        ThreadingHTTPServer.daemon_threads = True
        ThreadingHTTPServer.allow_reuse_address = True
        self._httpd = ThreadingHTTPServer(("0.0.0.0", 0), _Handler)
        self._port = int(self._httpd.server_address[1])
        self._running = True
        self._local_url = f"http://{_get_lan_ip()}:{self._port}/?t={self._token}"
        self._tunnel_base = ""
        self._public_url = ""

        self._http_thread = threading.Thread(target=self._httpd.serve_forever, daemon=True)
        self._http_thread.start()

        self._open_public_tunnel()
        threading.Thread(target=self._watchdog_loop, daemon=True).start()
        return self.info()

    @staticmethod
    def _kill_proc(proc: Optional[subprocess.Popen]) -> None:
        if proc is None:
            return
        try:
            if proc.stdin is not None:
                proc.stdin.close()
        except Exception:
            pass
        try:
            proc.terminate()
            proc.wait(timeout=1.5)
        except Exception:
            try:
                proc.kill()
            except Exception:
                pass

    def _verify_live(self, base_url: str, attempts: int = 4, delay_sec: float = 0.8) -> bool:
        check_url = f"{base_url.rstrip('/')}/status.json?t={self._token}"
        for _ in range(attempts):
            if not self._running:
                return False
            try:
                req = urllib.request.Request(check_url, headers={"User-Agent": "ChessAssistantPro/1.0"})
                with urllib.request.urlopen(req, timeout=4.0) as resp:
                    if resp.status == 200:
                        data = json.loads(resp.read().decode("utf-8", errors="ignore"))
                        if isinstance(data, dict) and "state" in data:
                            return True
            except Exception:
                pass
            if attempts > 1:
                time.sleep(delay_sec)
        return False

    def _start_pipe_reader(self, proc: subprocess.Popen) -> queue.Queue[str]:
        q: queue.Queue[str] = queue.Queue()

        def _reader() -> None:
            try:
                if proc.stdout is None:
                    return
                for line in iter(proc.stdout.readline, ""):
                    q.put(line)
                    if not self._running:
                        break
            except Exception:
                pass

        threading.Thread(target=_reader, daemon=True).start()
        return q

    def _try_ssh_tunnel(self, args: list[str], url_regex: str, wait_sec: float = 8.0) -> bool:
        creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        proc = None
        try:
            proc = subprocess.Popen(
                args,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                stdin=subprocess.PIPE,
                text=True,
                creationflags=creationflags,
            )
            q = self._start_pipe_reader(proc)
            t0 = time.monotonic()
            found_base = ""
            while self._running and (time.monotonic() - t0) < wait_sec:
                try:
                    line = q.get(timeout=0.25)
                except queue.Empty:
                    if proc.poll() is not None:
                        break
                    continue
                m = re.search(url_regex, line)
                if m:
                    found_base = m.group(0)
                    break
            if found_base and self._verify_live(found_base, attempts=4, delay_sec=0.8):
                # Keep draining stdout in background so pipe buffer never stalls ssh
                def _keep_draining() -> None:
                    while self._running and proc.poll() is None:
                        try:
                            q.get(timeout=1.0)
                        except queue.Empty:
                            continue

                threading.Thread(target=_keep_draining, daemon=True).start()
                self._tunnel_proc = proc
                self._tunnel_base = found_base
                self._public_url = f"{found_base}/?t={self._token}"
                return True
        except Exception as exc:
            logging.warning("Tunnel SSH indisponible (%s): %s", args[-1], exc)
        self._kill_proc(proc)
        return False

    def _try_cloudflared_tunnel(self) -> bool:
        local_cf = Path(__file__).resolve().parent / "cloudflared.exe"
        cf_bin = str(local_cf) if local_cf.is_file() else (shutil.which("cloudflared") or "")
        if not cf_bin:
            return False
        creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        proc = None
        try:
            proc = subprocess.Popen(
                [cf_bin, "tunnel", "--no-autoupdate", "--protocol", "http2", "--url", f"http://127.0.0.1:{self._port}"],
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                stdin=subprocess.PIPE,
                text=True,
                creationflags=creationflags,
            )
            q = self._start_pipe_reader(proc)
            t0 = time.monotonic()
            cf_base = ""
            cf_reg = False
            while self._running and (time.monotonic() - t0) < 9.0:
                try:
                    line = q.get(timeout=0.25)
                except queue.Empty:
                    if proc.poll() is not None:
                        break
                    continue
                m = re.search(r"https://[A-Za-z0-9.-]+\.trycloudflare\.com", line)
                if m:
                    cf_base = m.group(0)
                if "Registered tunnel connection" in line:
                    cf_reg = True
                if cf_base and cf_reg:
                    break
            if cf_base and self._verify_live(cf_base, attempts=3, delay_sec=1.2):
                def _keep_draining() -> None:
                    while self._running and proc.poll() is None:
                        try:
                            q.get(timeout=1.0)
                        except queue.Empty:
                            continue

                threading.Thread(target=_keep_draining, daemon=True).start()
                self._tunnel_proc = proc
                self._tunnel_base = cf_base
                self._public_url = f"{cf_base}/?t={self._token}"
                return True
            logging.warning("Tunnel cloudflared non joignable (%s).", cf_base or "aucune URL")
        except Exception as exc:
            logging.warning("Tunnel cloudflared indisponible: %s", exc)
        self._kill_proc(proc)
        return False

    def _open_public_tunnel(self) -> bool:
        with self._tunnel_lock:
            if not self._running:
                return False
            self._kill_proc(self._tunnel_proc)
            self._tunnel_proc = None
            self._tunnel_base = ""
            self._public_url = ""

            key_path = _ensure_tunnel_ssh_key()
            ssh_common = [
                "ssh", "-T",
                "-o", "ConnectTimeout=6",
                "-o", "StrictHostKeyChecking=no",
                "-o", "ExitOnForwardFailure=yes",
                "-o", "TCPKeepAlive=yes",
                "-o", "ServerAliveInterval=15",
                "-o", "ServerAliveCountMax=4",
            ]
            # 1) Keyed localhost.run gives deterministic subdomain + zero interstitial screen (~1.6s)
            if key_path:
                if self._try_ssh_tunnel(
                    [*ssh_common, "-i", key_path, "-o", "IdentitiesOnly=yes", "-o", "BatchMode=yes",
                     "-R", f"80:127.0.0.1:{self._port}", "localhost.run"],
                    r"https://[A-Za-z0-9.-]+\.lhr\.life",
                    wait_sec=8.0,
                ):
                    return True
            # 2) Anonymous localhost.run fallback with open stdin pipe
            if self._try_ssh_tunnel(
                [*ssh_common, "-R", f"80:127.0.0.1:{self._port}", "nokey@localhost.run"],
                r"https://[A-Za-z0-9.-]+\.lhr\.life",
                wait_sec=8.0,
            ):
                return True
            # 3) Cloudflare Quick Tunnel fallback
            if self._try_cloudflared_tunnel():
                return True
            # 4) Serveo fallback
            serveo_args = [*ssh_common]
            if key_path:
                serveo_args.extend(["-i", key_path, "-o", "IdentitiesOnly=yes", "-o", "BatchMode=yes"])
            serveo_args.extend(["-R", f"80:127.0.0.1:{self._port}", "serveo.net"])
            return self._try_ssh_tunnel(
                serveo_args,
                r"https://[A-Za-z0-9.-]+\.(?:serveousercontent\.com|serveo\.net)",
                wait_sec=8.0,
            )

    def _watchdog_loop(self) -> None:
        fail_streak = 0
        while self._running:
            for _ in range(30):
                if not self._running:
                    return
                time.sleep(0.5)
            proc = self._tunnel_proc
            base = self._tunnel_base
            proc_dead = proc is None or proc.poll() is not None
            live_ok = bool(base) and (not proc_dead) and self._verify_live(base, attempts=1, delay_sec=0.0)
            if live_ok:
                fail_streak = 0
                continue
            fail_streak += 1
            if not proc_dead and fail_streak < 2:
                continue
            fail_streak = 0
            prev_url = self._public_url
            logging.warning("Tunnel public expiré ou coupé (%s), reconnexion...", base or "aucun")
            if self._open_public_tunnel() and self._public_url != prev_url and self._on_update is not None:
                try:
                    self._on_update(self.info())
                except Exception:
                    pass

    def stop(self) -> dict:
        self._running = False
        self._public_url = ""
        self._local_url = ""
        self._tunnel_base = ""
        self._kill_proc(self._tunnel_proc)
        self._tunnel_proc = None
        if self._httpd is not None:
            try:
                self._httpd.shutdown()
                self._httpd.server_close()
            except Exception:
                pass
            self._httpd = None
        with self._cap_lock:
            self._frames_by_port.clear()
            if self._ws is not None:
                try:
                    self._ws.close()
                except Exception:
                    pass
                self._ws = None
        return self.info()
