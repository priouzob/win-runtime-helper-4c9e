"""Offline regressions for strength calibration and stopped-session diagnostics."""
import json
import itertools
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import MagicMock, patch

from autopilot import AutopilotWorker, _GameWatchdog
from config import AppConfig
from board_reader import ChessComReader
from engines import EngineResult, StockfishManager, UnifiedEngineService, compute_adaptive_base_elo
from winrate_control import plan_game_strength
import chess
import chess.engine


class StrengthTests(unittest.TestCase):
    def test_account_rating_does_not_cap_result_based_strength(self):
        parameters = dict(target_elo=1800, my_rating=886, opp_rating=890,
                          target_winrate=70, game_roll=100)
        self.assertEqual(compute_adaptive_base_elo(**parameters), 1130)
        self.assertEqual(compute_adaptive_base_elo(
            **parameters, apply_rating_ceiling=False), 1800)

    def test_lower_account_rating_cannot_reduce_the_calibrated_baseline(self):
        levels = [
            compute_adaptive_base_elo(
                1800, my_rating=rating, opp_rating=890, target_winrate=70,
                game_roll=100, apply_rating_ceiling=False)
            for rating in (1500, 1200, 886, 800)
        ]
        self.assertEqual(levels, [1800] * 4)

    def test_low_rating_bootstrap_and_losses_increase_absolute_strength(self):
        parameters = dict(username="DemoPlayer", profile_id="acc_5",
                          time_control="3", target=70, opponent_elo=899, ceiling=2600)
        plan = plan_game_strength([], **parameters)
        self.assertEqual(plan["winrate_baseline_elo"], 1320)
        history = []
        previous = plan["winrate_baseline_elo"]
        for game_number, opponent in enumerate((899, 790, 710, 650)):
            history.append({
                **plan,
                "play_mode": "autopilot", "my_username": "DemoPlayer",
                "profile_id": "acc_5", "wdl": "D",
                "game_url": f"https://www.chess.com/game/live/{game_number}",
            })
            plan = plan_game_strength(history, **{**parameters, "opponent_elo": opponent})
            self.assertGreater(plan["winrate_baseline_elo"], previous)
            self.assertEqual(plan["target_winrate"], 70)
            previous = plan["winrate_baseline_elo"]

    def test_winrate_counts_remain_isolated_and_draws_are_not_wins(self):
        parameters = dict(username="DemoPlayer", profile_id="acc_5",
                          time_control="3", target=70, opponent_elo=899, ceiling=2600)
        base = dict(play_mode="autopilot", my_username="DemoPlayer", profile_id="acc_5",
                    time_control="3", target_winrate=70, winrate_control_version=1)
        rows = [{**base, "wdl": result, "game_url": f"https://www.chess.com/game/{i}"}
                for i, result in enumerate(("V", "N", "D", "?"))]
        rows += [{**rows[0], "my_username": "Other", "game_url": "https://www.chess.com/game/4"},
                 {**rows[0], "time_control": "10", "game_url": "https://www.chess.com/game/5"}]
        result = plan_game_strength(rows, **parameters)
        self.assertEqual(result["winrate_sample_size"], 3)
        self.assertEqual(result["winrate_observed_pct"], 33.3)
        self.assertEqual(result["winrate_control_version"], 2)

    def test_seventy_percent_results_do_not_cause_strength_to_drift_upward(self):
        parameters = dict(username="Player", profile_id="test", time_control="3",
                          target=70, opponent_elo=1600, ceiling=2600)
        history = []
        initial = plan_game_strength(history, **parameters)
        plan = initial
        for game_number, result in enumerate(["V"] * 7 + ["D"] * 3):
            history.append({
                **plan, "my_username": "Player", "profile_id": "test",
                "play_mode": "autopilot", "wdl": result,
                "game_url": f"https://offline/game/{game_number}",
            })
            plan = plan_game_strength(history, **parameters)
        self.assertEqual(plan["winrate_observed_pct"], 70)
        self.assertEqual(plan["winrate_baseline_elo"], initial["winrate_baseline_elo"])
        self.assertEqual(plan_game_strength(history, **parameters), plan)

    def test_native_move_is_not_replaced_by_an_additional_random_choice(self):
        board = chess.Board()
        for san in ("e4", "e5", "Nf3", "Nc6"):
            board.push_san(san)
        engine = MagicMock()
        engine.analyse.return_value = [{
            "pv": [chess.Move.from_uci("f1c4")],
            "score": chess.engine.PovScore(chess.engine.Cp(20), chess.WHITE),
        }]
        engine.play.return_value = chess.engine.PlayResult(chess.Move.from_uci("h2h3"), None)
        manager = StockfishManager()
        with patch.object(manager, "_ensure_started", return_value=engine) as start:
            result = manager.analyze(board, AppConfig(result_based_strength=True),
                                     target_elo=1320, clock_sec=5)
        self.assertEqual(result.selected_move, "h2h3")
        self.assertEqual(start.call_args.args[1], 1320)
        engine.play.assert_called_once()

    def test_calibrated_analysis_skips_extra_strength_degradation(self):
        service = UnifiedEngineService()
        cfg = AppConfig(result_based_strength=True)
        original = EngineResult(selected_move="e2e4", candidates=[])
        with patch.object(service.sf, "analyze", return_value=original) as analyze, \
                patch.object(service, "_attach_true_eval", side_effect=lambda board, result, *args, **kwargs: result), \
                patch.object(service, "_apply_maia_hybrid") as maia, \
                patch.object(service, "_apply_human_error_rate") as errors, \
                patch.object(service, "_guard_anti_blunder") as guard:
            result = service._analyze_human_elo(chess.Board(), cfg, 1320, clock_sec=5, my_rating=800)
        self.assertEqual(result.effective_elo, 1320)
        self.assertEqual(analyze.call_args.kwargs["target_elo"], 1320)
        maia.assert_not_called()
        errors.assert_not_called()
        guard.assert_not_called()


class WatchdogTests(unittest.TestCase):
    def test_missing_reads_are_bounded_and_recovery_clears_the_timer(self):
        watch = _GameWatchdog()
        self.assertFalse(watch.missing(10))
        self.assertFalse(watch.missing(21))
        self.assertTrue(watch.missing(22))
        watch.observe("position", False, 120, 23)
        self.assertFalse(watch.missing(100))
        self.assertTrue(watch.missing(112))

    def test_long_opponent_turn_is_allowed(self):
        watch = _GameWatchdog()
        self.assertFalse(watch.observe("position", False, 180, 0))
        self.assertFalse(watch.observe("position", False, 180, 120))
        self.assertFalse(watch.observe("next", True, 180, 150))
        self.assertFalse(watch.observe("next", True, 165, 169))
        self.assertTrue(watch.observe("next", True, 160, 170))

    def test_changed_board_restarts_our_turn_budget(self):
        watch = _GameWatchdog()
        watch.observe("first", True, 180, 0)
        self.assertFalse(watch.observe("second", True, 170, 19))
        self.assertFalse(watch.observe("second", True, 160, 38))
        self.assertTrue(watch.observe("second", True, 150, 39))

    def test_low_clock_budget_does_not_extend_when_polled(self):
        watch = _GameWatchdog()
        watch.observe("position", True, 12, 0)
        self.assertFalse(watch.observe("position", True, 10, 2))
        self.assertTrue(watch.observe("position", True, 9, 3))


class SessionFaultTests(unittest.TestCase):
    def test_existing_wins_are_counted_at_start_and_reduce_next_game_strength(self):
        with TemporaryDirectory() as folder:
            root = Path(folder)
            (root / "history").mkdir()
            rows = [{
                "my_username": "Htn_PZ", "profile_id": "acc_7",
                "play_mode": "autopilot", "time_control": "3",
                "target_winrate": 70, "winrate_control_version": 1,
                "wdl": "V", "game_url": f"https://www.chess.com/game/live/{i}",
            } for i in (1, 2)]
            (root / "history" / "session_history.json").write_text(json.dumps(rows), encoding="utf-8")
            with patch("autopilot.ChessComReader"), patch("autopilot.UnifiedEngineService"):
                cfg = AppConfig(autopilot_target_winrate=70, autopilot_time_control="3")
                worker = AutopilotWorker(root, cfg, {"id": "acc_7", "username": "Htn_PZ"},
                                         lambda state: None, lambda line, kind: None)
                self.assertEqual(worker.state.winrate_observed_pct, 100)
                self.assertEqual(worker.state.winrate_sample_size, 2)
                first = worker._get_winrate_plan(opponent_rating=1716)
                repeated = worker._get_winrate_plan(opponent_rating=1716)
                self.assertEqual(first, repeated)
                self.assertLess(first["winrate_baseline_elo"], 1863)

    def test_fault_is_archived_and_error_cleanup_keeps_browser_open(self):
        with TemporaryDirectory() as folder:
            root = Path(folder)
            reader = MagicMock()
            reader.launch_stealth_browser.side_effect = RuntimeError("offline test fault")
            with patch("autopilot.ChessComReader", return_value=reader), \
                    patch("autopilot.UnifiedEngineService"), \
                    patch("autopilot._find_cdp_port_owning_dir", return_value=None), \
                    patch("autopilot.close_cdp_browser") as close_browser, \
                    patch("autopilot.logging"):
                worker = AutopilotWorker(
                    root, AppConfig(autopilot_headless=True),
                    {"id": "acc_5", "username": "DemoPlayer"},
                    lambda state: None, lambda line, kind: None)
                worker._run_loop()
                self.assertEqual(worker.state.phase, "error")
                self.assertFalse(worker.state.running)
                close_browser.assert_not_called()
                reader.close.assert_called_once()
            incidents = list((root / "history" / "incidents").glob("*.json"))
            self.assertEqual(len(incidents), 1)
            record = json.loads(incidents[0].read_text(encoding="utf-8"))
            self.assertEqual(record["my_username"], "DemoPlayer")
            self.assertEqual(record["profile_id"], "acc_5")
            self.assertIn("offline test fault", record["reason"])


class CdpDeadlineTests(unittest.TestCase):
    def test_unrelated_events_cannot_extend_response_wait_forever(self):
        for operation in ("send_cdp", "_evaluate_js"):
            with self.subTest(operation=operation):
                reader = ChessComReader()
                socket = MagicMock()
                socket.recv.return_value = '{"method": "event", "params": {}}'
                reader._ws = socket
                reader._connected = True
                ticks = itertools.count()
                with patch("board_reader.time.monotonic", side_effect=lambda: next(ticks) * 0.5), \
                        patch("board_reader.connect", return_value=socket), \
                        patch.object(reader, "_find_chess_ws_url", return_value="ws://offline"):
                    if operation == "send_cdp":
                        result = reader.send_cdp("Page.test", timeout=1.5)
                    else:
                        result = reader._evaluate_js("1 + 1")
                self.assertIsNone(result)
                self.assertFalse(reader.is_connected())
                self.assertLessEqual(socket.recv.call_count, 6)


class HeadlessParityTests(unittest.TestCase):
    def test_headless_stealth_enables_focus_emulation_64bit_meta_and_1080p_bounds(self):
        reader = ChessComReader()
        reader._is_headless = True
        reader._ws = MagicMock()
        reader._connected = True
        sent = []
        with patch.object(reader, "send_cdp", side_effect=lambda m, p=None, timeout=2.0: sent.append((m, p)) or {}), \
                patch.object(reader, "_evaluate_js", return_value=None):
            reader._apply_headless_stealth()
        methods = dict(sent)
        self.assertIn("Page.enable", methods)
        self.assertEqual(methods.get("Emulation.setFocusEmulationEnabled"), {"enabled": True})
        ua_meta = methods["Emulation.setUserAgentOverride"]["userAgentMetadata"]
        self.assertEqual(ua_meta["bitness"], "64")
        self.assertFalse(ua_meta["wow64"])

        # Mouse coordinates below 860px (e.g. rank 1 on 1080p) must not be clipped at 858px
        dispatched = []
        with patch.object(reader, "send_cdp", side_effect=lambda m, p=None, timeout=2.0: dispatched.append((m, p)) or {}):
            reader._cdp_dispatch_mouse("mousePressed", 950.0, 960.0, button="left", buttons=1, click_count=1)
        self.assertEqual(dispatched[0][1]["y"], 960.0)

    def test_engine_think_time_is_subtracted_from_human_delay(self):
        from autopilot import _remaining_human_delay_after_engine

        # Target human delay 2.5s, Stockfish already took 1.7s -> only sleep 0.8s
        self.assertAlmostEqual(_remaining_human_delay_after_engine(2.5, 1.7, 15.0, 4.0), 0.8)
        # Stockfish took 3.1s (>= 2.5s target) -> 0.0s extra pause
        self.assertEqual(_remaining_human_delay_after_engine(2.5, 3.1, 15.0, 4.0), 0.0)
        # Watchdog deadline still caps the remaining pause safely
        self.assertAlmostEqual(_remaining_human_delay_after_engine(5.0, 0.2, 4.5, 4.0), 0.5)

    def test_stop_after_game_flag_leaves_live_game_running_until_finish(self):
        import tempfile
        from autopilot import AutopilotWorker
        from config import AppConfig

        with tempfile.TemporaryDirectory() as tmp:
            states = []
            with patch("autopilot.ChessComReader"), patch("autopilot.UnifiedEngineService"):
                worker = AutopilotWorker(
                    Path(tmp),
                    AppConfig(autopilot_headless=False),
                    {"id": "acc_1", "username": "PlayUser", "dir": "browser_profiles/acc_1"},
                    lambda st: states.append(st.to_dict()),
                    lambda line, kind: None,
                )
            worker.state.phase = "playing"
            worker.request_stop_after_game()
            self.assertFalse(worker.stop_event.is_set())
            self.assertTrue(worker.stop_after_game_event.is_set())
            self.assertTrue(worker.state.stop_after_game)
            self.assertTrue(states[-1]["stop_after_game"])

            from autopilot import build_inspect_lobby_js
            lobby_js = build_inspect_lobby_js("3 min", ["3 min"])
            self.assertIn("fermer", lobby_js)
            self.assertIn("bt === '×'", lobby_js)
            self.assertIn("hasActiveTurnClock || hasLiveGameControls", lobby_js)
            self.assertIn("hasResultBanner", lobby_js)

    def test_phantom_moves_are_blocked_when_game_ended_or_only_lobby_board_visible(self):
        import tempfile
        import chess
        import autopilot as ap_mod
        from autopilot import AutopilotWorker
        from board_reader import BoardSnapshot
        from config import AppConfig
        from engines import EngineResult

        with tempfile.TemporaryDirectory() as tmp:
            logs: list[str] = []
            with patch("autopilot.ChessComReader") as MockReader, patch("autopilot.UnifiedEngineService") as MockEng, \
                 patch("autopilot._find_cdp_port_owning_dir", return_value=None):
                reader_inst = MockReader.return_value
                eng_inst = MockEng.return_value

                worker = AutopilotWorker(
                    Path(tmp),
                    AppConfig(autopilot_headless=False, autopilot_time_control="3"),
                    {"id": "acc_1", "username": "RealPlayer", "dir": "browser_profiles/acc_1"},
                    lambda st: None,
                    lambda line, kind: logs.append(line),
                )

                # Case A: DOM says inGame=True on decorative /play/online (no /game/, no clock/controls, ply 0)
                # Case B: Game already ended (snap.game_result='1-0') on /game/live/999 even if modal dismissed
                # Then stop_event stops cleanly
                snap_lobby = BoardSnapshot(
                    chess.STARTING_BOARD_FEN, chess.WHITE, False, 0, (0, 0, 800, 800),
                    my_username="RealPlayer", opp_username="Opponent",
                    game_url="https://www.chess.com/play/online",
                )
                snap_ended = BoardSnapshot(
                    chess.STARTING_BOARD_FEN, chess.WHITE, False, 6, (0, 0, 800, 800),
                    san_moves=["e4", "e5", "Nf3", "Nc6", "Bb5", "a6"],
                    my_username="RealPlayer", opp_username="Rival",
                    game_url="https://www.chess.com/game/live/999",
                    game_result="1-0",
                )
                dom_call = {"n": 0}

                def _eval_js(_expr):
                    dom_call["n"] += 1
                    idx = dom_call["n"]
                    if idx == 1:
                        return {"username": "RealPlayer", "inGame": False, "gameOver": {"visible": False}}
                    if idx == 2:
                        return {"url": "https://www.chess.com/play/online", "username": "RealPlayer", "inGame": True, "hasActiveTurnClock": False, "hasLiveGameControls": False, "gameOver": {"visible": False}}
                    if idx == 3:
                        return {"url": "https://www.chess.com/game/live/999", "username": "RealPlayer", "inGame": True, "hasActiveTurnClock": False, "hasLiveGameControls": False, "gameOver": {"visible": False}}
                    worker.stop_event.set()
                    return {"url": "https://www.chess.com/play/online", "username": "RealPlayer", "inGame": False, "gameOver": {"visible": False}}

                reader_inst.evaluate_js.side_effect = _eval_js
                reader_inst.read_snapshot.side_effect = [snap_lobby, snap_ended]
                reader_inst.is_connected.return_value = True
                worker._wait = lambda _sec: worker.stop_event.is_set()

                with patch.object(ap_mod, "fetch_chesscom_category_rating", return_value=1500):
                    worker._run_loop()

                eng_inst.analyze.assert_not_called()
                reader_inst.human_cdp_move.assert_not_called()
                self.assertFalse(any("Analyse #" in l for l in logs))

                # Case C: Live game starts, then game ends DURING think delay -> abort before moving!
                logs2: list[str] = []
                eng_inst.reset_mock()
                reader_inst.reset_mock()
                worker2 = AutopilotWorker(
                    Path(tmp),
                    AppConfig(autopilot_headless=False, autopilot_time_control="3"),
                    {"id": "acc_1", "username": "RealPlayer", "dir": "browser_profiles/acc_1"},
                    lambda st: None,
                    lambda line, kind: logs2.append(line),
                )
                snap_live = BoardSnapshot(
                    chess.STARTING_BOARD_FEN, chess.WHITE, False, 0, (0, 0, 800, 800),
                    my_username="RealPlayer", opp_username="Rival",
                    game_url="https://www.chess.com/game/live/555",
                    my_clock_sec=180.0, opp_clock_sec=180.0,
                )
                eng_inst.analyze.return_value = EngineResult(
                    selected_move="e2e4", candidates=[], source_label="Stockfish",
                    true_eval_cp=25, effective_elo=2000,
                )
                c_dom = {"n": 0}

                def _eval_js2(_expr):
                    c_dom["n"] += 1
                    idx = c_dom["n"]
                    if idx == 1:
                        return {"username": "RealPlayer", "inGame": False, "gameOver": {"visible": False}}
                    if idx == 2:
                        return {"url": "https://www.chess.com/game/live/555", "username": "RealPlayer", "inGame": True, "hasActiveTurnClock": True, "hasLiveGameControls": True, "gameOver": {"visible": False}}
                    # confirm_dom right after delay_sec sees game ended!
                    worker2.stop_event.set()
                    return {"url": "https://www.chess.com/game/live/555", "username": "RealPlayer", "inGame": False, "gameOver": {"visible": True, "resultText": "1-0"}}

                reader_inst.evaluate_js.side_effect = _eval_js2
                reader_inst.read_snapshot.side_effect = [snap_live]
                reader_inst.is_connected.return_value = True
                worker2._wait = lambda _sec: worker2.stop_event.is_set()

                with patch.object(ap_mod, "fetch_chesscom_category_rating", return_value=1500):
                    worker2._run_loop()

                reader_inst.human_cdp_move.assert_not_called()

    def test_click_dom_rect_validates_coords_clamps_jitter_and_falls_back_to_dom_click(self):
        import tempfile
        from autopilot import AutopilotWorker
        from config import AppConfig

        with tempfile.TemporaryDirectory() as tmp:
            with patch("autopilot.ChessComReader"), patch("autopilot.UnifiedEngineService"):
                worker = AutopilotWorker(
                    Path(tmp),
                    AppConfig(autopilot_headless=True, autopilot_time_control="3"),
                    {"id": "acc_1", "username": "RealPlayer", "dir": "browser_profiles/acc_1"},
                    lambda st: None,
                    lambda line, kind: None,
                )
                worker.reader.scroll_y_into_viewport.return_value = False
                worker.reader.is_connected.return_value = True

                # Reject invalid / NaN / negative / zero-size rects
                self.assertFalse(worker._click_dom_rect({"x": float("nan"), "y": 100}))
                self.assertFalse(worker._click_dom_rect({"x": -5, "y": 100}))
                self.assertFalse(worker._click_dom_rect({"x": 100, "y": 100, "w": 0, "h": 20}))
                worker.reader.human_cdp_click.assert_not_called()

                # Small button clamps jitter_px to >= 1 and <= 4
                worker.reader.human_cdp_click.return_value = True
                self.assertTrue(worker._click_dom_rect({"x": 100, "y": 200, "w": 10, "h": 10}))
                _, kwargs = worker.reader.human_cdp_click.call_args
                self.assertEqual(kwargs.get("jitter_px"), 2)

                # When human_cdp_click fails, JS fallback clicks elementFromPoint
                worker.reader.human_cdp_click.return_value = False
                worker.reader.evaluate_js.return_value = True
                self.assertTrue(worker._click_dom_rect({"x": 120, "y": 240, "w": 80, "h": 32}))
                worker.reader.evaluate_js.assert_called_once()

    def test_frozen_cdp_exits_after_max_failures_and_frees_slot(self):
        import tempfile
        import autopilot as ap_mod
        from autopilot import AutopilotWorker
        from config import AppConfig

        with tempfile.TemporaryDirectory() as tmp:
            logs: list[str] = []
            with patch("autopilot.ChessComReader") as MockReader, \
                 patch("autopilot.UnifiedEngineService"), \
                 patch("autopilot._find_cdp_port_owning_dir", return_value=None), \
                 patch("autopilot.close_cdp_browser") as mock_close_cdp:
                reader_inst = MockReader.return_value
                reader_inst.is_connected.return_value = False
                calls = {"n": 0}

                def _eval_freeze(_expr):
                    calls["n"] += 1
                    if calls["n"] == 1:
                        return {"username": "PureCheck702", "inGame": False, "gameOver": {"visible": False}}
                    return None

                reader_inst.evaluate_js.side_effect = _eval_freeze

                worker = AutopilotWorker(
                    Path(tmp),
                    AppConfig(autopilot_headless=True, autopilot_time_control="3"),
                    {"id": "acc_20", "username": "PureCheck702", "dir": "browser_profiles/acc_20"},
                    lambda st: None,
                    lambda line, kind: logs.append(line),
                    cdp_port=9232,
                )
                worker.MAX_CDP_RECOVERY_FAILURES = 2
                worker.MAX_DOM_UNAVAILABLE_SEC = 999.0
                worker._wait = lambda _sec: False
                worker._ensure_cdp_or_relaunch = lambda _url: False

                with patch.object(ap_mod, "fetch_chesscom_category_rating", return_value=1796):
                    worker._run_loop()

                self.assertEqual(worker.state.phase, "error")
                self.assertIn("slot libéré", worker.state.status)
                mock_close_cdp.assert_called_once_with("http://127.0.0.1:9232", timeout=2.0)

    def test_all_advance_call_sites_exit_on_rotated(self) -> None:
        src_lines = (Path(__file__).resolve().parent / "autopilot.py").read_text(encoding="utf-8").splitlines()
        call_lines = [
            i for i, ln in enumerate(src_lines)
            if "._advance_after_goal_or_stage_end(" in ln and not ln.strip().startswith("def ")
        ]
        self.assertGreaterEqual(len(call_lines), 8)
        for idx in call_lines:
            if "allow_max_games_stop=False" in src_lines[idx]:
                continue
            next_ln = src_lines[idx + 1] if (idx + 1) < len(src_lines) else ""
            combined = src_lines[idx] + " " + next_ln
            self.assertIn(
                '"rotated"',
                combined,
                f"Call site at line {idx + 1} must exit on 'rotated': {combined}",
            )

    def test_http_421_or_empty_lobby_exits_and_frees_slot(self) -> None:
        import tempfile
        import autopilot as ap_mod
        from autopilot import AutopilotWorker
        from config import AppConfig

        with tempfile.TemporaryDirectory() as tmp:
            logs: list[str] = []
            with patch("autopilot.ChessComReader") as MockReader, \
                 patch("autopilot.UnifiedEngineService"), \
                 patch("autopilot._find_cdp_port_owning_dir", return_value=None), \
                 patch("autopilot.close_cdp_browser") as mock_close_cdp:
                reader_inst = MockReader.return_value
                reader_inst.is_connected.return_value = True
                calls = {"n": 0}

                def _eval_421(_expr, **_kwargs):
                    calls["n"] += 1
                    if calls["n"] == 1:
                        return {"username": "SwiftPawn2178", "inGame": False, "gameOver": {"visible": False}}
                    return {
                        "url": "https://www.chess.com/play/online",
                        "hasHttpError": True,
                        "inGame": False,
                        "gameOver": {"visible": False},
                    }

                reader_inst.evaluate_js.side_effect = _eval_421

                worker = AutopilotWorker(
                    Path(tmp),
                    AppConfig(autopilot_headless=True, autopilot_time_control="3"),
                    {"id": "acc_243", "username": "SwiftPawn2178", "dir": "browser_profiles/acc_243"},
                    lambda st: None,
                    lambda line, kind: logs.append(line),
                    cdp_port=9234,
                )
                worker._wait = lambda _sec: False
                worker._ensure_cdp_or_relaunch = lambda _url: True
                worker._check_chesscom_account_closed = lambda *_a, **_kw: False

                with patch.object(ap_mod, "fetch_chesscom_category_rating", return_value=2053), \
                     patch.object(ap_mod, "fetch_chesscom_account_badge", return_value={"banned": False, "game_counts": {"blitz": 10}, "ratings": {"blitz": 2053}}):
                    worker._run_loop()

                self.assertEqual(worker.state.phase, "error")
                self.assertIn("slot libéré", worker.state.status)
                mock_close_cdp.assert_called_once_with("http://127.0.0.1:9234", timeout=2.0)


class CalibrationBandModeTests(unittest.TestCase):
    def test_calibration_band_mode_plays_6_games_steers_band_and_never_sells(self):
        with TemporaryDirectory() as tmp:
            with patch("autopilot.ChessComReader"), patch("autopilot.UnifiedEngineService"):
                cfg = AppConfig(
                    autopilot_time_control="3",
                    autopilot_target_elo=1500,
                    autopilot_max_games=6,
                    autopilot_target_winrate=50,
                    autopilot_sell_on_opening_loss=True,
                    autopilot_calibrate_bullet_rapid=True,
                    autopilot_auto_publish_on_goal=False,
                )
                worker = AutopilotWorker(
                    Path(tmp),
                    cfg,
                    {"id": "acc_296", "username": "CoolSquare9583"},
                    lambda _st: None,
                    lambda _line, _kind: None,
                    calibration_band_mode=True,
                    band_min=1400,
                    band_max=1600,
                )
                worker._verify_profile_ratings_before_done = lambda: {"blitz": worker.state.current_rating}

                # Opening loss must never trigger immediate $1.28 sell in band calibration
                worker._initial_category_games = 0
                worker._primary_target_elo = 2000
                worker.state.games_played = 1
                worker.state.losses = 1
                self.assertFalse(worker._maybe_cap_target_on_opening_loss(1380))
                self.assertFalse(worker._opening_loss_immediate_sell)

                # Dynamic steering around 1400-1600 (Skill Level 0/2 floors, never scales up with opponent)
                worker.state.current_rating = 1841
                high_plan = worker._get_winrate_plan(opponent_rating=1840)
                self.assertEqual(high_plan["target_winrate"], 5)
                self.assertEqual(high_plan["winrate_baseline_elo"], 800)

                worker.state.current_rating = 1540
                mid_high_plan = worker._get_winrate_plan(opponent_rating=1550)
                self.assertEqual(mid_high_plan["target_winrate"], 15)
                self.assertEqual(mid_high_plan["winrate_baseline_elo"], 920)

                worker.state.current_rating = 1430
                low_plan = worker._get_winrate_plan(opponent_rating=1450)
                self.assertEqual(low_plan["target_winrate"], 100)
                self.assertEqual(low_plan["winrate_baseline_elo"], 1700)

                worker.state.current_rating = 1500
                worker.state.wins = 2
                worker.state.losses = 1
                bal_down = worker._get_winrate_plan(opponent_rating=1500)
                self.assertEqual(bal_down["target_winrate"], 25)
                self.assertEqual(bal_down["winrate_baseline_elo"], 920)

                worker.state.wins = 1
                worker.state.losses = 2
                bal_up = worker._get_winrate_plan(opponent_rating=1500)
                self.assertEqual(bal_up["target_winrate"], 80)
                self.assertEqual(bal_up["winrate_baseline_elo"], 1620)

                worker.state.wins = 2
                worker.state.losses = 2
                bal_even = worker._get_winrate_plan(opponent_rating=1500)
                self.assertEqual(bal_even["target_winrate"], 50)
                self.assertEqual(bal_even["winrate_baseline_elo"], 1100)

                # Never stops early at >=1500 before 6/6 games
                worker._primary_target_elo = 1500
                worker.state.games_played = 3
                worker.state.current_rating = 1545
                self.assertEqual(worker._advance_after_goal_or_stage_end(1545), "continue")
                self.assertEqual(worker._calibration_stage, "")

                # Finishes cleanly at 6/6 games with calibration_band_mode=True
                worker.state.games_played = 6
                worker.state.current_rating = 1512
                self.assertEqual(worker._advance_after_goal_or_stage_end(1512), "done")
                self.assertEqual(worker.state.phase, "done")
                self.assertTrue(worker.state.calibration_band_mode)
                self.assertIn("6/6", worker.state.status)
                self.assertIn("1512", worker.state.status)

                # Downward blunder override activates only when well above band & ply >= 10
                b = chess.Board()
                for san in ("e4", "e5", "Nf3", "Nc6", "Bc4", "Bc5", "d3", "Nf6", "O-O", "d6"):
                    b.push_san(san)
                fake_res = MagicMock()
                fake_res.selected_move = "c2c3"
                fake_res.true_eval_cp = 40
                fake_res.candidates = [MagicMock(uci="c2c3", eval_cp=40), MagicMock(uci="a2a3", eval_cp=5)]
                worker.state.current_rating = 1500
                self.assertIsNone(worker._maybe_override_calibration_band_move(b, fake_res))
                worker.state.current_rating = 1829
                ov = worker._maybe_override_calibration_band_move(b, fake_res)
                self.assertIsNotNone(ov)
                self.assertNotEqual(ov, "c2c3")
                self.assertIn(chess.Move.from_uci(ov), b.legal_moves)
                # Opening stays normal before ply 10
                b_open = chess.Board()
                self.assertIsNone(worker._maybe_override_calibration_band_move(b_open, fake_res))


if __name__ == "__main__":
    unittest.main()
