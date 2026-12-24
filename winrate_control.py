"""Feedback for a target win rate, using completed games from one account."""
from __future__ import annotations

import math


def plan_game_strength(history: list[dict], *, username: str, profile_id: str,
                       time_control: str, target: int, opponent_elo: int,
                       ceiling: int) -> dict:
    if not isinstance(target, int) or target < 70 or target > 100:
        raise ValueError("Unsupported target win rate")
    games = {}
    for row in history:
        if (str(row.get("my_username") or "").casefold() != username.casefold()
                or row.get("profile_id") != profile_id
                or row.get("play_mode") != "autopilot"
                or row.get("time_control") != time_control
                or row.get("target_winrate") != target
                or row.get("winrate_control_version") not in (1, 2)
                or row.get("wdl") not in {"V", "N", "D"}
                or not row.get("game_url")):
            continue
        # A game can have both /game/id and /game/live/id URLs.
        game_id = row["game_url"].split("?")[0].rstrip("/").rsplit("/", 1)[-1]
        games[game_id] = row
    recent = list(games.values())[-30:]
    wins = sum(row["wdl"] == "V" for row in recent)
    count = len(recent)
    probability = min(0.99, target / 100)
    # Stockfish UCI_Elo outperforms nominal human Elo at the same rating, so use a realistic 240-scale prior.
    prior_offset = 240 * math.log10(probability / (1 - probability))
    # Apply one symmetric update per completed game. Its expected change is
    # 80 * (target probability - observed win probability), so it has no
    # built-in bias toward more wins. Re-reading unchanged history is idempotent.
    calibrated = [row for row in recent if row.get("winrate_control_version") == 2]
    calibrated = [row for row in calibrated
                  if isinstance(row.get("winrate_offset"), (int, float))
                  and isinstance(row.get("winrate_baseline_elo"), (int, float))]
    bootstrap_elo = max(1320, opponent_elo + prior_offset)
    if calibrated:
        latest = calibrated[-1]
        correction = 80 * (probability - int(latest["wdl"] == "V"))
        requested = round(opponent_elo + latest["winrate_offset"] + correction)
        # A lower-rated next opponent must not undo the upward correction after
        # losses. Retain the last applied absolute strength as the starting point.
        if latest["wdl"] != "V":
            requested = max(requested, round(latest["winrate_baseline_elo"] + correction))
    else:
        observed = (wins + 4 * probability) / (count + 4)
        observed_offset = 240 * math.log10(observed / (1 - observed))
        correction = max(-240, min(180, prior_offset - observed_offset))
        requested = round(bootstrap_elo + correction)
    strength = max(850, min(ceiling, requested))
    if target == 100:
        strength = ceiling
    return {
        "target_winrate": target,
        "time_control": time_control,
        "winrate_control_version": 2,
        "winrate_offset": strength - opponent_elo,
        "winrate_baseline_elo": strength,
        "winrate_observed_pct": round(100 * wins / count, 1) if count else None,
        "winrate_sample_size": count,
        "winrate_limited": strength != requested if target != 100 else True,
    }
