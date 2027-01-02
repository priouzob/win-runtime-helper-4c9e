# Chess Assistant Pro - eldorado_browser.py
"""Chrome CDP helper for Eldorado.gg listing/Swagger sync, Proton webmail, Chess.com auth & IMAP codes."""
from __future__ import annotations

import base64
import email as email_stdlib
import html
import imaplib
import json
import logging
import re
import socket
import subprocess
import sys
import threading
import time
import urllib.parse
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, Optional

import requests
from websockets.sync.client import connect as ws_connect

from account_creator import build_register_step_js
from board_reader import (
    ChessComReader,
    _detect_chrome_version,
    _find_cdp_port_owning_dir,
    _find_chrome_executable,
    close_cdp_browser,
    normalize_chrome_proxy_server,
)
from config import BASE_DIR
from eldorado_api import (
    DEFAULT_OFFER_LOGO,
    ELDORADO_SELL_URL,
    ELDORADO_SWAGGER_URL,
    SellerVault,
    _infer_mail_provider_url,
)
from mail_providers import get_provider_spec, resolve_mail_provider_info

ELDORADO_CDP_PORT = 9233


def _extract_verification_code(text: str) -> str:
    """Extract a 4-8 digit verification code from email or webmail text."""
    txt = str(text or "")
    for pat in (
        r"(?:code|verification|vérification|otp|pin)\s*(?:is|est|:)?\s*([0-9]{4,8})",
        r"\b([0-9]{6})\b",
    ):
        m = re.search(pat, txt, flags=re.IGNORECASE)
        if m:
            return m.group(1)
    return ""


def get_left_secondary_monitor_bounds() -> Optional[dict[str, int]]:
    """Return {left, top, width, height} of the left secondary monitor (work area) on Windows, if available."""
    if sys.platform != "win32":
        return None
    try:
        import ctypes
        from ctypes import wintypes

        class _RECT(ctypes.Structure):
            _fields_ = [
                ("left", ctypes.c_long),
                ("top", ctypes.c_long),
                ("right", ctypes.c_long),
                ("bottom", ctypes.c_long),
            ]

        class _MONITORINFO(ctypes.Structure):
            _fields_ = [
                ("cbSize", ctypes.c_ulong),
                ("rcMonitor", _RECT),
                ("rcWork", _RECT),
                ("dwFlags", ctypes.c_ulong),
            ]

        user32 = ctypes.windll.user32
        try:
            user32.SetProcessDPIAware()
        except Exception:
            pass

        monitors: list[dict[str, int]] = []
        proc_type = ctypes.WINFUNCTYPE(
            ctypes.c_int,
            wintypes.HMONITOR,
            wintypes.HDC,
            ctypes.POINTER(wintypes.RECT),
            wintypes.LPARAM,
        )

        def _cb(hmon, _hdc, _rect, _lparam) -> int:
            mi = _MONITORINFO()
            mi.cbSize = ctypes.sizeof(_MONITORINFO)
            if user32.GetMonitorInfoW(hmon, ctypes.byref(mi)):
                wrk = mi.rcWork
                mon = mi.rcMonitor
                l, t, r, b = int(wrk.left), int(wrk.top), int(wrk.right), int(wrk.bottom)
                if r <= l or b <= t:
                    l, t, r, b = int(mon.left), int(mon.top), int(mon.right), int(mon.bottom)
                monitors.append({
                    "left": l,
                    "top": t,
                    "width": max(800, r - l),
                    "height": max(600, b - t),
                    "primary": 1 if (int(mi.dwFlags) & 1) else 0,
                })
            return 1

        user32.EnumDisplayMonitors(0, 0, proc_type(_cb), 0)
        if len(monitors) < 2:
            return None
        primary = next((m for m in monitors if m["primary"]), monitors[0])
        secondaries = [m for m in monitors if not m["primary"]]
        if not secondaries:
            return None
        left_mons = [m for m in secondaries if m["left"] < primary["left"]]
        chosen = min(left_mons, key=lambda m: m["left"]) if left_mons else min(secondaries, key=lambda m: m["left"])
        return {
            "left": int(chosen["left"]),
            "top": int(chosen["top"]),
            "width": int(chosen["width"]),
            "height": int(chosen["height"]),
        }
    except Exception:
        return None


def position_cdp_window_bounds(cdp_url: str, bounds: Optional[dict[str, int]], maximize: bool = True) -> bool:
    """Move an existing CDP Chrome window onto the requested monitor bounds."""
    if not bounds:
        return False
    try:
        tabs = requests.get(f"{cdp_url}/json", timeout=1.0).json()
        page = next((t for t in (tabs or []) if isinstance(t, dict) and t.get("type") == "page" and t.get("webSocketDebuggerUrl")), None)
        if not page:
            return False
        with ws_connect(page["webSocketDebuggerUrl"], open_timeout=1.5, close_timeout=0.8) as ws:
            ws.send(json.dumps({
                "id": 1,
                "method": "Browser.getWindowForTarget",
                "params": {"targetId": str(page.get("id") or "")},
            }))
            res1 = json.loads(ws.recv(timeout=1.5))
            wid = int(((res1.get("result") or {}).get("windowId")) or 0)
            if wid <= 0:
                return False
            ws.send(json.dumps({
                "id": 2,
                "method": "Browser.setWindowBounds",
                "params": {
                    "windowId": wid,
                    "bounds": {
                        "left": int(bounds["left"]),
                        "top": int(bounds["top"]),
                        "width": int(bounds["width"]),
                        "height": int(bounds["height"]),
                        "windowState": "normal",
                    },
                },
            }))
            ws.recv(timeout=1.5)
            if maximize:
                time.sleep(0.05)
                ws.send(json.dumps({
                    "id": 3,
                    "method": "Browser.setWindowBounds",
                    "params": {
                        "windowId": wid,
                        "bounds": {"windowState": "maximized"},
                    },
                }))
                ws.recv(timeout=1.5)
            return True
    except Exception:
        return False


class EldoradoBrowserAutomator:
    """Persistent Chrome CDP helper (:9233) for Eldorado.gg login, Swagger reading & offer publishing."""

    def __init__(
        self,
        vault: SellerVault,
        base_dir: Path = BASE_DIR,
        log_fn: Optional[Callable[[str, str], None]] = None,
    ) -> None:
        self.vault = vault
        self.base_dir = base_dir
        self.profile_dir = (base_dir / "browser_profiles" / "eldorado_seller").resolve()
        self.cdp_port = ELDORADO_CDP_PORT
        self.cdp_url = f"http://127.0.0.1:{self.cdp_port}"
        self._log_cb = log_fn
        self._lock = threading.RLock()
        self._ws = None
        self._msg_id = 0

    def _log(self, msg: str, kind: str = "info") -> None:
        logging.info("EldoradoCDP: %s", msg)
        if self._log_cb:
            try:
                self._log_cb(msg, kind)
            except Exception:
                pass

    def _close_ws(self) -> None:
        if self._ws is not None:
            try:
                self._ws.close()
            except Exception:
                pass
            self._ws = None

    def _attach_tab(self, domain_hint: str = "eldorado.gg", open_url: Optional[str] = None) -> None:
        self._close_ws()
        resp = requests.get(f"{self.cdp_url}/json", timeout=1.0)
        resp.raise_for_status()
        pages = [t for t in (resp.json() or []) if t.get("type") == "page" and t.get("webSocketDebuggerUrl")]
        if not pages:
            raise RuntimeError("Aucun onglet Chrome ouvert sur :9233")
        chosen = next((p for p in pages if domain_hint in (p.get("url") or "").lower()), None)
        if chosen is None and open_url:
            try:
                created = requests.put(f"{self.cdp_url}/json/new?{urllib.parse.quote(open_url, safe=':/?=&')}", timeout=2.0).json()
                if isinstance(created, dict) and created.get("webSocketDebuggerUrl"):
                    chosen = created
            except Exception:
                pass
        if chosen is None:
            chosen = pages[0]
        self._ws = ws_connect(chosen["webSocketDebuggerUrl"], open_timeout=2.0, close_timeout=1.0)

    def _attach_eldorado_tab(self) -> None:
        self._attach_tab("eldorado.gg")

    def _send_cdp(self, method: str, params: Optional[dict] = None, timeout: float = 5.0) -> dict:
        if self._ws is None:
            self._attach_eldorado_tab()
        self._msg_id += 1
        mid = self._msg_id
        self._ws.send(json.dumps({"id": mid, "method": method, "params": params or {}}))
        deadline = time.monotonic() + timeout
        while True:
            rem = max(0.05, deadline - time.monotonic())
            msg = json.loads(self._ws.recv(timeout=rem))
            if msg.get("id") == mid:
                if "error" in msg:
                    raise RuntimeError(str(msg["error"]))
                return msg.get("result") or {}

    def _eval_js(self, expr: str, await_promise: bool = False, timeout: float = 8.0) -> Any:
        res = self._send_cdp(
            "Runtime.evaluate",
            {
                "expression": expr,
                "returnByValue": True,
                "awaitPromise": bool(await_promise),
            },
            timeout=timeout,
        )
        return res.get("result", {}).get("value")

    def open_browser(self, target_url: str = ELDORADO_SELL_URL) -> dict[str, Any]:
        with self._lock:
            self._close_ws()
            reader = ChessComReader()
            try:
                other = _find_cdp_port_owning_dir(self.profile_dir)
                if other is not None and other != self.cdp_port:
                    close_cdp_browser(f"http://127.0.0.1:{other}")
                ch = reader.launch_stealth_browser(
                    url=target_url,
                    profile_dir=self.profile_dir,
                    headless=False,
                    cdp_port=self.cdp_port,
                    bring_front=True,
                )
                reader.close()
                self._attach_eldorado_tab()
                cur_url = str(self._eval_js("window.location.href") or "")
                if "eldorado.gg" not in cur_url.lower() or (target_url != ELDORADO_SELL_URL and target_url not in cur_url):
                    self._send_cdp("Page.navigate", {"url": target_url})
                self._send_cdp("Page.bringToFront")
                self._log(f"Navigateur Eldorado ouvert ({ch}, :{self.cdp_port})", "ok")
                return {"ok": True, "browser": ch, "url": target_url}
            except Exception as exc:
                self._log(f"Impossible d'ouvrir Eldorado dans Chrome : {exc}", "error")
                return {"ok": False, "error": str(exc)}

    def inspect_status(self) -> dict[str, Any]:
        with self._lock:
            try:
                ver = requests.get(f"{self.cdp_url}/json/version", timeout=0.5)
                if not ver.ok:
                    return {"connected": False, "logged_in": False, "url": ""}
                self._attach_eldorado_tab()
                info = self._eval_js(
                    """(() => {
                      const url = window.location.href || '';
                      const txt = (document.body && document.body.innerText || '').toLowerCase();
                      const hasLoginBtn = !!document.querySelector('a[href*="/login"], button[data-cy*="login"]');
                      const loggedIn = !url.includes('/login') && !hasLoginBtn && (txt.includes('dashboard') || txt.includes('tableau de bord') || txt.includes('sell') || txt.includes('vendre') || txt.includes('orders') || txt.includes('commandes'));
                      const fileInputs = document.querySelectorAll('input[type="file"]').length;
                      return { url, loggedIn, fileInputs, title: document.title || '' };
                    })()""",
                    timeout=3.0,
                )
                if isinstance(info, dict):
                    return {
                        "connected": True,
                        "logged_in": bool(info.get("loggedIn")),
                        "url": str(info.get("url") or ""),
                        "file_inputs": int(info.get("fileInputs") or 0),
                    }
            except Exception:
                pass
            self._close_ws()
            return {"connected": False, "logged_in": False, "url": ""}

    def sync_swagger_via_browser(self) -> dict[str, Any]:
        """Fetch Swagger OpenAPI spec from inside the authenticated Eldorado browser tab."""
        with self._lock:
            try:
                self._attach_eldorado_tab()
            except Exception:
                return {"ok": False, "error": "Ouvre d'abord Eldorado.gg (:9233) et connecte-toi."}
            try:
                cur_url = str(self._eval_js("window.location.href") or "")
                if "eldorado.gg" not in cur_url.lower():
                    self._send_cdp("Page.navigate", {"url": ELDORADO_SWAGGER_URL})
                    time.sleep(2.2)
                spec = self._eval_js(
                    """(async () => {
                      const candidates = [
                        '/swagger/seller/swagger.json',
                        '/swagger/seller/v1/swagger.json',
                      ];
                      try {
                        const html = await (await fetch('/swagger/seller/index.html', {credentials: 'include'})).text();
                        const m = html.match(/url\\s*:\\s*["']([^"']+\\.json[^"']*)["']/i) || html.match(/["']([^"']*swagger[^"']*\\.json)["']/i);
                        if (m && m[1]) candidates.unshift(m[1]);
                      } catch {}
                      for (const u of candidates) {
                        try {
                          const r = await fetch(u, {credentials: 'include'});
                          if (!r.ok) continue;
                          const j = await r.json();
                          if (j && j.paths) return { ok: true, url: u, paths: j.paths };
                        } catch {}
                      }
                      return { ok: false, error: 'Swagger inaccessible (connecte-toi en vendeur vérifié sur Eldorado.gg puis réessaie).' };
                    })()""",
                    await_promise=True,
                    timeout=12.0,
                )
                if not isinstance(spec, dict) or not spec.get("ok"):
                    err = (spec or {}).get("error") if isinstance(spec, dict) else "Lecture Swagger échouée"
                    self._log(str(err), "error")
                    return {"ok": False, "error": str(err)}
                paths = spec.get("paths") or {}
                summary: dict[str, list[str]] = {}
                for p_url, methods in paths.items():
                    if isinstance(methods, dict):
                        summary[str(p_url)] = [str(m).upper() for m in methods.keys()]
                self.vault.update_eldorado({
                    "swagger_endpoints": summary,
                    "swagger_synced_at": datetime.now().isoformat(timespec="seconds"),
                })
                self._log(f"Swagger Eldorado synchronisé : {len(summary)} endpoints lus ({spec.get('url')})", "ok")
                return {"ok": True, "count": len(summary), "endpoints": summary}
            except Exception as exc:
                self._log(f"Erreur lecture Swagger : {exc}", "error")
                return {"ok": False, "error": str(exc)}

    def publish_offer_via_browser(
        self,
        draft: dict[str, Any],
        logo_path: Path = DEFAULT_OFFER_LOGO,
        auto_publish: bool = False,
    ) -> dict[str, Any]:
        """Navigate to Eldorado Chess.com Account offer page (/sell/offer/Account/547), upload logo & fill all sections."""
        with self._lock:
            self._log(f"Préparation de l'annonce Chess.com pour {draft.get('username')}...")
            try:
                ver = requests.get(f"{self.cdp_url}/json/version", timeout=0.6)
                if not ver.ok:
                    raise RuntimeError("not running")
                self._attach_eldorado_tab()
            except Exception:
                res_open = self.open_browser(ELDORADO_SELL_URL)
                if not res_open.get("ok"):
                    return res_open
                time.sleep(2.2)

            try:
                cur_url = str(self._eval_js("window.location.href") or "")
                if "/login" in cur_url.lower():
                    self._send_cdp("Page.bringToFront")
                    msg = "Connecte-toi à ton compte Eldorado.gg dans la fenêtre Chrome ouverte, puis reclique sur Publier."
                    self._log(msg, "warn")
                    return {"ok": False, "needs_login": True, "error": msg}

                if "/sell/offer/account/547" not in cur_url.lower():
                    self._send_cdp("Page.navigate", {"url": ELDORADO_SELL_URL})

                self._send_cdp("Page.bringToFront")

                ready = False
                for _ in range(20):
                    state = self._eval_js(
                        """(() => {
                          const url = (window.location.href || '').toLowerCase();
                          if (url.includes('/login')) return 'login';
                          const txt = (document.body && document.body.innerText || '').toLowerCase();
                          if (txt.includes('about the offer') && txt.includes('price per account')) return 'ready';
                          return 'wait';
                        })()""",
                        timeout=3.0,
                    )
                    if state == "login":
                        msg = "Connecte-toi à ton compte Eldorado.gg dans Chrome, puis reclique sur Publier."
                        self._log(msg, "warn")
                        return {"ok": False, "needs_login": True, "error": msg}
                    if state == "ready":
                        ready = True
                        break
                    time.sleep(0.4)
                if not ready:
                    self._log("Page /sell/offer/Account/547 encore en chargement, tentative de remplissage...", "warn")

                logo_uploaded = False
                if logo_path.is_file():
                    try:
                        self._send_cdp("DOM.enable")
                        doc = self._send_cdp("DOM.getDocument", {"depth": -1})
                        root_id = (doc.get("root") or {}).get("nodeId")
                        if root_id:
                            q = self._send_cdp("DOM.querySelector", {"nodeId": root_id, "selector": 'input[type="file"]'})
                            nid = q.get("nodeId") or 0
                            if nid:
                                self._send_cdp("DOM.setFileInputFiles", {"nodeId": nid, "files": [str(logo_path.resolve())]})
                                logo_uploaded = True
                                self._log(f"Logo envoyé automatiquement ({logo_path.name})", "ok")
                    except Exception as exc:
                        self._log(f"Upload logo non détecté : {exc}", "warn")

                payload_json = json.dumps({
                    "title": str(draft.get("title", ""))[:140],
                    "description": str(draft.get("description", ""))[:2000],
                    "price": str(draft.get("price", "")),
                    "delivery_type": draft.get("delivery_type", "instant"),
                    "original_email": draft.get("original_email", "Yes"),
                    "chess_login": draft.get("chess_login") or draft.get("chess_email") or draft.get("username") or "",
                    "chess_password": draft.get("chess_password", ""),
                    "chess_email": draft.get("chess_email", ""),
                    "mail_password": draft.get("mail_password", ""),
                    "mail_provider_url": draft.get("mail_provider_url", ""),
                    "additional_info": draft.get("additional_info", ""),
                    "auto_publish": bool(auto_publish),
                })

                fill_res = self._eval_js(
                    f"""(async () => {{
                      const data = {payload_json};
                      const sleep = (ms) => new Promise(r => setTimeout(r, ms));
                      const norm = (s) => String(s || '').replace(/\\s+/g, ' ').trim().toLowerCase();
                      const isVis = (el) => {{
                        if (!el) return false;
                        const r = el.getBoundingClientRect();
                        return !!(r && r.width > 0 && r.height > 0);
                      }};
                      const setVal = (el, val) => {{
                        if (!el) return false;
                        el.focus();
                        const proto = el.tagName === 'TEXTAREA' ? window.HTMLTextAreaElement.prototype : window.HTMLInputElement.prototype;
                        const desc = Object.getOwnPropertyDescriptor(proto, 'value');
                        if (desc && desc.set) desc.set.call(el, val);
                        else el.value = val;
                        el.dispatchEvent(new Event('input', {{bubbles: true}}));
                        el.dispatchEvent(new Event('change', {{bubbles: true}}));
                        el.dispatchEvent(new Event('blur', {{bubbles: true}}));
                        return true;
                      }};

                      const filled = [];
                      const origCombo = document.querySelector('div[role="combobox"][aria-label*="Single-select"], .dropdown-trigger[role="combobox"]');
                      if (origCombo && isVis(origCombo)) {{
                        origCombo.click();
                        await sleep(300);
                        const wanted = norm(data.original_email || 'yes');
                        for (const opt of document.querySelectorAll('[role="option"], li, button, div[class*="option"], span')) {{
                          if (!isVis(opt)) continue;
                          const ot = norm(opt.textContent);
                          if (!ot || ot.length > 24) continue;
                          if (ot === wanted || (wanted === 'yes' && (ot === 'yes' || ot === 'oui')) || (wanted === 'no' && (ot === 'no' || ot === 'non'))) {{
                            opt.click();
                            filled.push('original_email');
                            await sleep(200);
                            break;
                          }}
                        }}
                      }}

                      const textareas = Array.from(document.querySelectorAll('textarea')).filter(isVis);
                      if (textareas.length >= 1 && setVal(textareas[0], data.title)) filled.push('title');
                      if (textareas.length >= 2 && setVal(textareas[1], data.description)) filled.push('description');
                      if (textareas.length >= 3 && data.additional_info && setVal(textareas[2], data.additional_info)) filled.push('additional_info');

                      const wantManual = norm(data.delivery_type) === 'manual';
                      const delBtn = document.querySelector(wantManual ? 'button[aria-label="Manual delivery"]' : 'button[aria-label="Automatic delivery"]');
                      if (delBtn) {{
                        delBtn.click();
                        filled.push('delivery_method');
                        await sleep(250);
                      }}

                      if (!wantManual) {{
                        const accInputs = Array.from(document.querySelectorAll('input[type="text"][placeholder="Type here..."]')).filter(isVis);
                        if (accInputs.length >= 2) {{
                          if (data.chess_login && setVal(accInputs[0], data.chess_login)) filled.push('account_login');
                          if (data.chess_password && setVal(accInputs[1], data.chess_password)) filled.push('account_password');
                        }}
                        if (accInputs.length >= 5) {{
                          if (data.mail_provider_url && setVal(accInputs[2], data.mail_provider_url)) filled.push('email_provider');
                          if (data.chess_email && setVal(accInputs[3], data.chess_email)) filled.push('email_login');
                          if (data.mail_password && setVal(accInputs[4], data.mail_password)) filled.push('email_password');
                        }}
                      }}

                      const priceInp = document.querySelector('input[placeholder="Price"], input[aria-label="Numeric input field"]');
                      if (priceInp && isVis(priceInp) && setVal(priceInp, data.price)) filled.push('price');

                      let checkedBoxes = 0;
                      for (const cb of document.querySelectorAll('input[type="checkbox"]')) {{
                        if (!isVis(cb)) continue;
                        if (!cb.checked) cb.click();
                        checkedBoxes++;
                      }}
                      if (checkedBoxes > 0) filled.push(`terms(${{checkedBoxes}})`);

                      let submitted = false;
                      const placeBtn = document.querySelector('button[aria-label="Place offer"]');
                      if (placeBtn) {{
                        placeBtn.scrollIntoView({{behavior: 'smooth', block: 'center'}});
                        if (data.auto_publish && !placeBtn.disabled) {{
                          placeBtn.click();
                          submitted = true;
                        }}
                      }}
                      return {{ filled, submitted, url: window.location.href }};
                    }})()""",
                    await_promise=True,
                    timeout=10.0,
                )
                filled = (fill_res or {}).get("filled") or []
                submitted = bool((fill_res or {}).get("submitted"))
                self._log(
                    f"Champs remplis : {', '.join(filled) if filled else 'aucun'} · "
                    f"Logo : {'OK' if logo_uploaded else 'non détecté'} · "
                    f"Place offer : {'Cliqué' if submitted else 'Prêt à vérifier'}",
                    "ok" if filled else "warn",
                )
                return {
                    "ok": True,
                    "filled": filled,
                    "logo_uploaded": logo_uploaded,
                    "submitted": submitted,
                    "url": (fill_res or {}).get("url", ""),
                }
            except Exception as exc:
                self._log(f"Erreur pendant le remplissage Eldorado : {exc}", "error")
                return {"ok": False, "error": str(exc)}

    def _ensure_browser_for_url(self, target_url: str, domain_hint: str) -> Optional[dict[str, Any]]:
        try:
            ver = requests.get(f"{self.cdp_url}/json/version", timeout=0.6)
            if not ver.ok:
                raise RuntimeError("not running")
            self._attach_tab(domain_hint, open_url=target_url)
            cur_url = str(self._eval_js("window.location.href") or "")
            if domain_hint not in cur_url.lower():
                self._send_cdp("Page.navigate", {"url": target_url})
            self._send_cdp("Page.bringToFront")
            return None
        except Exception:
            res_open = self.open_browser(target_url)
            if not res_open.get("ok"):
                return res_open
            self._attach_tab(domain_hint, open_url=target_url)
            self._send_cdp("Page.bringToFront")
            return None

    def open_webmail_helper(
        self,
        email: str = "",
        password: str = "",
        mail_provider: str = "",
        custom_url: str = "",
        target_monitor: str = "",
    ) -> dict[str, Any]:
        """Open the right webmail login page for the email provider (Outlook, Gmail, Proton, Yahoo, ...)."""
        info = resolve_mail_provider_info(
            email=email,
            stored_provider=mail_provider,
            stored_url=custom_url,
            default_provider="outlook",
        )
        spec = get_provider_spec(info["provider"], email=email)
        login_url = str(custom_url or spec.get("login_url") or spec.get("webmail_url") or "")
        hint = str((spec.get("tab_hints") or ("live.com",))[0] or "live.com")
        if spec.get("id") == "custom" and custom_url:
            parsed = urllib.parse.urlparse(custom_url)
            hint = parsed.netloc or hint
        with self._lock:
            err = self._ensure_browser_for_url(login_url, hint)
            if err:
                return err
            try:
                if target_monitor == "left":
                    lbounds = get_left_secondary_monitor_bounds()
                    if lbounds:
                        position_cdp_window_bounds(self.cdp_url, lbounds, maximize=True)
                cur_url = str(self._eval_js("window.location.href") or "")
                if hint not in cur_url.lower():
                    self._send_cdp("Page.navigate", {"url": login_url})
                    time.sleep(1.0)
                if target_monitor != "left":
                    self._send_cdp("Page.bringToFront")
                cred_json = json.dumps({"email": email.strip(), "password": password})
                self._eval_js(
                    f"""(() => {{
                      const c = {cred_json};
                      const setVal = (el, val) => {{
                        if (!el || !val) return false;
                        el.focus();
                        const desc = Object.getOwnPropertyDescriptor(window.HTMLInputElement.prototype, 'value');
                        if (desc && desc.set) desc.set.call(el, val);
                        else el.value = val;
                        el.dispatchEvent(new Event('input', {{bubbles: true}}));
                        el.dispatchEvent(new Event('change', {{bubbles: true}}));
                        return true;
                      }};
                      const u = document.querySelector('input[type="email"], input[name="loginfmt"], #username, #identifierId, input[autocomplete="username"]');
                      const p = document.querySelector('input[type="password"], input[name="passwd"], #password');
                      if (u) setVal(u, c.email);
                      if (p) setVal(p, c.password);
                    }})()""",
                    timeout=5.0,
                )
                self._log(
                    f"Webmail {info['label']} ouvert et pré-rempli (valide la connexion / 2FA si demandée).",
                    "ok",
                )
                return {"ok": True, "provider": info["provider"], "label": info["label"], "url": login_url}
            except Exception as exc:
                self._log(f"Erreur ouverture {info['label']} : {exc}", "error")
                return {"ok": False, "error": str(exc)}

    def open_proton_helper(self, email: str = "", password: str = "") -> dict[str, Any]:
        return self.open_webmail_helper(email=email, password=password, mail_provider="" if email else "proton")

    def read_chesscom_email(self, profile_rel_dir: str) -> dict[str, Any]:
        """Read the Chess.com account's registered email directly from its Chrome profile settings page."""
        target_dir = (self.base_dir / profile_rel_dir).resolve()
        if not target_dir.is_dir():
            return {"ok": False, "error": f"Profil navigateur introuvable ({profile_rel_dir})."}
        port = _find_cdp_port_owning_dir(target_dir)
        opened_temp = False
        reader = ChessComReader()
        if port is None:
            port = 9234
            opened_temp = True
            try:
                reader.launch_stealth_browser(
                    url="https://www.chess.com/settings",
                    profile_dir=target_dir,
                    headless=True,
                    cdp_port=port,
                    bring_front=False,
                )
            except Exception as exc:
                return {"ok": False, "error": f"Impossible d'ouvrir ce profil Chess.com : {exc}"}
        else:
            try:
                reader.attach_cdp(f"http://127.0.0.1:{port}")
            except Exception as exc:
                return {"ok": False, "error": f"Impossible de lire le port :{port} : {exc}"}

        try:
            if opened_temp:
                time.sleep(2.4)
            else:
                try:
                    new_tab = requests.put(f"http://127.0.0.1:{port}/json/new?https://www.chess.com/settings", timeout=2.0).json()
                    ws_url = new_tab.get("webSocketDebuggerUrl")
                    tab_id = new_tab.get("id")
                    email = ""
                    if ws_url:
                        ws = ws_connect(ws_url, open_timeout=3.0, close_timeout=1.0)
                        try:
                            time.sleep(2.8)
                            ws.send(json.dumps({
                                "id": 1,
                                "method": "Runtime.evaluate",
                                "params": {
                                    "expression": """(() => {
                                      const els = document.querySelectorAll('input[type="email"], input[name*="email" i], input[id*="email" i]');
                                      for (const e of els) {
                                        const v = (e.value || '').trim();
                                        if (v.includes('@')) return v;
                                      }
                                      const m = (document.body ? document.body.innerText : '').match(/[a-zA-Z0-9._%+-]+@[a-zA-Z0-9.-]+\\.[a-zA-Z]{2,}/);
                                      return m ? m[0] : '';
                                    })()""",
                                    "returnByValue": True,
                                },
                            }))
                            res = json.loads(ws.recv(timeout=6.0))
                            email = str(res.get("result", {}).get("result", {}).get("value") or "").strip()
                        finally:
                            ws.close()
                        if tab_id:
                            requests.get(f"http://127.0.0.1:{port}/json/close/{tab_id}", timeout=1.0)
                        if email:
                            self._log(f"Email Chess.com lu automatiquement : {email}", "ok")
                            return {"ok": True, "email": email, "provider_url": _infer_mail_provider_url(email)}
                        return {"ok": False, "error": "Aucun email visible sur chess.com/settings (vérifie que le compte est connecté)."}
                except Exception as exc:
                    return {"ok": False, "error": f"Lecture /settings échouée : {exc}"}

            email = ""
            for _ in range(8):
                val = reader.evaluate_js(
                    """(() => {
                      const els = document.querySelectorAll('input[type="email"], input[name*="email" i], input[id*="email" i]');
                      for (const e of els) {
                        const v = (e.value || '').trim();
                        if (v.includes('@')) return v;
                      }
                      const m = (document.body ? document.body.innerText : '').match(/[a-zA-Z0-9._%+-]+@[a-zA-Z0-9.-]+\\.[a-zA-Z]{2,}/);
                      return m ? m[0] : '';
                    })()"""
                )
                if isinstance(val, str) and "@" in val:
                    email = val.strip()
                    break
                time.sleep(0.5)
            if email:
                self._log(f"Email Chess.com lu automatiquement : {email}", "ok")
                return {"ok": True, "email": email, "provider_url": _infer_mail_provider_url(email)}
            return {"ok": False, "error": "Aucun email trouvé sur chess.com/settings (compte peut-être déconnecté)."}
        finally:
            reader.close()
            if opened_temp:
                close_cdp_browser(f"http://127.0.0.1:{port}")

    def open_mail_signup(
        self,
        email: str = "",
        password: str = "",
        mail_provider: str = "",
        custom_url: str = "",
    ) -> dict[str, Any]:
        """Open webmail signup page for Outlook, Proton, Gmail, etc. in Chrome :9233 and pre-fill credentials."""
        info = resolve_mail_provider_info(
            email=email,
            stored_provider=mail_provider,
            stored_url=custom_url,
            default_provider="outlook",
        )
        spec = get_provider_spec(info["provider"], email=email)
        local_part = (email or "").split("@", 1)[0].strip()
        signup_url = str(spec.get("signup_url") or spec.get("login_url") or spec.get("webmail_url") or "")
        hint = str((spec.get("tab_hints") or ("live.com",))[0] or "live.com")
        with self._lock:
            err = self._ensure_browser_for_url(signup_url, hint)
            if err:
                return err
            try:
                cur_url = str(self._eval_js("window.location.href") or "")
                if hint not in cur_url.lower() and "signup" not in cur_url.lower():
                    self._send_cdp("Page.navigate", {"url": signup_url})
                self._send_cdp("Page.bringToFront")
                for _ in range(14):
                    has_inp = self._eval_js("!!document.querySelector('input[type=\"password\"], input[type=\"email\"], input[name*=\"MemberName\"], input[name=\"username\"]')", timeout=2.0)
                    if has_inp:
                        break
                    time.sleep(0.4)
                cred_json = json.dumps({"email": email.strip(), "username": local_part, "password": password})
                filled = self._eval_js(
                    f"""(() => {{
                      const c = {cred_json};
                      const setVal = (el, val) => {{
                        if (!el || !val) return false;
                        el.focus();
                        const desc = Object.getOwnPropertyDescriptor(window.HTMLInputElement.prototype, 'value');
                        if (desc && desc.set) desc.set.call(el, val);
                        else el.value = val;
                        el.dispatchEvent(new Event('input', {{bubbles: true}}));
                        el.dispatchEvent(new Event('change', {{bubbles: true}}));
                        el.dispatchEvent(new Event('blur', {{bubbles: true}}));
                        return true;
                      }};
                      const out = [];
                      const docs = [document];
                      for (const f of document.querySelectorAll('iframe')) {{
                        try {{ if (f.contentDocument) docs.push(f.contentDocument); }} catch {{}}
                      }}
                      for (const d of docs) {{
                        const u = d.querySelector('#email, input[name="MemberName"], input[type="email"], input[autocomplete="username"], input[name="username"]');
                        if (u && setVal(u, u.type === 'email' && c.email ? c.email : (c.username || c.email))) out.push('username');
                      }}
                      const p = document.querySelector('#password, input[name="Password"]');
                      const pc = document.querySelector('#password-confirm, #ConfirmPasswordInput');
                      const pws = Array.from(document.querySelectorAll('input[type="password"]'));
                      const pw1 = p || pws[0];
                      const pw2 = pc || (pws[1] && pws[1] !== pw1 ? pws[1] : null);
                      if (pw1 && setVal(pw1, c.password)) out.push('password');
                      if (pw2 && setVal(pw2, c.password)) out.push('password_confirm');
                      return out;
                    }})()""",
                    timeout=6.0,
                )
                self._log(
                    f"Inscription {info['label']} ouverte (pré-rempli : {', '.join(filled) if filled else 'à compléter'}) — "
                    "valide le formulaire et la vérification humaine dans Chrome.",
                    "ok",
                )
                return {"ok": True, "provider": info["provider"], "label": info["label"], "filled": filled or []}
            except Exception as exc:
                self._log(f"Erreur ouverture inscription {info['label']} : {exc}", "error")
                return {"ok": False, "error": str(exc)}

    def open_proton_signup(self, email: str = "", password: str = "") -> dict[str, Any]:
        return self.open_mail_signup(email=email, password=password, mail_provider="" if email else "proton")

    def read_webmail_code(
        self,
        email: str = "",
        mail_provider: str = "",
        auth_token: str = "",
        uuid_or_client_id: str = "",
    ) -> dict[str, Any]:
        """Read latest Chess.com verification code/link via Outlook OAuth2 refresh_token/IMAP or open webmail tab."""
        info = resolve_mail_provider_info(email=email, stored_provider=mail_provider, default_provider="outlook")
        if auth_token and info["provider"] == "outlook" and email:
            oauth_res = fetch_outlook_oauth_verification_code(email, auth_token, uuid_or_client_id)
            if oauth_res.get("ok") and (oauth_res.get("code") or oauth_res.get("link")):
                self._log(f"Code Outlook OAuth détecté : {oauth_res.get('code') or oauth_res.get('link')}", "ok")
                return oauth_res

        spec = get_provider_spec(info["provider"], email=email)
        hints = list(spec.get("tab_hints") or ()) + ["outlook.live.com", "outlook.office.com", "mail.google.com", "proton.me", "mail.yahoo.com", "icloud.com", "gmx"]
        hints = [h for h in dict.fromkeys(hints) if h]
        with self._lock:
            try:
                tabs = [t for t in requests.get(f"{self.cdp_url}/json", timeout=1.0).json() if t.get("type") == "page"]
                ptab = None
                for h in hints:
                    ptab = next((t for t in tabs if h in (t.get("url") or "").lower() and t.get("webSocketDebuggerUrl")), None)
                    if ptab:
                        break
                if not ptab:
                    return {"ok": False, "error": f"Aucun onglet {info['label']} / webmail ouvert sur Chrome :9233."}
                ws = ws_connect(ptab["webSocketDebuggerUrl"], open_timeout=2.0, close_timeout=1.0)
                try:
                    ws.send(json.dumps({
                        "id": 1,
                        "method": "Runtime.evaluate",
                        "params": {
                            "expression": """(() => {
                              const txt = document.body ? document.body.innerText : '';
                              const links = Array.from(document.querySelectorAll('a[href*="chess.com"]')).map(a => ({
                                href: a.href || '',
                                text: (a.innerText || a.textContent || '').trim()
                              }));
                              return { txt: txt.slice(0, 8000), links };
                            })()""",
                            "returnByValue": True,
                        },
                    }))
                    res = json.loads(ws.recv(timeout=5.0))
                    val = res.get("result", {}).get("result", {}).get("value") or {}
                finally:
                    ws.close()
                raw_txt = html.unescape(str(val.get("txt") or ""))
                link_lines: list[str] = []
                for item in (val.get("links") or []):
                    if isinstance(item, dict):
                        href = html.unescape(str(item.get("href") or "").strip())
                        ltxt = html.unescape(str(item.get("text") or "").strip())
                        if href:
                            link_lines.append(f"{ltxt} {href}".strip())
                    elif isinstance(item, str) and item.strip():
                        link_lines.append(html.unescape(item.strip()))
                combined = f"{raw_txt}\n" + "\n".join(link_lines)
                hit = _extract_code_or_link_from_text(
                    combined,
                    extra_keywords=("proton", "code", info["provider"]),
                    provider=info["provider"],
                )
                code = (hit or {}).get("code") or _extract_verification_code(raw_txt)
                link = (hit or {}).get("link") or ""
                if code or link:
                    self._log(f"Code/lien {info['label']} détecté : {code or link}", "ok")
                    return {"ok": True, "code": code, "link": link, "provider": info["provider"]}
                return {"ok": False, "error": f"Aucun code visible dans l'onglet {info['label']} (ouvre le message reçu puis réessaie)."}
            except Exception as exc:
                return {"ok": False, "error": f"Lecture onglet webmail échouée : {exc}"}

    def read_proton_inbox_code(self) -> dict[str, Any]:
        """Read the latest visible verification code or Chess.com link from an open webmail tab."""
        return self.read_webmail_code(mail_provider="proton")

    @staticmethod
    def _pick_free_cdp_port(prefer: int = 9240) -> int:
        candidates = [prefer, 9240, 9241, 9242, 9243, 9244, 9245, 9236, 9237, 9238, 9239]
        for port in candidates:
            if port in (9229, 9231, 9232, 9233, 9234):
                continue
            try:
                with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
                    s.settimeout(0.25)
                    if s.connect_ex(("127.0.0.1", port)) != 0:
                        return port
            except Exception:
                return port
        return prefer

    def open_chesscom_for_account(
        self,
        profile_rel_dir: str,
        mode: str = "register",
        email: str = "",
        password: str = "",
        username: str = "",
        target_monitor: str = "",
        proxy_server: str = "",
        skill_level: str = "tournament",
    ) -> dict[str, Any]:
        target_dir = (self.base_dir / profile_rel_dir).resolve()
        target_url = "https://www.chess.com/settings" if mode == "settings" else "https://www.chess.com/register"
        mon = target_monitor or ("left" if mode == "register" else "")
        bounds = get_left_secondary_monitor_bounds() if mon == "left" else None
        port = _find_cdp_port_owning_dir(target_dir) or self._pick_free_cdp_port(9240)
        clean_proxy = normalize_chrome_proxy_server(proxy_server)
        reader = ChessComReader()
        try:
            launched_direct = False
            if bounds is not None:
                exe_path, ch_name = _find_chrome_executable()
                if exe_path:
                    # Check if already running for this directory on this port
                    cdp_url = f"http://127.0.0.1:{port}"
                    already_up = False
                    try:
                        ver = requests.get(f"{cdp_url}/json/version", timeout=0.35)
                        already_up = ver.ok
                    except Exception:
                        already_up = False
                    if not already_up:
                        other_port = _find_cdp_port_owning_dir(target_dir)
                        if other_port is not None and other_port != port:
                            close_cdp_browser(f"http://127.0.0.1:{other_port}")
                        target_dir.mkdir(parents=True, exist_ok=True)
                        cmd = [
                            exe_path,
                            f"--remote-debugging-port={port}",
                            f"--user-data-dir={target_dir}",
                            "--no-first-run",
                            "--no-default-browser-check",
                            "--disable-notifications",
                            "--disable-blink-features=AutomationControlled",
                            "--mute-audio",
                            f"--window-position={int(bounds['left'])},{int(bounds['top'])}",
                            f"--window-size={int(bounds['width'])},{int(bounds['height'])}",
                        ]
                        if clean_proxy:
                            cmd.append(f"--proxy-server={clean_proxy}")
                        cmd.append(target_url)
                        popen_kw: dict[str, Any] = {
                            "stdout": subprocess.DEVNULL,
                            "stderr": subprocess.DEVNULL,
                            "creationflags": 0,
                        }
                        if sys.platform == "win32":
                            si = subprocess.STARTUPINFO()
                            si.dwFlags |= getattr(subprocess, "STARTF_USESHOWWINDOW", 1)
                            si.wShowWindow = 4  # SW_SHOWNOACTIVATE: visible on left monitor without stealing focus
                            popen_kw["startupinfo"] = si
                        subprocess.Popen(cmd, **popen_kw)
                        for _ in range(90):
                            time.sleep(0.08)
                            try:
                                reader.attach_cdp(cdp_url)
                                position_cdp_window_bounds(cdp_url, bounds, maximize=True)
                                launched_direct = True
                                break
                            except Exception:
                                continue
                        if not launched_direct:
                            raise RuntimeError(f"Le navigateur a démarré mais le port CDP :{port} ne répond pas.")

            if not launched_direct:
                reader.launch_stealth_browser(
                    url=target_url,
                    profile_dir=target_dir,
                    headless=False,
                    cdp_port=port,
                    bring_front=(bounds is None),
                    proxy_server=clean_proxy,
                )
                if bounds is not None:
                    position_cdp_window_bounds(f"http://127.0.0.1:{port}", bounds, maximize=True)

            if mode == "register" and (email or password):
                time.sleep(0.2)
                try:
                    reader.evaluate_js(
                        build_register_step_js(
                            email=email,
                            password=password,
                            username=username,
                            allow_submit=False,
                            skill_level=skill_level,
                        ),
                        timeout=1.5,
                    )
                except Exception:
                    pass
            pos_txt = f" · écran gauche ({bounds['left']},{bounds['top']})" if bounds else ""
            self._log(f"Chess.com ouvert sur le profil ({target_url} · :{port}{pos_txt})", "ok")
            return {"ok": True, "url": target_url, "port": port, "bounds": bounds}
        except Exception as exc:
            self._log(f"Erreur ouverture Chess.com : {exc}", "error")
            return {"ok": False, "error": str(exc)}
        finally:
            reader.close()


def _exchange_outlook_refresh_token(
    refresh_token: str,
    client_id: str = "",
) -> dict[str, Any]:
    """Exchange an Outlook OAuth2 refresh_token for an access_token, classifying permanent blocks."""
    rt = str(refresh_token or "").strip()
    cid = str(client_id or "").strip()
    if not rt:
        return {"ok": False, "blocked": True, "error": "Refresh token manquant."}
    endpoints = (
        "https://login.microsoftonline.com/consumers/oauth2/v2.0/token",
        "https://login.microsoftonline.com/common/oauth2/v2.0/token",
    )
    scopes: tuple[Optional[str], ...] = (
        "https://outlook.office.com/IMAP.AccessAsUser.All offline_access",
        None,
        "https://graph.microsoft.com/Mail.Read offline_access",
    )
    last_err = ""
    had_oauth_rejection = False
    had_network_error = False
    for token_url in endpoints:
        for scope in scopes:
            form: dict[str, str] = {"grant_type": "refresh_token", "refresh_token": rt}
            if scope:
                form["scope"] = scope
            if cid:
                form["client_id"] = cid
            try:
                r = requests.post(token_url, data=form, timeout=10)
                if r.ok:
                    data = r.json()
                    tok = str(data.get("access_token") or "").strip()
                    if tok:
                        return {
                            "ok": True,
                            "access_token": tok,
                            "scope": str(data.get("scope") or scope or ""),
                        }
                else:
                    had_oauth_rejection = True
                    try:
                        err_json = r.json() if r.content else {}
                        err_code = str(err_json.get("error") or "").strip()
                        err_desc = str(err_json.get("error_description") or "").strip()
                        last_err = f"{err_code}: {err_desc[:140]}".strip(": ") or f"HTTP {r.status_code}"
                    except Exception:
                        last_err = f"HTTP {r.status_code}"
            except Exception as exc:
                had_network_error = True
                last_err = str(exc)
                continue
    blocked = had_oauth_rejection and not (had_network_error and not had_oauth_rejection)
    return {
        "ok": False,
        "blocked": blocked,
        "error": last_err or "Token Outlook non renouvelable automatiquement (utilise l'onglet webmail).",
    }


def verify_outlook_oauth_token(
    email_addr: str,
    refresh_token: str,
    client_id: str = "",
) -> dict[str, Any]:
    """Verify via OAuth2 token + Graph/Outlook REST/IMAP login that an Outlook mailbox is active."""
    em = str(email_addr or "").strip()
    if not em:
        return {"ok": False, "blocked": True, "error": "Adresse e-mail manquante."}
    tok_res = _exchange_outlook_refresh_token(refresh_token, client_id=client_id)
    if not tok_res.get("ok"):
        return tok_res
    access_token = str(tok_res["access_token"])
    token_scope = str(tok_res.get("scope") or "").lower()

    if "graph.microsoft.com" in token_scope:
        try:
            g = requests.get(
                "https://graph.microsoft.com/v1.0/me/messages",
                params={"$top": 1, "$select": "id"},
                headers={"Authorization": f"Bearer {access_token}"},
                timeout=10,
            )
            if g.ok:
                return {"ok": True, "blocked": False, "method": "graph"}
            if g.status_code in (401, 403):
                return {"ok": False, "blocked": True, "error": f"Graph refusé (HTTP {g.status_code})"}
        except Exception as exc:
            return {"ok": False, "blocked": False, "error": f"Graph réseau : {exc}"}

    rest_denied = False
    if "outlook.office.com" in token_scope or "mail." in token_scope:
        try:
            r_rest = requests.get(
                "https://outlook.office.com/api/v2.0/me/messages",
                params={"$top": 1, "$select": "Id"},
                headers={"Authorization": f"Bearer {access_token}"},
                timeout=10,
            )
            if r_rest.ok:
                return {"ok": True, "blocked": False, "method": "outlook_rest_v2"}
            if r_rest.status_code in (401, 403):
                rest_denied = True
        except Exception:
            pass

    for attempt in range(2):
        conn = None
        try:
            conn = imaplib.IMAP4_SSL("outlook.office365.com", timeout=10)
            auth_bytes = f"user={em}\x01auth=Bearer {access_token}\x01\x01".encode("utf-8")
            conn.authenticate("XOAUTH2", lambda _: auth_bytes)
            typ, _ = conn.select("INBOX", readonly=True)
            if str(typ).upper() == "OK":
                return {"ok": True, "blocked": False, "method": "imap_oauth2"}
            return {"ok": False, "blocked": True, "error": f"IMAP select refusé ({typ})"}
        except imaplib.IMAP4.error as exc:
            err_txt = str(exc)
            if attempt == 0 and "not connected" in err_txt.lower() and not rest_denied:
                time.sleep(0.35)
                continue
            return {"ok": False, "blocked": True, "error": f"Boîte bloquée / IMAP refusé : {err_txt}"}
        except Exception as exc:
            return {"ok": False, "blocked": False, "error": f"Erreur réseau IMAP : {exc}"}
        finally:
            if conn is not None:
                try:
                    conn.logout()
                except Exception:
                    pass
    return {"ok": False, "blocked": True, "error": "Boîte bloquée / IMAP refusé."}


def verify_outlook_web_login(
    email_addr: str,
    email_password: str,
    timeout: float = 12.0,
) -> dict[str, Any]:
    """
    Verify that a buyer can sign into Outlook webmail with plain `email_addr` + `email_password`.

    Detects wrong passwords, Microsoft `"Password sign-in isn't available"` blocks, and mandatory
    `account.live.com/interrupt/credentialaction` / `Abuse` / `identity/confirm` gates without failing
    falsely on transient throttling or network timeouts.
    """
    em = str(email_addr or "").strip()
    pw = str(email_password or "")
    if not em or "@" not in em:
        return {"ok": False, "blocked": True, "error": "Adresse e-mail manquante."}
    if not pw:
        return {"ok": False, "blocked": True, "error": "Mot de passe e-mail manquant."}

    login_url = (
        "https://login.live.com/login.srf?wa=wsignin1.0&rpsnv=158&ct=1700000000"
        "&rver=7.5.2211.0&wp=MBI_SSL&wreply=https%3a%2f%2foutlook.live.com%2fowa%2f%3fnlp%3d1"
    )
    ua = (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
    )
    sess = requests.Session()
    sess.headers.update({"User-Agent": ua})
    try:
        r1 = sess.get(login_url, timeout=timeout)
        if r1.status_code == 429 or r1.status_code >= 500:
            return {"ok": False, "blocked": False, "error": f"Microsoft temporairement indisponible (HTTP {r1.status_code})"}
        b1 = r1.text or ""
        m_post = (
            re.search(r"urlPost['\"]?\s*[:=]\s*['\"]([^'\"]+)['\"]", b1)
            or re.search(r"(https://login\.live\.com/ppsecure/post\.srf[^\"'\\]+)", b1)
        )
        m_ft = (
            re.search(r'name=\\?"PPFT\\?"[^>]*value=\\?"([^"\\]+)', b1)
            or re.search(r'sFT\\?":\\?"([^"\\]+)', b1)
        )
        if not m_ft:
            return {"ok": False, "blocked": False, "error": "Jeton PPFT Microsoft introuvable."}
        post_url = html.unescape(m_post.group(1)) if m_post else "https://login.live.com/ppsecure/post.srf"
        ppft = html.unescape(m_ft.group(1))

        r2 = sess.post(
            post_url,
            data={
                "login": em,
                "loginfmt": em,
                "passwd": pw,
                "PPFT": ppft,
                "PPSX": "PassportRN",
                "type": "11",
                "LoginOptions": "3",
                "i13": "0",
            },
            headers={"Origin": "https://login.live.com", "Referer": r1.url},
            timeout=timeout,
        )
        if r2.status_code == 429 or r2.status_code >= 500:
            return {"ok": False, "blocked": False, "error": f"Microsoft temporairement indisponible (HTTP {r2.status_code})"}
        b2 = r2.text or ""
        low2 = b2.lower()

        m_err = re.search(r'"sErrTxt"\s*:\s*"((?:[^"\\]|\\.)+)"', b2)
        if m_err:
            raw_err = m_err.group(1)
            try:
                err_txt = json.loads(f'"{raw_err}"')
            except Exception:
                err_txt = raw_err
            low_err = err_txt.lower()
            if any(t in low_err for t in ("too many", "try again later", "temporar", "trop de tentatives", "réessayer plus tard")):
                return {"ok": False, "blocked": False, "error": err_txt}
            return {"ok": False, "blocked": True, "error": f"Connexion web Outlook refusée : {err_txt}"}

        if "password sign-in isn" in low2 or "connexion par mot de passe n" in low2:
            return {"ok": False, "blocked": True, "error": "Connexion par mot de passe désactivée sur Outlook web."}

        m_act = re.search(r'<form\b[^>]*\baction=["\']([^"\']+)["\']', b2, flags=re.IGNORECASE)
        action_url = html.unescape(m_act.group(1)).strip() if m_act else ""
        low_act = action_url.lower()

        if low_act.startswith("https://outlook.live.com/"):
            return {"ok": True, "blocked": False, "method": "outlook_web_login"}

        if any(tok in low_act for tok in ("/abuse", "identity/confirm", "/ar/cancel", "proofs/add", "login.live.com/confirm")):
            return {"ok": False, "blocked": True, "error": f"Compte Outlook bloqué au login web ({action_url.split('?')[0]})"}

        if "account.live.com/interrupt/" in low_act:
            fields: dict[str, str] = {}
            for nm, val in re.findall(
                r'<input\b[^>]*\bname=["\']([^"\']+)["\'][^>]*\bvalue=["\']([^"\']*)["\']',
                b2,
                flags=re.IGNORECASE,
            ):
                fields[nm] = html.unescape(val)
            r3 = sess.post(
                action_url,
                data=fields,
                headers={"Origin": "https://login.live.com", "Referer": r2.url},
                timeout=timeout,
            )
            if r3.status_code == 429 or r3.status_code >= 500:
                return {"ok": False, "blocked": False, "error": f"Interrupt Microsoft indisponible (HTTP {r3.status_code})"}
            b3 = r3.text or ""
            m_sd = re.search(r"var\s+ServerData\s*=\s*(\{.*?\});", b3, flags=re.DOTALL)
            if m_sd:
                try:
                    sd = json.loads(m_sd.group(1))
                    acma = sd.get("acmaInitialResponse") if isinstance(sd, dict) else None
                    if isinstance(acma, dict):
                        top_links = acma.get("_links") if isinstance(acma.get("_links"), dict) else {}
                        has_skip = "skip" in top_links
                        if not has_skip:
                            emb = acma.get("_embedded") if isinstance(acma.get("_embedded"), dict) else {}
                            for meth in (emb.get("methods") or []):
                                m_links = meth.get("_links") if isinstance(meth, dict) and isinstance(meth.get("_links"), dict) else {}
                                if "skip" in m_links:
                                    has_skip = True
                                    break
                        if has_skip:
                            return {"ok": True, "blocked": False, "method": "outlook_web_login_skippable"}
                        action_kind = str(acma.get("action") or "enroll")
                        info_kind = str(acma.get("infoType") or "")
                        return {
                            "ok": False,
                            "blocked": True,
                            "error": f"Connexion web Outlook bloquée ({action_kind} {info_kind} obligatoire sans possibilité d'ignorer)".strip(),
                        }
                except Exception:
                    pass
            return {
                "ok": False,
                "blocked": True,
                "error": "Connexion web Outlook bloquée par vérification de sécurité Microsoft (interrupt).",
            }

        if ("kmsi" in low2 or "stay signed in" in low2 or "rester connecté" in low2) and "login.live.com/ppsecure/post.srf" in low_act:
            return {"ok": True, "blocked": False, "method": "outlook_web_login_kmsi"}

        if any(tok in low2 for tok in ("arkose", "hsprotect", "enforcement", "hipchallenge")):
            return {"ok": False, "blocked": False, "error": "Challenge anti-bot Microsoft temporaire."}

        if "outlook.live.com/owa" in str(r2.url or "").lower():
            return {"ok": True, "blocked": False, "method": "outlook_web_login"}

        return {"ok": False, "blocked": False, "error": "Réponse connexion web Outlook non reconnue."}
    except Exception as exc:
        return {"ok": False, "blocked": False, "error": f"Erreur réseau login web Outlook : {exc}"}


_VERIFY_BASE_KEYWORDS = (
    "chess",
    "verification",
    "vérification",
    "vérifiez",
    "verifiez",
    "confirm",
    "activez",
    "activate",
)
_VERIFY_POS_TERMS = (
    "activez",
    "activate",
    "activation",
    "vérifiez",
    "verifiez",
    "vérifier",
    "verifier",
    "verify",
    "verification",
    "vérification",
    "confirm",
    "confirmez",
)
_VERIFY_RESET_TERMS = (
    "réinitialis",
    "reinitialis",
    "reset password",
    "reset your password",
    "reset-password",
    "password-reset",
    "forgot password",
    "forgot-password",
    "mot de passe oublié",
    "mot de passe oublie",
)
_VERIFY_URL_REJECT_TERMS = (
    "reset",
    "reinitialis",
    "réinitialis",
    "forgot",
    "unsubscribe",
    "desabonn",
    "désabonn",
    "privacy",
    "terms",
    "support.chess.com",
)
_VERIFY_NOISE_CTX_TERMS = (
    "unsubscribe",
    "désabonn",
    "desabonn",
    "privacy",
    "confidentialit",
    "facebook",
    "twitter",
    "instagram",
    "youtube",
    "app store",
    "google play",
)


def _extract_best_chess_verification_link(unescaped: str) -> str:
    """Pick the best non-reset Chess.com activation/verification URL from unescaped text/HTML."""
    # Map href -> anchor inner text when present in HTML <a> tags
    anchor_text_by_url: dict[str, list[str]] = {}
    for am in re.finditer(
        r"<a\b[^>]*\bhref\s*=\s*([\"'])(https://[^\"']+)\1[^>]*>(.*?)</a>",
        unescaped,
        flags=re.IGNORECASE | re.DOTALL,
    ):
        a_url = am.group(2).strip().rstrip(".,;:!?)>\"'")
        a_inner = re.sub(r"<[^>]+>", " ", am.group(3)).strip().lower()
        anchor_text_by_url.setdefault(a_url, []).append(a_inner)

    best_url = ""
    best_score = 0
    for m in re.finditer(r"https://[^\s\"'<>\]\)]+", unescaped, flags=re.IGNORECASE):
        url = m.group(0).rstrip(".,;:!?)>\"'")
        try:
            parsed = urllib.parse.urlsplit(url)
        except Exception:
            continue
        host = (parsed.netloc or "").lower()
        if host != "chess.com" and not host.endswith(".chess.com"):
            continue
        path_q = f"{parsed.path or ''}?{parsed.query or ''}".lower()
        if any(bad in url.lower() for bad in _VERIFY_URL_REJECT_TERMS):
            continue
        if any(path_q.split("?")[0].endswith(ext) for ext in (".png", ".jpg", ".jpeg", ".gif", ".svg", ".css", ".js")):
            continue

        is_tracking_link = host == "links.chess.com"
        is_direct_verify = any(tok in path_q for tok in ("confirm", "verify", "activate", "activation"))
        if not (is_tracking_link or is_direct_verify):
            continue

        raw_ctx = unescaped[max(0, m.start() - 160): min(len(unescaped), m.end() + 160)]
        ctx = re.sub(r"<[^>]+>", " ", raw_ctx).lower()
        near_prefix = re.sub(r"<[^>]+>", " ", unescaped[max(0, m.start() - 50): m.start()]).lower()
        anchors = anchor_text_by_url.get(url, [])
        anchor_joined = " ".join(anchors)

        has_pos = any(p in ctx for p in _VERIFY_POS_TERMS)
        has_reset = any(r in (anchor_joined or ctx) for r in _VERIFY_RESET_TERMS)
        if has_reset and not any(p in (anchor_joined or near_prefix) for p in _VERIFY_POS_TERMS):
            continue

        score = (10 if is_direct_verify else 0) + (8 if is_tracking_link else 0)
        if anchors:
            if any(p in anchor_joined for p in _VERIFY_POS_TERMS):
                score += 25
            elif any(n in anchor_joined for n in _VERIFY_NOISE_CTX_TERMS):
                score -= 25
            elif anchor_joined.strip() in ("", "chess.com", "chess"):
                score -= 5
        else:
            if any(p in near_prefix for p in _VERIFY_POS_TERMS):
                score += 20
            elif has_pos:
                score += 10
            if any(n in ctx for n in _VERIFY_NOISE_CTX_TERMS):
                score -= 20

        if score > best_score:
            best_score = score
            best_url = url
    return best_url


def _extract_code_or_link_from_text(
    full_txt: str,
    extra_keywords: Optional[tuple[str, ...] | list[str]] = None,
    provider: str = "outlook",
) -> Optional[dict[str, Any]]:
    """Return matched Chess.com verification code/link dict from text/HTML if present."""
    unescaped = html.unescape(str(full_txt or ""))
    no_styles = re.sub(r"<(style|script)\b[^>]*>.*?</\1>", " ", unescaped, flags=re.IGNORECASE | re.DOTALL)
    low = no_styles.lower()
    keywords = list(_VERIFY_BASE_KEYWORDS)
    if extra_keywords:
        keywords.extend(str(k).strip().lower() for k in extra_keywords if str(k).strip())
    if not any(k in low for k in keywords):
        return None

    # Do not treat password-reset or suspicious-login alerts as activation/verification emails
    plain_low = re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", no_styles)).lower()
    if any(r in plain_low for r in _VERIFY_RESET_TERMS) and not any(p in plain_low for p in _VERIFY_POS_TERMS):
        return None
    if any(
        s in plain_low
        for s in (
            "notification de connexion",
            "nouvelle connexion",
            "connexion suspecte",
            "suspicious login",
            "new login",
            "signed in from",
        )
    ) and not any(p in plain_low for p in _VERIFY_POS_TERMS):
        return None

    best_link = _extract_best_chess_verification_link(unescaped)
    text_for_code = re.sub(r"https?://\S+", " ", re.sub(r"<[^>]+>", " ", no_styles))
    code = _extract_verification_code(text_for_code)
    if code or best_link:
        return {"ok": True, "code": code, "link": best_link, "provider": provider}
    return None


def fetch_outlook_oauth_verification_code(
    email_addr: str,
    refresh_token: str,
    client_id: str = "",
) -> dict[str, Any]:
    """Try reading the latest Chess.com verification code/link for an Outlook OAuth2 reserve account."""
    em = str(email_addr or "").strip()
    rt = str(refresh_token or "").strip()
    cid = str(client_id or "").strip()
    if not em or not rt:
        return {"ok": False, "error": "Identifiants OAuth2 Outlook incomplets."}
    tok_res = _exchange_outlook_refresh_token(rt, client_id=cid)
    if not tok_res.get("ok"):
        return {"ok": False, "error": tok_res.get("error") or "Token Outlook non renouvelable automatiquement (utilise l'onglet webmail)."}
    access_token = str(tok_res["access_token"])
    token_scope = str(tok_res.get("scope") or "").lower()

    if "graph.microsoft.com" in token_scope:
        try:
            g = requests.get(
                "https://graph.microsoft.com/v1.0/me/messages",
                params={"$top": 8, "$select": "subject,bodyPreview,body,from"},
                headers={"Authorization": f"Bearer {access_token}"},
                timeout=10,
            )
            if g.ok:
                for item in (g.json().get("value") or []):
                    subj = str(item.get("subject") or "")
                    prev = str(item.get("bodyPreview") or "")
                    body_obj = item.get("body") if isinstance(item.get("body"), dict) else {}
                    body_c = str(body_obj.get("content") or "")
                    hit = _extract_code_or_link_from_text(f"{subj}\n{prev}\n{body_c}")
                    if hit:
                        return hit
        except Exception:
            pass

    if "outlook.office.com" in token_scope or "mail." in token_scope:
        for folder_url in (
            "https://outlook.office.com/api/v2.0/me/messages",
            "https://outlook.office.com/api/v2.0/me/mailfolders/junkemail/messages",
        ):
            try:
                rr = requests.get(
                    folder_url,
                    params={
                        "$top": 8,
                        "$orderby": "ReceivedDateTime desc",
                        "$select": "Subject,BodyPreview,Body,From",
                    },
                    headers={"Authorization": f"Bearer {access_token}"},
                    timeout=10,
                )
                if rr.ok:
                    for item in (rr.json().get("value") or []):
                        subj = str(item.get("Subject") or "")
                        prev = str(item.get("BodyPreview") or "")
                        body_obj = item.get("Body") if isinstance(item.get("Body"), dict) else {}
                        body_c = str(body_obj.get("Content") or "")
                        hit = _extract_code_or_link_from_text(f"{subj}\n{prev}\n{body_c}")
                        if hit:
                            return hit
            except Exception:
                pass

    conn = None
    try:
        conn = imaplib.IMAP4_SSL("outlook.office365.com", timeout=10)
        auth_bytes = f"user={em}\x01auth=Bearer {access_token}\x01\x01".encode("utf-8")
        conn.authenticate("XOAUTH2", lambda _: auth_bytes)
        for box in ("INBOX", "Junk"):
            typ, _ = conn.select(box, readonly=True)
            if str(typ).upper() != "OK":
                continue
            _, data = conn.search(None, "ALL")
            ids = (data[0] or b"").split()
            for msg_id in reversed(ids[-6:]):
                _, msg_data = conn.fetch(msg_id, "(RFC822)")
                for part in msg_data:
                    if not isinstance(part, tuple):
                        continue
                    msg = email_stdlib.message_from_bytes(part[1])
                    subj = str(msg.get("Subject") or "")
                    body_parts = []
                    if msg.is_multipart():
                        for sub in msg.walk():
                            if sub.get_content_type() in ("text/plain", "text/html"):
                                body_parts.append((sub.get_payload(decode=True) or b"").decode("utf-8", errors="replace"))
                    else:
                        body_parts.append((msg.get_payload(decode=True) or b"").decode("utf-8", errors="replace"))
                    hit = _extract_code_or_link_from_text(f"{subj}\n" + "\n".join(body_parts))
                    if hit:
                        return hit
    except Exception as exc:
        return {"ok": False, "error": f"Outlook IMAP OAuth : {exc}"}
    finally:
        if conn is not None:
            try:
                conn.logout()
            except Exception:
                pass
    return {"ok": False, "error": "Aucun code Chess.com récent trouvé via Outlook OAuth2."}


def _decode_rfc2047_header(val: str) -> str:
    """Decode RFC2047 encoded email header (Subject/From) safely to plain UTF-8 text."""
    raw = str(val or "")
    if "=?" not in raw:
        return raw
    try:
        from email.header import decode_header
        parts = []
        for chunk, enc in decode_header(raw):
            if isinstance(chunk, bytes):
                parts.append(chunk.decode(enc or "utf-8", errors="replace"))
            else:
                parts.append(str(chunk))
        return "".join(parts)
    except Exception:
        return raw


def fetch_imap_verification_code(host: str, email_addr: str, password: str) -> dict[str, Any]:
    """Fetch the latest verification code/link from an IMAP inbox (INBOX + Junk/Spam)."""
    host = (host or "").strip()
    email_addr = (email_addr or "").strip()
    if not host or not email_addr or not password:
        return {"ok": False, "error": "Renseigne Serveur IMAP, Email secondaire et Mot de passe d'application."}
    conn = None
    try:
        conn = imaplib.IMAP4_SSL(host, timeout=10)
        conn.login(email_addr, password)
        seen_any_msg = False
        for box in ("INBOX", "Junk", "Spam"):
            typ, _ = conn.select(box, readonly=True)
            if str(typ).upper() != "OK":
                continue
            _, data = conn.search(None, "ALL")
            ids = (data[0] or b"").split()
            if not ids:
                continue
            seen_any_msg = True
            for msg_id in reversed(ids[-8:]):
                _, msg_data = conn.fetch(msg_id, "(RFC822)")
                for part in msg_data:
                    if not isinstance(part, tuple):
                        continue
                    msg = email_stdlib.message_from_bytes(part[1])
                    subj = _decode_rfc2047_header(str(msg.get("Subject") or ""))
                    sender = _decode_rfc2047_header(str(msg.get("From") or ""))
                    body_parts = []
                    if msg.is_multipart():
                        for sub in msg.walk():
                            if sub.get_content_type() in ("text/plain", "text/html"):
                                raw_b = sub.get_payload(decode=True) or b""
                                body_parts.append(raw_b.decode("utf-8", errors="replace"))
                    else:
                        raw_b = msg.get_payload(decode=True) or b""
                        body_parts.append(raw_b.decode("utf-8", errors="replace"))
                    full_txt = f"{subj}\n{sender}\n" + "\n".join(body_parts)
                    hit = _extract_code_or_link_from_text(full_txt, extra_keywords=("proton", "firstmail", "code"), provider="imap")
                    if hit and (hit.get("code") or hit.get("link")):
                        return {
                            "ok": True,
                            "code": hit.get("code", ""),
                            "link": hit.get("link", ""),
                            "subject": subj[:120],
                            "sender": sender[:80],
                        }
        if not seen_any_msg:
            return {"ok": False, "error": "Boîte IMAP vide."}
        return {"ok": False, "error": "Aucun code/lien Chess.com récent trouvé dans les derniers mails IMAP."}
    except Exception as exc:
        return {"ok": False, "error": f"Erreur IMAP : {exc}"}
    finally:
        if conn is not None:
            try:
                conn.logout()
            except Exception:
                pass
