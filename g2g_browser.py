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
from eldorado_api import SellerVault, sanitize_g2g_description

G2G_CDP_PORT = 9235
G2G_HOME_URL = "https://www.g2g.com/"
G2G_WIZARD_URL = "https://www.g2g.com/sell/index"
G2G_CHESS_CREATE_URL = (
    "https://www.g2g.com/offers/v1/create"
    "?service_id=f6a1aba5-473a-4044-836a-8968bbab16d7"
    "&brand_id=lgc_game_36378"
    "&root_id=a23150a5-7657-4a21-8ccc-47649768ddf9"
    "&cat_id=4a5ede9e-be38-4ca2-b3a9-253cc8274ebe"
    "&cat_path=a23150a5-7657-4a21-8ccc-47649768ddf9%23b31af411-1c79-497b-a9df-aa374402ab44%234a5ede9e-be38-4ca2-b3a9-253cc8274ebe"
    "&relation_id=e79fe509-79df-4577-84e0-c1ae29848eff"
)
G2G_SELL_URL = G2G_CHESS_CREATE_URL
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
    if d in ("wizard", "categories"):
        return G2G_WIZARD_URL
    return G2G_CHESS_CREATE_URL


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

    def open_browser(self, target_url: str = G2G_CHESS_CREATE_URL) -> dict[str, Any]:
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
                cur_low = cur_url.lower()
                is_already_target = (
                    target_url == G2G_CHESS_CREATE_URL
                    and "/offers/v1/create" in cur_low
                    and "lgc_game_36378" in cur_low
                ) or (target_url != G2G_CHESS_CREATE_URL and target_url.lower() in cur_low)
                if not is_already_target and "/login" not in cur_low and "passport.g2g" not in cur_low:
                    self._send_cdp("Page.navigate", {"url": target_url})
                self._send_cdp("Page.bringToFront")
                self._log(f"Navigateur G2G ouvert ({ch}, :{self.cdp_port})", "ok")
                return {"ok": True, "browser": ch, "url": cur_url if is_already_target else target_url, "port": self.cdp_port}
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
        auto_delivery: bool = True,
        media_title: str = "",
        media_url: str = "",
    ) -> dict[str, Any]:
        """Open G2G Chrome (:9235) directly on Chess Account creation and quickly prefill Quasar fields."""
        with self._lock:
            connected = False
            on_auth = False
            cur_url = ""
            try:
                self._attach_tab("g2g.com", open_url=G2G_CHESS_CREATE_URL)
                cur_url = str(self._eval_js("window.location.href || ''", timeout=2.5) or "")
                connected = bool(cur_url)
                low_u = cur_url.lower()
                on_auth = any(tok in low_u for tok in ("/login", "/signin", "passport.g2g", "/register"))
            except Exception:
                connected = False

            if not connected:
                opened = self.open_browser(G2G_CHESS_CREATE_URL)
                if not opened.get("ok"):
                    return opened
                time.sleep(1.5)
                try:
                    self._attach_tab("g2g.com", open_url=G2G_CHESS_CREATE_URL)
                    cur_url = str(self._eval_js("window.location.href || ''", timeout=2.5) or "")
                    low_u = cur_url.lower()
                    on_auth = any(tok in low_u for tok in ("/login", "/signin", "passport.g2g", "/register"))
                except Exception:
                    pass

            if on_auth:
                msg = "Connecte-toi à ton compte G2G dans Chrome (:9235) puis valide la 2FA avant de pré-remplir."
                self._log(msg, "warn")
                return {"ok": False, "needs_login": True, "url": cur_url, "error": msg}

            payload_txt = delivery_payload or format_g2g_delivery_payload(draft)
            raw_title = str(draft.get("g2g_title") or draft.get("title") or "").strip()
            raw_title = sanitize_g2g_description(raw_title).replace("\n", " ")[:128]
            raw_desc = sanitize_g2g_description(str(draft.get("g2g_description") or draft.get("description") or ""))
            raw_price = draft.get("g2g_price") or draft.get("price") or ""
            try:
                price_str = f"{float(raw_price):.2f}" if raw_price not in (None, "") else ""
            except Exception:
                price_str = str(raw_price or "")
            clean_media_url = str(media_url or "").strip()
            if clean_media_url and not clean_media_url.lower().startswith(("https://", "http://")):
                clean_media_url = ""
            clean_media_title = str(media_title or "").strip()[:80] or "Chess.com Account"

            # Derive clean per-field credentials from draft + delivery payload fallback
            _kv: dict[str, str] = {}
            for _ln in payload_txt.splitlines():
                if ":" in _ln:
                    _k, _v = _ln.split(":", 1)
                    _kv[_k.strip().lower()] = _v.strip()
            _chess_email = str(draft.get("chess_email") or _kv.get("email") or "").strip()
            _chess_login = str(draft.get("chess_login") or _kv.get("chess.com login") or _chess_email).strip()
            _chess_pw = str(draft.get("chess_password") or _kv.get("chess.com password") or "")
            _mail_pw = str(draft.get("mail_password") or _kv.get("email password") or "")

            # Keep Additional Note minimal & strictly safe: NO passwords, NO emails, NO URLs/domains
            # (All credentials go exclusively into G2G's dedicated masked Account ID / Password / Email / Email Password fields.)
            _uname_note = str(draft.get("username") or _kv.get("chess.com username") or "").strip()
            _orig_note = str(draft.get("original_email") or _kv.get("original email") or "Yes").strip() or "Yes"
            _wm_raw = str(
                draft.get("mail_provider_url")
                or draft.get("email_provider_url")
                or _kv.get("webmail")
                or _chess_email
            ).lower()
            _prov_lbl = (
                "FirstMail" if any(k in _wm_raw for k in ("firstmail", "fmze", "otpzmail", "durovmail"))
                else "Outlook" if any(k in _wm_raw for k in ("outlook", "live.com", "hotmail"))
                else "Proton" if "proton" in _wm_raw
                else "Gmail" if "gmail" in _wm_raw
                else "Yahoo" if "yahoo" in _wm_raw
                else "iCloud" if "icloud" in _wm_raw
                else "GMX" if "gmx" in _wm_raw
                else "Webmail"
            )
            _note_lines = []
            if _uname_note:
                _note_lines.append(f"Username: {_uname_note}")
            _note_lines.append(f"Webmail: {_prov_lbl}")
            _note_lines.append(f"Original Email: {_orig_note}")
            _safe_note = "\n".join(_note_lines).strip()

            data_js = json.dumps({
                "title": raw_title,
                "description": raw_desc,
                "price": price_str,
                "delivery": _safe_note,
                "auto_delivery": bool(auto_delivery),
                "media_title": clean_media_title,
                "media_url": clean_media_url,
                "username": str(draft.get("username") or _kv.get("chess.com username") or ""),
                "chess_email": _chess_email,
                "chess_login": _chess_login,
                "chess_password": _chess_pw,
                "mail_password": _mail_pw,
                "mail_url": str(draft.get("mail_provider_url") or draft.get("email_provider_url") or _kv.get("webmail") or ""),
            })
            try:
                cur_low = cur_url.lower()
                is_inventory_step = any(tok in cur_low for tok in ("/inventory", "/stock", "/upload", "/delivery"))
                is_chess_create = "/offers/v1/create" in cur_low and "lgc_game_36378" in cur_low
                if is_inventory_step:
                    # Auto-open "+ Ajouter Accounts" modal if it isn't open yet on /stock/upload
                    has_modal_inputs = self._eval_js(
                        "Boolean(document.querySelector('textarea') && document.querySelectorAll('input:not([type=\"hidden\"]):not([type=\"file\"]):not([type=\"checkbox\"]):not([type=\"radio\"])').length >= 4)",
                        timeout=1.5,
                    )
                    if not has_modal_inputs:
                        clicked_add = self._eval_js(
                            """(() => {
                              const btn = [...document.querySelectorAll('button, a, div, span')].find(el => {
                                const t = (el.textContent || '').replace(/\\s+/g, ' ').trim();
                                return /ajouter accounts|add accounts/i.test(t) && t.length <= 28 && el.children.length <= 2;
                              });
                              if (btn) { btn.click(); return true; }
                              return false;
                            })()""",
                            timeout=2.0,
                        )
                        if clicked_add:
                            deadline = time.monotonic() + 3.0
                            while time.monotonic() < deadline:
                                time.sleep(0.15)
                                if self._eval_js(
                                    "Boolean(document.querySelector('textarea') && document.querySelectorAll('input:not([type=\"hidden\"]):not([type=\"file\"]):not([type=\"checkbox\"]):not([type=\"radio\"])').length >= 4)",
                                    timeout=1.5,
                                ):
                                    break
                elif not is_chess_create:
                    self._send_cdp("Page.navigate", {"url": G2G_CHESS_CREATE_URL})
                if not is_inventory_step:
                    wait_expr = """Boolean(
                      document.querySelector('input[placeholder*="Titre" i], input[placeholder*="Title" i]')
                      && document.querySelector('.g-select-text-input input:not([type="hidden"])')
                      && document.querySelector('input[placeholder*="https://" i]')
                      && document.querySelectorAll('[role="radio"]').length >= 3
                      && [...document.querySelectorAll('div.full-width')].some(el => {
                        const v = el.__vue__;
                        if (!v) return false;
                        return (Array.isArray(v.options) && v.options.length > 0) || (Array.isArray(v.fdOptions) && v.fdOptions.length > 0);
                      })
                    )"""
                    if not self._eval_js(wait_expr, timeout=1.5):
                        deadline = time.monotonic() + (7.5 if not is_chess_create else 4.0)
                        while time.monotonic() < deadline:
                            time.sleep(0.18)
                            if self._eval_js(wait_expr, timeout=1.5):
                                break

                fill_js = f"""(() => {{
                      const d = {data_js};
                      const matched = [];
                      const urlLow = (window.location.href || '').toLowerCase();
                      const isCreateStep = urlLow.includes('/offers/v1/create');
                      const isInventoryStep = !isCreateStep && (
                        urlLow.includes('/inventory') || urlLow.includes('/stock') ||
                        urlLow.includes('/upload') || urlLow.includes('/delivery')
                      );

                      const setNative = (el, val) => {{
                        if (!el || val == null || val === '') return false;
                        try {{ el.focus(); }} catch (e) {{}}
                        const proto = el.tagName === 'TEXTAREA' ? HTMLTextAreaElement.prototype : HTMLInputElement.prototype;
                        const desc = Object.getOwnPropertyDescriptor(proto, 'value');
                        if (desc && desc.set) desc.set.call(el, String(val));
                        else el.value = String(val);
                        el.dispatchEvent(new Event('input', {{ bubbles: true }}));
                        el.dispatchEvent(new Event('change', {{ bubbles: true }}));
                        const qv = el.closest('.q-field')?.__vue__;
                        if (qv && typeof qv.$emit === 'function') qv.$emit('input', String(val));
                        try {{ el.dispatchEvent(new Event('blur', {{ bubbles: true }})); }} catch (e) {{}}
                        return true;
                      }};

                      if (isInventoryStep) {{
                        // Step 2 (/stock/upload "Ajouter Accounts" modal): match every field cleanly by sibling label
                        const getLabel = (el) => {{
                          let node = el.closest('.q-field') || el;
                          for (let i = 0; i < 4 && node; i++) {{
                            if (node.previousElementSibling) {{
                              const t = (node.previousElementSibling.textContent || '').replace(/\\s+/g, ' ').trim();
                              if (t && !/visibility/i.test(t) && t.length < 50) return t.toLowerCase();
                            }}
                            node = node.parentElement;
                          }}
                          return ((el.placeholder || '') + ' ' + (el.name || '') + ' ' + (el.getAttribute('aria-label') || '')).toLowerCase();
                        }};
                        const all = [...document.querySelectorAll('input:not([type="hidden"]):not([type="file"]):not([type="checkbox"]):not([type="radio"]), textarea')];
                        for (const el of all) {{
                          const lbl = getLabel(el);
                          if (el.tagName === 'TEXTAREA' || lbl.includes('additional note')) {{
                            if (setNative(el, d.delivery) && !matched.includes('additional_note')) matched.push('additional_note');
                          }} else if (lbl === 'account id' || (lbl.includes('account id') && !lbl.includes('character'))) {{
                            if (d.chess_login && setNative(el, d.chess_login) && !matched.includes('account_id')) matched.push('account_id');
                          }} else if (lbl === 'password' || (lbl.includes('password') && !lbl.includes('email') && !lbl.includes('mail'))) {{
                            if (d.chess_password && setNative(el, d.chess_password) && !matched.includes('password')) matched.push('password');
                          }} else if (lbl.includes('account email')) {{
                            if (d.chess_email && setNative(el, d.chess_email) && !matched.includes('account_email')) matched.push('account_email');
                          }} else if (lbl.includes('email password')) {{
                            if (d.mail_password && setNative(el, d.mail_password) && !matched.includes('email_password')) matched.push('email_password');
                          }}
                        }}
                        return {{
                          ok: true,
                          step: 'inventory_upload',
                          url: window.location.href || '',
                          matched,
                          currency: '',
                          needs_2fa: (document.body.innerText || '').toLowerCase().includes('2fa') || !!document.querySelector('input[autocomplete="one-time-code"]'),
                        }};
                      }}

                      // Step 1: /offers/v1/create Quasar/Vue 2 Chess Accounts form
                      // 1. Platform dropdown -> "All Platform" (prefer pv.options when non-empty; [] is truthy in JS!)
                      try {{
                        const findPlatformVueEl = () => {{
                          const rows = [...document.querySelectorAll('.row')];
                          for (const row of rows) {{
                            const lbl = [...row.querySelectorAll('.text-secondary, label, div')].find(
                              x => x.children.length === 0 && /^platform$/i.test((x.textContent || '').trim())
                            );
                            if (lbl) {{
                              const vEl = [...row.querySelectorAll('*')].find(
                                c => c.__vue__ && (Array.isArray(c.__vue__.options) || Array.isArray(c.__vue__.fdOptions))
                              );
                              if (vEl) return vEl;
                            }}
                          }}
                          const allDrop = [...document.querySelectorAll('div.full-width')].filter(
                            c => c.__vue__ && (Array.isArray(c.__vue__.options) || Array.isArray(c.__vue__.fdOptions))
                          );
                          const getOpts = (v) => (Array.isArray(v.options) && v.options.length ? v.options : null)
                            || (Array.isArray(v.fdOptions) && v.fdOptions.length ? v.fdOptions : null) || [];
                          const byOpt = allDrop.find(c =>
                            getOpts(c.__vue__).some(o => String(o.value || '').toLowerCase().includes('all platform'))
                          );
                          return byOpt || document.querySelector('div[data-v-2bf69b2f].full-width') || allDrop[0] || null;
                        }};
                        const platComp = findPlatformVueEl();
                        const pv = platComp && platComp.__vue__;
                        if (pv) {{
                          const opts = (Array.isArray(pv.options) && pv.options.length ? pv.options : null)
                            || (Array.isArray(pv.fdOptions) && pv.fdOptions.length ? pv.fdOptions : null) || [];
                          const chosen = opts.find(o => String(o.value || '').toLowerCase().includes('all platform')) || opts[0];
                          const curVal = String((pv.value && pv.value.value) || pv.value || (pv.selected && pv.selected.value) || '').toLowerCase();
                          if (chosen && !curVal.includes('all platform')) {{
                            if (typeof pv.onClickItem === 'function') pv.onClickItem(chosen);
                            else if (typeof pv.onClickSingle === 'function') pv.onClickSingle(chosen);
                            if (typeof pv.close === 'function') pv.close();
                          }}
                          const afterVal = String((pv.value && pv.value.value) || pv.value || (pv.selected && pv.selected.value) || (platComp.innerText || '')).toLowerCase();
                          if (afterVal.includes('all platform') || chosen) matched.push('platform');
                        }}
                      }} catch (e) {{}}

                      // 2. Title (<= 128 chars)
                      const titleEl = [...document.querySelectorAll('input:not([type="hidden"])')].find(el =>
                        /titre|title|offer name/i.test((el.placeholder || '') + ' ' + (el.getAttribute('aria-label') || ''))
                      );
                      if (titleEl && setNative(titleEl, d.title)) matched.push('title');

                      // 3. Public Offer Description (strictly sanitized — NEVER put credentials here)
                      const descEl = document.querySelector('textarea[placeholder*="description" i]') || document.querySelector('textarea');
                      if (descEl && setNative(descEl, d.description)) matched.push('description');

                      // 4. Media gallery (optional HTTPS link supported by G2G: Imgur, Postimages, Dropbox, Flickr, 500px)
                      if (d.media_url) {{
                        const mTitleEl = document.querySelector('input[placeholder*="Titre du média" i], input[placeholder*="Media title" i]');
                        const mUrlEl = document.querySelector('input[placeholder="https://"], input[placeholder*="https://" i]');
                        let mediaOk = false;
                        if (mTitleEl && setNative(mTitleEl, d.media_title || 'Chess.com Account')) mediaOk = true;
                        if (mUrlEl && setNative(mUrlEl, d.media_url)) mediaOk = true;
                        if (mediaOk) matched.push('media');
                      }}

                      // 5. Price input inside .g-select-text-input
                      let currency = '';
                      const priceBox = document.querySelector('.g-select-text-input');
                      if (priceBox) {{
                        const curHidden = priceBox.querySelector('input[type="hidden"]');
                        currency = curHidden ? String(curHidden.value || '') : '';
                        const priceInp = [...priceBox.querySelectorAll('input:not([type="hidden"])')].find(el =>
                          !/filtrer|filter/i.test(el.placeholder || '')
                        );
                        if (priceInp && setNative(priceInp, d.price)) matched.push('price');
                      }}

                      // 6. Minimum purchase quantity -> 1
                      const minContainer = document.querySelector('.input-container input:not([type="hidden"])');
                      if (minContainer && String(minContainer.value || '').trim() !== '1') {{
                        if (setNative(minContainer, '1')) matched.push('min_qty');
                      }}

                      // 7. Delivery Method (Livraison automatique / Automatic) + Instant Delivery + Global region
                      const radios = [...document.querySelectorAll('[role="radio"]')];
                      if (d.auto_delivery) {{
                        const autoRad = radios.find(r => /livraison automatique|automatic delivery/i.test((r.getAttribute('aria-label') || '') + ' ' + (r.innerText || '')));
                        if (autoRad) {{
                          if (autoRad.getAttribute('aria-checked') !== 'true') autoRad.click();
                          matched.push('auto_delivery');
                        }}
                        const instRad = radios.find(r => /livraison instantan|instant delivery/i.test((r.getAttribute('aria-label') || '') + ' ' + (r.innerText || '')));
                        if (instRad) {{
                          if (instRad.getAttribute('aria-checked') !== 'true') instRad.click();
                          matched.push('instant_delivery');
                        }}
                      }} else {{
                        const manRad = radios.find(r => /livraison manuelle|manual delivery/i.test((r.getAttribute('aria-label') || '') + ' ' + (r.innerText || '')));
                        if (manRad) {{
                          if (manRad.getAttribute('aria-checked') !== 'true') manRad.click();
                          matched.push('manual_delivery');
                        }}
                      }}
                      const globRad = radios.find(r => /^global$/i.test((r.innerText || '').trim()));
                      if (globRad && globRad.getAttribute('aria-checked') !== 'true') {{
                        globRad.click();
                        matched.push('region_global');
                      }}

                      return {{
                        ok: true,
                        step: 'create_form',
                        url: window.location.href || '',
                        matched,
                        currency,
                        needs_2fa: (document.body.innerText || '').toLowerCase().includes('2fa') || !!document.querySelector('input[autocomplete="one-time-code"]'),
                      }};
                    }})()"""
                res = self._eval_js(fill_js, timeout=6.0)
                matched = list((res or {}).get("matched") or []) if isinstance(res, dict) else []
                step = str((res or {}).get("step") or "create_form") if isinstance(res, dict) else "create_form"

                # Pass 2 (short Vue reactivity confirmation for Instant Delivery & Platform)
                if step == "create_form":
                    time.sleep(0.25)
                    confirm = self._eval_js(
                        f"""(() => {{
                          const d = {data_js};
                          const fixed = [];
                          const radios = [...document.querySelectorAll('[role="radio"]')];
                          if (d.auto_delivery) {{
                            const autoRad = radios.find(r => /livraison automatique|automatic delivery/i.test((r.getAttribute('aria-label') || '') + ' ' + (r.innerText || '')));
                            if (autoRad && autoRad.getAttribute('aria-checked') !== 'true') {{ autoRad.click(); fixed.push('auto_delivery'); }}
                            const instRad = radios.find(r => /livraison instantan|instant delivery/i.test((r.getAttribute('aria-label') || '') + ' ' + (r.innerText || '')));
                            if (instRad && instRad.getAttribute('aria-checked') !== 'true') {{ instRad.click(); fixed.push('instant_delivery'); }}
                          }}
                          // Confirm Platform actually displays "All Platform"; else open & click DOM option
                          const rows = [...document.querySelectorAll('.row')];
                          for (const row of rows) {{
                            const lbl = [...row.querySelectorAll('.text-secondary, label, div')].find(
                              x => x.children.length === 0 && /^platform$/i.test((x.textContent || '').trim())
                            );
                            if (lbl) {{
                              const vEl = [...row.querySelectorAll('*')].find(
                                c => c.__vue__ && (Array.isArray(c.__vue__.options) || Array.isArray(c.__vue__.fdOptions))
                              );
                              if (vEl) {{
                                const valNow = String((vEl.__vue__.value && vEl.__vue__.value.value) || vEl.innerText || '').toLowerCase();
                                if (!valNow.includes('all platform')) {{
                                  if (typeof vEl.__vue__.open === 'function') vEl.__vue__.open();
                                  else vEl.click();
                                  fixed.push('platform_open');
                                }}
                              }}
                              break;
                            }}
                          }}
                          return fixed;
                        }})()""",
                        timeout=3.0,
                    )
                    if isinstance(confirm, list) and "platform_open" in confirm:
                        time.sleep(0.18)
                        clicked_opt = self._eval_js(
                            """(() => {
                              const opt = [...document.querySelectorAll('.q-menu .q-item, .g-menu .q-item, [role="option"], div, span')].find(
                                el => el.children.length === 0 && /^all platform$/i.test((el.textContent || '').trim()) && el.offsetParent !== null
                              );
                              if (opt) { opt.click(); return true; }
                              return false;
                            })()""",
                            timeout=2.0,
                        )
                        if clicked_opt and "platform" not in matched:
                            matched.append("platform")
                    if isinstance(confirm, list):
                        for f in confirm:
                            if f != "platform_open" and f not in matched:
                                matched.append(f)
                self._send_cdp("Page.bringToFront")
                self._log(
                    f"G2G pré-rempli ({step}, {len(matched)} champ(s) : {', '.join(matched) or 'aucun'})",
                    "ok" if matched else "info",
                )
                return {
                    "ok": True,
                    "step": step,
                    "url": str((res or {}).get("url") or G2G_CHESS_CREATE_URL),
                    "matched_fields": matched,
                    "currency": str((res or {}).get("currency") or ""),
                    "uploaded_image": "media" in matched,
                    "delivery_payload": payload_txt,
                    "needs_2fa": bool((res or {}).get("needs_2fa")),
                }
            except Exception as exc:
                self._log(f"Erreur pré-remplissage G2G : {exc}", "error")
                return {"ok": False, "error": str(exc)}
