"""Headless UI regression tests. No Qt bridge, live account, or network access."""
import unittest
from pathlib import Path
from urllib.parse import urlsplit

try:
    from playwright.sync_api import sync_playwright
except ImportError:
    sync_playwright = None


UI = Path(__file__).resolve().parent / "ui"


@unittest.skipUnless(sync_playwright, "Playwright is optional")
class WorkspaceTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        engine = sync_playwright().start()
        cls.addClassCleanup(engine.stop)
        if not Path(engine.chromium.executable_path).exists():
            raise unittest.SkipTest("Playwright Chromium is not installed")
        cls.browser = engine.chromium.launch(headless=True)
        cls.addClassCleanup(cls.browser.close)

    def setUp(self):
        self.errors = []
        self.page = self.browser.new_page(
            viewport={"width": 1134, "height": 780}, reduced_motion="reduce"
        )
        self.addCleanup(self.page.close)
        self.page.set_default_timeout(3000)
        self.page.on("pageerror", lambda error: self.errors.append(str(error)))
        self.page.route("**/*", self.serve)
        self.accounts = [
            {"profile_id": f"p{i}", "username": f"Demo{i}", "label": f"Profile {i}",
             "status": "ready" if i < 24 else "sold", "banned": i == 45}
            for i in range(46)
        ]

    def tearDown(self):
        self.assertEqual(self.errors, [])

    def serve(self, route):
        url = urlsplit(route.request.url)
        files = {
            "/": "sale/index.html", "/sale.js": "sale/sale.js", "/sale.css": "sale/sale.css",
            "/index.html": "index.html", "/app.js": "app.js", "/style.css": "style.css",
        }
        if url.hostname == "ui.test" and route.request.method == "GET":
            if url.path in files:
                return route.fulfill(path=UI / files[url.path])
            if url.path == "/api/state":
                return route.fulfill(json={
                    "ok": True, "accounts": self.accounts,
                    "market_quotas": {"brackets": [{"key": "2000", "quota": 10}]},
                })
            if url.path in ("/logo.jpg", "/g2g-logo.jpg", "/favicon.ico", "/favicon.svg", "/arbitrage-logo.svg"):
                return route.fulfill(status=204)
        if not url.path.endswith("qwebchannel.js"):
            self.errors.append(url.path)
        route.abort()

    def desktop(self):
        self.page.goto("http://ui.test/index.html", wait_until="networkidle")
        self.page.evaluate("msg => handleBackendEvent(JSON.stringify(msg))", {
            "type": "init",
            "config": {
                "last_tab": "autopilot", "active_browser_profile": "p0",
                "browser_profiles": [dict(a, id=a["profile_id"]) for a in self.accounts],
            },
            "reserve": {"entries": [{"id": 1, "email": "demo@example.org", "status": "created"}]},
        })

    def test_sidebar_and_tabs(self):
        self.desktop()
        p = self.page
        p.click("#toggleAccounts")
        self.assertFalse(p.is_visible("#accounts"))
        p.keyboard.press("Control+k")
        self.assertTrue(p.locator("#accSearchInput").evaluate("el => el === document.activeElement"))
        p.fill("#accSearchInput", "Demo41")
        self.assertEqual(p.locator(".acc-row-card").count(), 1)
        p.click(".acc-card-name")
        self.assertEqual(p.inner_text("#activeAccName"), "Demo41")
        for width in (520, 780, 1041, 1134):
            p.set_viewport_size({"width": width, "height": 720})
            for name in ("Game", "History", "Analysis", "Autopilot"):
                p.click("#tabBtn" + name)
                self.assertTrue(p.is_visible("#tab" + name))
                self.assertEqual(p.locator(".tab-pane:visible").count(), 1)
                self.assertTrue(p.locator(".workspace-scroll").evaluate(
                    "el => el.scrollWidth <= el.clientWidth + 1"
                ), (width, name))
        p.set_viewport_size({"width": 520, "height": 620})
        p.click("#toggleAccounts")
        p.click("#btnOpenReserveModal")
        self.assertEqual(p.get_attribute("#resCredChessPw", "type"), "password")
        p.keyboard.press("Escape")
        self.assertFalse(p.is_visible("#reserveModal"))
        p.keyboard.press("Escape")
        self.assertFalse(p.is_visible("#accounts"))

    def test_monitor_and_live_refresh(self):
        self.desktop()
        p = self.page
        p.click("#tabAutopilot summary")
        p.click('#apWinrateSeg [data-winrate="80"]')
        self.assertIn("80%", p.inner_text("#apOptionsSummary"))
        p.click('[aria-controls="apMarketQuotasCard"]')
        p.set_viewport_size({"width": 1600, "height": 900})
        p.evaluate("""msg => handleBackendEvent(JSON.stringify(msg))""", {
            "type": "market_quotas",
            "market_quotas": {
                "brackets": [
                    {"key": "2000", "label": "2000–2099", "quota": 10, "listed": 8, "price": 1.98},
                    {"key": "2100", "label": "2100–2199", "quota": 10, "listed": 7, "price": 2.48},
                    {"key": "2200", "label": "2200–2299", "quota": 10, "listed": 3, "price": 2.98},
                    {"key": "2300", "label": "2300–2399", "quota": 10, "listed": 2, "price": 3.98},
                    {"key": "2400", "label": "2400+", "quota": 10, "listed": 1, "price": 7.98},
                ],
                "stock_brackets": [
                    {"key": "fresh_800", "label": "Fresh 800", "price": 0.05, "listed": 11, "ready": 0,
                     "accounts": [{"profile_id": f"f{i}", "username": f"Fresh{i}", "elo": 800} for i in range(11)]},
                    {"key": "fresh_1500", "label": "Fresh 1500", "price": 0.10, "listed": 5, "ready": 0,
                     "accounts": [{"profile_id": f"g{i}", "username": f"Neo{i}", "elo": 1500} for i in range(5)]},
                    {"key": "1200", "label": "1200+", "price": 0.08, "listed": 4, "ready": 0,
                     "accounts": [{"profile_id": f"a{i}", "username": f"Loss12{i}", "elo": 1260} for i in range(4)]},
                    {"key": "1300", "label": "1300+", "price": 0.08, "listed": 2, "ready": 0,
                     "accounts": [{"profile_id": f"b{i}", "username": f"Loss13{i}", "elo": 1338} for i in range(2)]},
                ],
                "total_listed": 21,
                "total_stock_listed": 22,
                "total_listed_all": 43,
                "total_quota": 50,
            },
        })
        self.assertEqual(p.locator(".ap-quota-stock-grid .ap-quota-stock").count(), 4)
        self.assertEqual(p.locator(".ap-quota-climb-grid .ap-quota-tile").count(), 5)
        self.assertTrue(p.locator(".ap-quota-stock", has_text="Fresh 800").count() == 1)
        self.assertIn("11", p.locator(".ap-quota-stock", has_text="Fresh 800").inner_text())
        climb = p.locator(".ap-quota-climb-grid .ap-quota-tile")
        self.assertEqual(climb.count(), 5)
        y2000 = climb.nth(0).bounding_box()["y"]
        y2400 = climb.nth(4).bounding_box()["y"]
        self.assertLessEqual(y2400 - y2000, 160)
        h800 = p.locator(".ap-quota-stock", has_text="Fresh 800").bounding_box()["height"]
        h1300 = p.locator(".ap-quota-stock", has_text="1300+").bounding_box()["height"]
        self.assertLess(abs(h800 - h1300), 8)
        self.assertLess(h800, 130)
        field = p.locator(".ap-quota-input").first
        field.fill("21")
        p.evaluate("renderMarketQuotas()")
        self.assertEqual(field.input_value(), "21")
        p.click('[aria-controls="apFleetPanel"]')
        self.assertTrue(p.is_visible("#apFleetPanel"))
        p.click('[aria-controls="apProgressPanel"]')
        self.assertTrue(p.is_visible("#apLogList"))

    def test_pool_ready_and_filter_selection(self):
        self.page.goto("http://ui.test/index.html", wait_until="networkidle")
        ready_accs = [
            {
                "profile_id": f"p{i}",
                "username": f"Demo{i}",
                "label": f"Profile {i}",
                "status": "ready" if i < 3 else "sold",
                "banned": False,
                "blitz": 2150 if i < 3 else 1500,
            }
            for i in range(6)
        ]
        self.page.evaluate("msg => handleBackendEvent(JSON.stringify(msg))", {
            "type": "init",
            "config": {
                "last_tab": "autopilot",
                "active_browser_profile": "p0",
                "browser_profiles": [dict(a, id=a["profile_id"]) for a in ready_accs],
            },
            "sale_statuses": {a["profile_id"]: a["status"] for a in ready_accs},
            "badges": {
                a["username"].lower(): {"blitz": a["blitz"], "banned": False, "modes": [{"code": "B", "rating": a["blitz"]}]}
                for a in ready_accs
            },
            "market_quotas": {
                "brackets": [{"key": "2000", "quota": 10}, {"key": "2400", "quota": 10, "deficit": 10}],
                "ready_accounts": [{"profile_id": f"p{i}", "username": f"Demo{i}", "elo": 2020} for i in range(3)],
            },
            "pool_state": {
                "states_by_profile": {f"p{i}": "goal_reached" for i in range(6)},
            },
        })
        p = self.page
        p.click("details.fold:has(#apPoolPickChips) > summary")
        # Ready accounts marked goal_reached ('Objectif OK') stay visible & selectable in #apPoolPickChips; sold accounts stay hidden
        self.assertEqual(p.locator("#apPoolPickChips .ap-pool-chip").count(), 3)
        self.assertIn("OK", p.locator("#apPoolPickChips .ap-pool-chip").first.inner_text())
        p.click("#btnApPoolReady")
        self.assertEqual(p.inner_text("#apPoolSelCount"), "3/3")
        p.click("#btnApPoolNone")
        self.assertEqual(p.inner_text("#apPoolSelCount"), "0/3")
        p.click('#accFilterBar [data-filter="ready"]')
        p.click("#btnApPoolFilter")
        self.assertEqual(p.inner_text("#apPoolSelCount"), "3/3")
        # Prêts à publier also exposes smart quota climb (≤ 2400) for ready accounts
        self.assertTrue(p.locator(".ap-ready-actions button", has_text="Répartir quotas").count() == 1)
        p.click("#tabAutopilot summary")
        self.assertIn("2200", p.inner_text("#apTargetEloModeBadge"))
        p.click('#apSmartMaxEloSeg [data-maxelo="2100"]')
        self.assertEqual(p.inner_text("#apTargetEloModeBadge"), "Auto ≤ 2100")

    def test_sale_forms_and_refresh(self):
        p = self.page
        p.goto("http://ui.test/", wait_until="networkidle")
        p.fill("#accTitle", "Mon annonce")
        p.click("#tabBtnPrep")
        p.click("#prepPw + button")
        self.assertFalse(p.is_visible("#prepPw.pw-masked"))
        p.click("#tabBtnReserve")
        p.click("#tabBtnPrep")
        self.assertTrue(p.is_visible("#prepPw.pw-masked"))
        p.click("#tabBtnQuotas")
        p.fill(".quota-input", "19")
        p.click("#tabBtnSettings")
        p.evaluate("refreshState(true)")
        p.click("#tabBtnQuotas")
        self.assertEqual(p.input_value(".quota-input"), "19")
        self.assertTrue(p.is_visible("#quotaDraftHint"))
        p.click("#tabBtnSell")
        self.assertEqual(p.input_value("#accTitle"), "Mon annonce")
        p.click("#tabBtnSold")
        p.evaluate("window.scrollTo(0, 1400)")
        p.click("#tabBtnSell")
        self.assertGreater(p.locator("#selTitle").bounding_box()["y"],
                           p.locator(".tabs").bounding_box()["height"])
        p.click("#tabBtnSold")
        p.select_option("#soldFilter", "banned")
        self.assertEqual(p.locator(".sold-row").count(), 1)
        p.fill("#soldSearch", "Demo45")
        p.click(".sold-row button")
        self.assertIn("Demo45", p.inner_text("#selTitle"))
        self.assertEqual(p.get_attribute(".acc-item.active", "data-pid"), "p45")
        self.assertTrue(p.is_visible("#paneSell"))

        # Swapping to G2G switches topbar + opens #paneG2g with readable Auto-Delivery payload (toggleable), then swaps back to Eldorado cleanly
        p.click("#btnMktG2g")
        self.assertTrue(p.is_visible("#paneG2g"))
        self.assertFalse(p.is_visible("#paneSell"))
        self.assertEqual(p.inner_text("#topbarTitle"), "Ventes G2G")
        self.assertTrue(p.is_visible("#g2gDeliveryPayload"))
        self.assertFalse(p.is_visible("#g2gDeliveryPayload.pw-masked"))
        p.click("#toggleG2gPayload")
        self.assertTrue(p.is_visible("#g2gDeliveryPayload.pw-masked"))
        p.click("#toggleG2gPayload")
        self.assertFalse(p.is_visible("#g2gDeliveryPayload.pw-masked"))
        p.click("#btnMktEldorado")
        self.assertTrue(p.is_visible("#paneSell"))
        self.assertEqual(p.inner_text("#topbarTitle"), "Ventes Eldorado")

    def test_creator_mix_modal_controls(self):
        self.desktop()
        p = self.page
        p.evaluate("window._capturedCreateOpts = []; bridge = { create_account_from_reserve: (s) => window._capturedCreateOpts.push(JSON.parse(s)) };")
        p.click("#btnOpenReserveModal")
        p.wait_for_selector("#reserveModal:not(.hidden)")
        self.assertTrue(p.is_visible("#resCount1500"))
        self.assertTrue(p.is_visible("#resCount800"))
        self.assertTrue(p.is_checked("#chkResFreshBundle"))
        p.click("#btnMix10x10")
        self.assertEqual(p.input_value("#resCount1500"), "10")
        self.assertEqual(p.input_value("#resCount800"), "10")
        self.assertTrue(p.is_checked("#chkResFreshOnly"))
        self.assertTrue(p.is_checked("#chkResFreshBundle"))
        self.assertIn("20", p.inner_text("#resBatchTotalBadge"))
        self.assertEqual(p.inner_text("#btnResCreateAuto"), "Créer 20 comptes (10× 800 + 10× 1500)")
        p.click("#btnResCreateAuto")
        sent = p.evaluate("window._capturedCreateOpts[0]")
        self.assertEqual(sent["count_800"], 10)
        self.assertEqual(sent["count_1500"], 10)
        self.assertTrue(sent["fresh_sell_only"])
        self.assertTrue(sent["fresh_bundle"])

    def test_ap_running_pill_switches_without_pushconfig_and_caps_logs(self):
        self.desktop()
        p = self.page
        p.evaluate("""() => {
            window._updCount = 0;
            bridge = { update_config: () => { window._updCount += 1; } };
            apStatesByProfile['p1'] = { profile_id: 'p1', running: true, wins: 1, losses: 0, phase: 'playing' };
            apStatesByProfile['p2'] = { profile_id: 'p2', running: true, wins: 2, losses: 1, phase: 'playing' };
            apLogsByProfile['p2'] = Array.from({ length: 260 }, (_, i) => ({ kind: 'info', line: 'Log ' + i }));
            renderApAccountStrip();
        }""")
        p.locator("#apRunningStrip .ap-run-pill").nth(1).click()
        self.assertEqual(p.evaluate("window._updCount"), 0)
        self.assertEqual(p.evaluate("currentState.autopilot_profile_id"), "p2")
        self.assertEqual(p.locator("#apLogList .ap-log-row").count(), 200)
        self.assertIn("Log 259", p.locator("#apLogList .ap-log-row").last.inner_text())

    def test_blitz_3_2_lobby_js_matches_en_fr_and_keeps_blitz_category(self):
        from autopilot import TIME_CONTROL_META, build_inspect_lobby_js, normalize_time_control
        meta32 = TIME_CONTROL_META["3|2"]
        meta3 = TIME_CONTROL_META["3"]
        self.assertEqual(meta32["category"], "blitz")
        self.assertEqual(meta32["category"], meta3["category"])
        self.assertEqual(meta32["api_key"], "chess_blitz")
        for raw in ("3 | 2", "3|2", "3 min | 2", "3 min | 2 s", "3+2", "3 + 2", "3 min + 2 s"):
            self.assertEqual(normalize_time_control(raw), "3|2")

        p = self.page
        script = build_inspect_lobby_js(meta32["label"], meta32["matches"])
        p.route("https://www.chess.com/play/online", lambda r: r.fulfill(
            content_type="text/html",
            body="""<html><body>
              <button data-cy="new-game-time-selector-button" style="width:180px;height:40px;">3 min</button>
              <div class="time-selector-category-component" style="margin-top:80px;">
                <button style="width:120px;height:36px;">3 min | 2 s</button>
                <button style="width:120px;height:36px;">5 min</button>
              </div>
            </body></html>""",
        ))
        p.goto("https://www.chess.com/play/online")
        res = p.evaluate(script)
        self.assertIsNotNone(res)
        self.assertEqual(normalize_time_control(res["selectedTimeText"]), "3")
        self.assertIsNotNone(res["timeOptionRect"])


if __name__ == "__main__":
    unittest.main()

