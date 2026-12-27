"""Reproduce the observed reader, reconnect, lobby and missing-archive failures offline."""
import json
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import chess

from autopilot import AutopilotWorker, _GameWatchdog, _LobbyRetry
from board_reader import BoardSnapshot, ChessComReader
from config import AppConfig
from game_tracker import GameTracker


def snapshot(sans, url="https://www.chess.com/game/live/123", with_sans=True):
    board = chess.Board()
    for san in sans:
        board.push_san(san)
    return BoardSnapshot(
        board.board_fen(), board.turn, False, len(sans), (0, 0, 800, 800),
        san_moves=list(sans) if with_sans else [],
        my_username="Player", opp_username="Rival", game_url=url,
        my_rating=1200, opp_rating=1200, my_clock_sec=160,
    )


class PositionRecoveryTests(unittest.TestCase):
    def test_exact_positions_of_both_incidents_reject_only_stale_ep(self):
        games = [
            ["Nf3", "c5", "e4", "Nc6"],
            ["e4", "e5", "Nf3", "d5", "exd5", "e4", "Qe2", "Nf6", "d3", "Qxd5"],
        ]
        for sans in games:
            with self.subTest(sans=sans):
                position = snapshot(sans, with_sans=False).to_board(ep_square="e3")
                self.assertTrue(position.is_valid())
                self.assertIsNone(position.ep_square)

    def test_legal_en_passant_is_preserved(self):
        position = snapshot(["e4", "a6", "e5", "d5"], with_sans=False).to_board(ep_square="d6")
        self.assertTrue(position.has_legal_en_passant())
        self.assertIn(chess.Move.from_uci("e5d6"), position.legal_moves)

    def test_two_missing_half_moves_can_be_reconstructed_including_captures(self):
        reader = ChessComReader()
        url = "https://www.chess.com/game/live/123"
        reader._reconstruct_position([], chess.STARTING_BOARD_FEN, url)
        first = snapshot(["e4", "d5"])
        restored = reader._reconstruct_position(["e4"], first.fen_placement, url)
        self.assertEqual(restored[1], ["e4", "d5"])
        second = snapshot(["e4", "d5", "exd5", "Qxd5"])
        restored = reader._reconstruct_position(["e4"], second.fen_placement, url)
        self.assertEqual(restored[1], ["e4", "d5", "exd5", "Qxd5"])
        self.assertTrue(restored[0].is_valid())
        self.assertEqual(restored[2], "reconstructed")

    def test_a_new_game_cannot_reuse_previous_game_moves(self):
        reader = ChessComReader()
        reader._reconstruct_position(["e4"], snapshot(["e4"]).fen_placement,
                                     "https://www.chess.com/game/live/123")
        restored = reader._reconstruct_position([], snapshot(["e4", "e5"]).fen_placement,
                                               "https://www.chess.com/game/live/456")
        self.assertIsNone(restored)

    def test_read_snapshot_reconstructs_turn_even_when_dom_clock_is_stale(self):
        def raw(sans, stale_sans):
            board = snapshot(sans).to_board()
            return {
                "found": True, "gameUrl": "https://www.chess.com/game/live/123",
                "pieces": [{"p": ("w" if piece.color else "b") + piece.symbol().lower(),
                            "s": f"{chess.square_file(square)+1}{chess.square_rank(square)+1}"}
                           for square, piece in board.piece_map().items()],
                "sanList": stale_sans, "plyCount": len(stale_sans),
                "blackClockTurn": True, "bottomUsername": "Player",
                "rect": {"left": 0, "top": 0, "width": 800, "height": 800},
            }
        reader = ChessComReader()
        reader._connected = True
        with patch.object(reader, "_evaluate_js", side_effect=[
                raw([], []), raw(["Nf3", "c5"], ["Nf3"]),
                raw(["Nf3", "c5", "e4", "Nc6"], ["Nf3"])]):
            reader.read_snapshot()
            reader.read_snapshot()
            observed = reader.read_snapshot()
        self.assertEqual(observed.san_moves, ["Nf3", "c5", "e4", "Nc6"])
        self.assertEqual(observed.ply_count, 4)
        self.assertEqual(observed.turn, chess.WHITE)
        self.assertEqual(observed.position_source, "reconstructed")
        self.assertTrue(observed.to_board(ep_square="e3").is_valid())

    def test_tracker_replay_clears_previous_ep(self):
        tracker = GameTracker()
        tracker.ep_square = "e3"
        tracker.update_from_snapshot(snapshot(["Nf3", "c5", "e4", "Nc6"]), None, chess.WHITE)
        self.assertIsNone(tracker.ep_square)


class RecoveryAndLobbyTests(unittest.TestCase):
    def make_worker(self, root):
        return AutopilotWorker(root, AppConfig(autopilot_headless=False, autopilot_time_control="3"),
                               {"id": "test", "username": "Player"},
                               lambda state: None, lambda line, kind: None)

    def test_reconnect_keeps_game_open_and_records_position_before_reset(self):
        with (
            TemporaryDirectory() as folder,
            patch("autopilot.ChessComReader") as reader,
            patch("autopilot.UnifiedEngineService"),
            patch("autopilot.logging"),
        ):
            root = Path(folder)
            worker = self.make_worker(root)
            worker._last_snapshot = snapshot(["Nf3", "c5", "e4", "Nc6"], with_sans=False)
            worker.tracker.ep_square = "e3"
            watch = _GameWatchdog(missing_since=0)
            self.assertTrue(worker._recover_game("invalid position", watch))
            self.assertIsNone(worker.tracker.ep_square)
            self.assertTrue(worker._recover_game("invalid position", watch))
            self.assertTrue(worker._recover_game("invalid position", watch))
            self.assertFalse(worker._recover_game("invalid position", watch))
            self.assertEqual(worker.state.phase, "error")
            self.assertEqual(reader.return_value.navigate.call_count, 2)
            self.assertEqual(reader.return_value.attach_cdp.call_count, 3)
            incidents = [json.loads(path.read_text(encoding="utf-8"))
                         for path in (root / "history" / "incidents").glob("*.json")]
            self.assertEqual(sum(row["action"] == "reconnect" for row in incidents), 3)
            self.assertEqual(sum(row["action"] == "stop" for row in incidents), 1)
            first = next(row for row in incidents if row["recovery_attempt"] == 1)
            self.assertTrue(first["position"]["status"] & chess.STATUS_INVALID_EP_SQUARE)
            self.assertIn("e3", first["position"]["fen"])

    def test_repeated_lobby_clicks_are_paced_and_eventually_back_off(self):
        retry = _LobbyRetry()
        clicks = []
        actions = []
        for tick in range(4200):
            action = retry.next_action(tick / 2)
            if action == "click":
                clicks.append(tick / 2)
            actions.append(action)
        self.assertIn("backoff", actions)
        self.assertLess(len(clicks), 180)
        self.assertTrue(all(b - a >= 5 for a, b in zip(clicks, clicks[1:])))

    def test_normal_worker_entry_does_not_repeat_clicks_indefinitely(self):
        with (
            TemporaryDirectory() as folder,
            patch("autopilot.ChessComReader") as reader,
            patch("autopilot.UnifiedEngineService"),
            patch("autopilot._find_cdp_port_owning_dir", return_value=None),
            patch("autopilot.logging"),
        ):
            worker = self.make_worker(Path(folder))
            reader.return_value.evaluate_js.return_value = {
                "username": "Player", "url": "https://www.chess.com/play/online",
                "selectedTimeText": "3 min", "playBtnRect": {"x": 100, "y": 100},
            }
            clock = [0.0]
            def wait(seconds):
                clock[0] += seconds
                return clock[0] >= 140
            worker._wait = wait
            worker._refresh_official_rating = MagicMock(return_value=None)
            with patch("autopilot.time.monotonic", side_effect=lambda: clock[0]):
                worker._run_loop()
            self.assertLessEqual(reader.return_value.human_cdp_click.call_count, 15)
            self.assertGreater(reader.return_value.navigate.call_count, 0)
            self.assertEqual(worker.state.phase, "idle")

    def test_normal_worker_entry_registers_game_before_first_local_evaluation(self):
        with (
            TemporaryDirectory() as folder,
            patch("autopilot.ChessComReader") as reader,
            patch("autopilot.UnifiedEngineService"),
            patch("autopilot._find_cdp_port_owning_dir", return_value=None),
            patch("autopilot.logging"),
        ):
            root = Path(folder)
            worker = self.make_worker(root)
            reader.return_value.evaluate_js.return_value = {
                "username": "Player", "url": "https://www.chess.com/game/live/123",
                "inGame": True,
            }
            reader.return_value.read_snapshot.return_value = snapshot(["e4"])
            worker._wait = lambda seconds: seconds in (0.22, 0.45, 0.65)
            worker._refresh_official_rating = MagicMock(return_value=None)
            worker._run_loop()
            pending = worker.tracker.pending_games()
            self.assertEqual(len(pending), 1)
            self.assertEqual(pending[0][1]["game_url"], "https://www.chess.com/game/live/123")
            self.assertEqual(pending[0][1]["my_username"], "Player")


class PendingArchiveTests(unittest.TestCase):
    def test_a_game_with_no_tracked_move_is_recovered_after_restart_once(self):
        with TemporaryDirectory() as folder:
            root = Path(folder)
            tracker = GameTracker(root, play_mode="autopilot", profile_id="test", username="Player")
            tracker._cfg_context.update(target_winrate=70, time_control="3", winrate_control_version=2)
            tracker.register_game_start(snapshot([]), chess.WHITE)
            self.assertEqual(len(tracker.pending_games()), 1)
            self.assertFalse(tracker.archive_current_game())
            restarted = GameTracker(root)
            official = {
                "url": "https://www.chess.com/game/live/123",
                "white": {"username": "Player", "result": "win", "rating": 1230},
                "black": {"username": "Rival", "result": "resigned", "rating": 1190},
                "pgn": '[White "Player"]\n[Black "Rival"]\n[Result "1-0"]\n\n1. e4 e5 2. Nf3 1-0',
            }
            def get(url, **kwargs):
                data = {"archives": ["https://offline/archive"]} if url.endswith("/archives") else {"games": [official]}
                return SimpleNamespace(ok=True, json=lambda: data)
            with patch("game_tracker.requests.get", side_effect=get):
                self.assertEqual(restarted.reconcile_with_chesscom("Player"), 1)
                self.assertEqual(restarted.reconcile_with_chesscom("Player"), 0)
            self.assertEqual(restarted.pending_games(), [])
            saved = GameTracker(root).session_games
            self.assertEqual(len(saved), 1)
            self.assertEqual(saved[0]["wdl"], "V")
            self.assertEqual(saved[0]["my_username"], "Player")
            self.assertEqual(saved[0]["play_mode"], "autopilot")
            self.assertEqual(saved[0]["target_winrate"], 70)
            self.assertEqual(saved[0]["ply_count"], 3)
            record = json.loads((root / saved[0]["game_file"]).read_text(encoding="utf-8"))
            self.assertEqual(len(record["moves"]), 3)
            self.assertTrue(record["recovered_from_start_record"])

    def test_account_with_same_game_id_cannot_consume_another_accounts_pending_record(self):
        with TemporaryDirectory() as folder:
            tracker = GameTracker(Path(folder), play_mode="autopilot", profile_id="test", username="Player")
            tracker.register_game_start(snapshot([]), chess.WHITE)
            unrelated = {
                "url": "https://www.chess.com/game/live/123",
                "white": {"username": "another", "result": "win"},
                "black": {"username": "Player", "result": "resigned"},
                "pgn": '[White "another"]\n[Black "Player"]\n[Result "1-0"]\n\n1. e4 1-0',
            }
            with tracker._history_lock:
                self.assertEqual(tracker._recover_registered_games({"123": unrelated}, "another"), 0)
            self.assertEqual(len(tracker.pending_games()), 1)


if __name__ == "__main__":
    unittest.main()
