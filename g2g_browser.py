# Chess Assistant Pro - g2g_browser.py
"""Isolated Chrome CDP helper (:9235) for G2G.com account listing & Auto-Delivery prep."""
from __future__ import annotations

import json
import logging
import threading
import time
import urllib.parse
from pathlib import Path
from typing import Any, Callable, Optional

import requests
from websockets.sync.client import connect as ws_connect

from board_reader import ChessComReader, _find_cdp_port_owning_dir, close_cdp_browser
from config import BASE_DIR
from eldorado_api import SellerVault

G2G_CDP_PORT = 9235
G2G_HOME_URL = "https://www.g2g.com/"
G2G_SELL_URL = "https://www.g2g.com/sell/index"
G2G_SECURITY_URL = "https://www.g2g.com/user/account/security"
G2G_ORDERS_URL = "https://www.g2g.com/order/sell-order"


def format_g2g_delivery_payload(draft: dict[str, Any]) -> str:
    """Build the Auto-Delivery credentials block pasted into G2G Instant Delivery."""
    username = str(draft.get("username") or "").strip()
    chess_email = str(draft.get("chess_email") or "").strip()
    chess_login = str(draft.get("chess_login") or "").strip() or chess_email or username
    chess_pw = str(draft.get("chess_password") or "")
    mail_pw = str(draft.get("mail_password") or "") or chess_pw
    mail_url = str(draft.get("mail_provider_url") or draft.get("email_provider_url") or "").strip()
    orig_email = str(draft.get("original_email") or "Yes").strip() or "Yes"
    lines = [
        f"Chess.com Username: {username}",
        f"Chess.com Login: {chess_login}",
        f"Chess.com Password: {chess_pw}",
        f"Email: {chess_email}",
        f"Email Password: {mail_pw}",
        f"Webmail: {mail_url}",
        f"Original Email: {orig_email}",
    ]
    return "\n".join(lines).strip()


def resolve_g2g_destination_url(dest: str = "sell") -> str:
    d = str(dest or "sell").strip().lower()
    if d in ("security", "2fa", "mfa"):
        return G2G_SECURITY_URL
    if d in ("orders", "sold", "sales"):
        return G2G_ORDERS_URL
    if d in ("home", "index"):
        return G2G_HOME_URL
    return G2G_SELL_URL


class G2GBrowserAutomator:
    """Persistent Chrome CDP helper (:9235, browser_profiles/g2g_seller) independent from Eldorado (:9233)."""

    def __init__(
        self,
        vault: SellerVault,
        base_dir: Path = BASE_DIR,
        log_fn: Optional[Callable[[str, str], None]] = None,
    ) -> None:
        self.vault = vault
        self.base_dir = base_dir
        self.profile_dir = (base_dir / "browser_profiles" / "g2g_seller").resolve()
        self.cdp_port = G2G_CDP_PORT
        self.cdp_url = f"http://127.0.0.1:{self.cdp_port}"
        self._log_cb = log_fn
        self._lock = threading.RLock()
        self._ws = None
        self._msg_id = 0

    def _log(self, msg: str, kind: str = "info") -> None:
        logging.info("G2GCDP: %s", msg)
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

    def _attach_tab(self, domain_hint: str = "g2g.com", open_url: Optional[str] = None) -> None:
        self._close_ws()
        resp = requests.get(f"{self.cdp_url}/json", timeout=0.9)
        resp.raise_for_status()
        pages = [t for t in (resp.json() or []) if t.get("type") == "page" and t.get("webSocketDebuggerUrl")]
        if not pages:
            raise RuntimeError(f"Aucun onglet Chrome ouvert sur :{self.cdp_port}")
        chosen = next((p for p in pages if domain_hint in (p.get("url") or "").lower()), None)
        if chosen is None and open_url:
            try:
                created = requests.put(
                    f"{self.cdp_url}/json/new?{urllib.parse.quote(open_url, safe=':/?=&')}",
                    timeout=2.0,
                ).json()
                if isinstance(created, dict) and created.get("webSocketDebuggerUrl"):
                    chosen = created
            except Exception:
                pass
        if chosen is None:
            chosen = pages[0]
        self._ws = ws_connect(chosen["webSocketDebuggerUrl"], open_timeout=2.0, close_timeout=1.0)

    def _send_cdp(self, method: str, params: Optional[dict] = None, timeout: float = 5.0) -> dict:
        if self._ws is None:
            self._attach_tab("g2g.com")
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

    def open_browser(self, target_url: str = G2G_SELL_URL) -> dict[str, Any]:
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
                self._attach_tab("g2g.com", open_url=target_url)
                cur_url = str(self._eval_js("window.location.href") or "")
                if "g2g.com" not in cur_url.lower() or (target_url != G2G_SELL_URL and target_url not in cur_url):
                    self._send_cdp("Page.navigate", {"url": target_url})
                self._send_cdp("Page.bringToFront")
                self._log(f"Navigateur G2G ouvert ({ch}, :{self.cdp_port})", "ok")
                return {"ok": True, "browser": ch, "url": target_url, "port": self.cdp_port}
            except Exception as exc:
                self._log(f"Impossible d'ouvrir G2G dans Chrome : {exc}", "error")
                return {"ok": False, "error": str(exc)}

    def inspect_status(self) -> dict[str, Any]:
        with self._lock:
            try:
                ver = requests.get(f"{self.cdp_url}/json/version", timeout=0.35)
                if not ver.ok:
                    return {"connected": False, "logged_in": False, "url": "", "port": self.cdp_port}
                self._attach_tab("g2g.com")
                info = self._eval_js(
                    """(() => {
                      const url = window.location.href || '';
                      const low = url.toLowerCase();
                      const txt = (document.body && document.body.innerText || '').toLowerCase();
                      const onAuth = low.includes('/login') || low.includes('/signin') || low.includes('passport.g2g') || low.includes('/register');
                      const has2faPrompt = txt.includes('two-factor') || txt.includes('2fa') || txt.includes('authenticator') || !!document.querySelector('input[autocomplete="one-time-code"], input[name*="otp" i], input[name*="2fa" i]');
                      const loggedIn = low.includes('g2g.com') && !onAuth && (
                        low.includes('/sell') || low.includes('/order') || low.includes('/user') ||
                        txt.includes('sell') || txt.includes('my listings') || txt.includes('wallet') || txt.includes('logout')
                      );
                      return {
                        url,
                        loggedIn,
                        onAuth,
                        has2faPrompt,
                        fileInputs: document.querySelectorAll('input[type="file"]').length,
                        title: document.title || '',
                      };
                    })()""",
                    timeout=2.5,
                )
                if isinstance(info, dict):
                    return {
                        "connected": True,
                        "logged_in": bool(info.get("loggedIn")),
                        "on_auth": bool(info.get("onAuth")),
                        "has_2fa_prompt": bool(info.get("has2faPrompt")),
                        "url": str(info.get("url") or ""),
                        "file_inputs": int(info.get("fileInputs") or 0),
                        "port": self.cdp_port,
                    }
            except Exception:
                pass
            self._close_ws()
            return {"connected": False, "logged_in": False, "url": "", "port": self.cdp_port}

    def inspect_dom_snapshot(self) -> dict[str, Any]:
        """Inspect G2G sell/2FA form structure safely on :9235 without reading sensitive cookies."""
        with self._lock:
            try:
                self._attach_tab("g2g.com")
                snap = self._eval_js(
                    """(() => {
                      const clean = (s) => String(s || '').replace(/\\s+/g, ' ').trim().slice(0, 90);
                      const fields = Array.from(document.querySelectorAll('input, textarea, select')).slice(0, 50).map((el) => ({
                        tag: el.tagName.toLowerCase(),
                        type: el.type || '',
                        id: el.id || '',
                        name: el.name || '',
                        placeholder: clean(el.placeholder),
                        ariaLabel: clean(el.getAttribute('aria-label')),
                        role: el.getAttribute('role') || '',
                      }));
                      const buttons = Array.from(document.querySelectorAll('button, [role="button"], a.btn')).slice(0, 40)
                        .map((b) => clean(b.innerText || b.textContent))
                        .filter(Boolean);
                      const headings = Array.from(document.querySelectorAll('h1, h2, h3, label')).slice(0, 40)
                        .map((h) => clean(h.innerText || h.textContent))
                        .filter(Boolean);
                      return { ok: true, url: window.location.href || '', title: document.title || '', fields, buttons, headings };
                    })()""",
                    timeout=3.5,
                )
                return snap if isinstance(snap, dict) else {"ok": False, "error": "DOM G2G vide"}
            except Exception as exc:
                return {"ok": False, "error": f"Chrome G2G (:{self.cdp_port}) non connecté : {exc}"}

    def prefill_offer_via_browser(
        self,
        draft: dict[str, Any],
        delivery_payload: str = "",
        logo_path: Optional[Path] = None,
    ) -> dict[str, Any]:
        """Ensure G2G Chrome (:9235) is open on the sell flow and prefill unambiguous fields cleanly."""
        with self._lock:
            st = self.inspect_status()
            if not st.get("connected"):
                opened = self.open_browser(G2G_SELL_URL)
                if not opened.get("ok"):
                    return opened
                time.sleep(2.2)
                st = self.inspect_status()

            if st.get("on_auth"):
                msg = "Connecte-toi à ton compte G2G dans Chrome (:9235) puis valide la 2FA avant de pré-remplir."
                self._log(msg, "warn")
                return {"ok": False, "needs_login": True, "url": st.get("url", ""), "error": msg}

            payload_txt = delivery_payload or format_g2g_delivery_payload(draft)
            data_js = json.dumps({
                "title": str(draft.get("g2g_title") or draft.get("title") or ""),
                "description": str(draft.get("g2g_description") or draft.get("description") or ""),
                "price": str(draft.get("g2g_price") or draft.get("price") or ""),
                "delivery": payload_txt,
                "username": str(draft.get("username") or ""),
                "chess_email": str(draft.get("chess_email") or ""),
                "chess_login": str(draft.get("chess_login") or ""),
            })
            try:
                self._attach_tab("g2g.com", open_url=G2G_SELL_URL)
                cur_url = str(self._eval_js("window.location.href") or "").lower()
                if "/sell" not in cur_url and "/offer" not in cur_url:
                    self._send_cdp("Page.navigate", {"url": G2G_SELL_URL})
                    time.sleep(2.2)

                res = self._eval_js(
                    f"""(() => {{
                      const d = {data_js};
                      const matched = [];
                      const setNative = (el, val) => {{
                        if (!el || val == null || val === '') return false;
                        const proto = el.tagName === 'TEXTAREA' ? HTMLTextAreaElement.prototype : HTMLInputElement.prototype;
                        const desc = Object.getOwnPropertyDescriptor(proto, 'value');
                        if (desc && desc.set) desc.set.call(el, String(val));
                        else el.value = String(val);
                        el.dispatchEvent(new Event('input', {{ bubbles: true }}));
                        el.dispatchEvent(new Event('change', {{ bubbles: true }}));
                        return true;
                      }};
                      const inputs = Array.from(document.querySelectorAll('input:not([type="hidden"]):not([type="file"]):not([type="checkbox"]):not([type="radio"]), textarea'));
                      const labelOf = (el) => {{
                        const id = el.id ? document.querySelector('label[for="' + CSS.escape(el.id) + '"]') : null;
                        const wrap = el.closest('label, .form-group, .q-field, [class*="field"]');
                        return ((id?.innerText || '') + ' ' + (wrap?.innerText || '') + ' ' + (el.name || '') + ' ' + (el.id || '') + ' ' + (el.placeholder || '') + ' ' + (el.getAttribute('aria-label') || '')).toLowerCase();
                      }};
                      for (const el of inputs) {{
                        const lbl = labelOf(el);
                        if (el.tagName === 'TEXTAREA') {{
                          if ((lbl.includes('delivery') || lbl.includes('livraison') || lbl.includes('account info') || lbl.includes('secret')) && !matched.includes('delivery')) {{
                            if (setNative(el, d.delivery)) matched.push('delivery');
                          }} else if (!matched.includes('description')) {{
                            if (setNative(el, d.description)) matched.push('description');
                          }}
                        }} else if ((el.type === 'number' || lbl.includes('price') || lbl.includes('prix')) && !lbl.includes('stock') && !lbl.includes('qty') && !lbl.includes('min') && !matched.includes('price')) {{
                          if (setNative(el, d.price)) matched.push('price');
                        }} else if ((lbl.includes('stock') || lbl.includes('quantity') || lbl.includes('qty') || lbl.includes('quantité')) && !matched.includes('stock')) {{
                          if (setNative(el, '1')) matched.push('stock');
                        }} else if ((lbl.includes('title') || lbl.includes('titre') || lbl.includes('offer name')) && !matched.includes('title')) {{
                          if (setNative(el, d.title)) matched.push('title');
                        }}
                      }}
                      // Auto-enable Automatic / Instant Delivery toggle or radio if present
                      for (const box of document.querySelectorAll('input[type="checkbox"], input[type="radio"], [role="switch"], [role="checkbox"], [role="radio"]')) {{
                        const lbl = labelOf(box) + ' ' + (box.innerText || box.textContent || '').toLowerCase();
                        if ((lbl.includes('automatic') || lbl.includes('auto delivery') || lbl.includes('auto-delivery') || lbl.includes('instant')) && !lbl.includes('manual')) {{
                          const checked = !!box.checked || box.getAttribute('aria-checked') === 'true';
                          if (!checked) {{
                            box.click();
                            matched.push('auto_delivery');
                          }}
                          break;
                        }}
                      }}
                      return {{
                        ok: true,
                        url: window.location.href || '',
                        matched,
                        needs_2fa: document.body.innerText.toLowerCase().includes('2fa') || !!document.querySelector('input[autocomplete="one-time-code"]'),
                      }};
                    }})()""",
                    timeout=5.0,
                )
                uploaded = False
                if logo_path is not None and Path(logo_path).is_file():
                    try:
                        doc = self._send_cdp("DOM.getDocument", {"depth": -1})
                        q = self._send_cdp(
                            "DOM.querySelector",
                            {"nodeId": doc["root"]["nodeId"], "selector": 'input[type="file"]'},
                        )
                        if q.get("nodeId"):
                            self._send_cdp(
                                "DOM.setFileInputFiles",
                                {"nodeId": q["nodeId"], "files": [str(Path(logo_path).resolve())]},
                            )
                            uploaded = True
                    except Exception:
                        pass
                matched = list((res or {}).get("matched") or []) if isinstance(res, dict) else []
                self._send_cdp("Page.bringToFront")
                self._log(
                    f"G2G pré-rempli ({len(matched)} champ(s) : {', '.join(matched) or 'aucun champ auto — sélectionne la catégorie Chess.com si besoin'})",
                    "ok" if matched else "info",
                )
                return {
                    "ok": True,
                    "url": str((res or {}).get("url") or G2G_SELL_URL),
                    "matched_fields": matched,
                    "uploaded_image": uploaded,
                    "delivery_payload": payload_txt,
                    "needs_2fa": bool((res or {}).get("needs_2fa")),
                }
            except Exception as exc:
                self._log(f"Erreur pré-remplissage G2G : {exc}", "error")
                return {"ok": False, "error": str(exc)}
