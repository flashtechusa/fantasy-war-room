#!/usr/bin/env python
"""What does ESPN actually give us about the NFL schedule and matchups?

    python scripts/probe_schedule.py

Read-only. It asks ESPN three questions and prints the SHAPE of the answers --
field names and one example row each, never a whole payload:

  1. Pro team schedules: who plays whom in each week, and at what time. This is
     what lineup locks need. A player is locked when HIS game kicks off, not
     when Sunday starts, so without kickoff times the app cannot tell you what
     is about to lock or stop proposing moves ESPN will refuse.

  2. Positional ratings: the opponent rank the ESPN app shows beside every
     player -- the "(7th)" in "@CLE (7th)". If that is served here, the app can
     show it too instead of you switching to ESPN to see it.

  3. Whether the per-week stat splits we ALREADY download name the opponent.
     If they do, (1) costs no extra request at all.

Nothing is written. Cookies are read from the stored configuration, used only
to authenticate, and never printed -- the output is safe to paste into a chat.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "backend"))

from app.config import get_settings            # noqa: E402
from app.espn.http import FANTASY_READ_HOST, EspnHttpClient  # noqa: E402
from app.services.runtime_config import effective_settings   # noqa: E402


def _settings():
    """Stored settings, including any saved through the app's own UI."""
    settings = get_settings()
    try:
        from app.db import session_scope

        with session_scope() as session:
            return effective_settings(session, settings)
    except Exception:      # noqa: BLE001 - fall back to file/env configuration
        return settings


def _shape(value, depth: int = 0, limit: int = 3):
    """Describe a payload without dumping it."""
    pad = "  " * depth
    if isinstance(value, dict):
        keys = list(value.keys())
        print(f"{pad}dict with {len(keys)} keys: {keys[:12]}")
        if depth < 2:
            for key in keys[:limit]:
                print(f"{pad}  .{key}:")
                _shape(value[key], depth + 2, limit)
    elif isinstance(value, list):
        print(f"{pad}list of {len(value)}")
        if value and depth < 2:
            _shape(value[0], depth + 1, limit)
    else:
        text = str(value)
        print(f"{pad}{type(value).__name__} = {text[:80]}")


def main() -> int:
    settings = _settings()
    season = int(getattr(settings, "season", 0) or 2025)
    league_id = getattr(settings, "espn_league_id", None)
    client = EspnHttpClient(swid=settings.espn_swid, espn_s2=settings.espn_s2)

    print(f"season={season} league={league_id} "
          f"cookies={'yes' if client.has_credentials else 'no'}\n")

    # 1. Pro team schedules -- the one that matters most.
    print("=" * 70)
    print("1. PRO TEAM SCHEDULES  (kickoff times -> lineup locks)")
    print("=" * 70)
    url = f"{FANTASY_READ_HOST}/apis/v3/games/ffl/seasons/{season}"
    for view in ("proTeamSchedules_wl", "proTeamSchedules"):
        try:
            response = client.get(url, params={"view": view}, views=[view])
            payload = response.payload
            settings_blob = (payload or {}).get("settings") or {}
            teams = settings_blob.get("proTeams") or payload.get("proTeams") or []
            print(f"\nview={view}: HTTP {response.status_code}, "
                  f"proTeams={len(teams)}")
            if teams:
                team = teams[0]
                print(f"  team keys: {list(team.keys())[:14]}")
                games = team.get("proGamesByScoringPeriod") or {}
                print(f"  proGamesByScoringPeriod: {len(games)} weeks")
                if games:
                    week = sorted(games, key=lambda w: int(w))[0]
                    game = (games[week] or [{}])[0]
                    print(f"  one game (week {week}):")
                    print("    " + json.dumps(game, indent=2)[:900].replace("\n", "\n    "))
                break
        except Exception as exc:      # noqa: BLE001 - this is a probe
            print(f"\nview={view}: FAILED -- {type(exc).__name__}: {exc}")

    # 2. Positional ratings -- ESPN's own opponent rank.
    print("\n" + "=" * 70)
    print("2. POSITIONAL RATINGS  (the '(7th)' beside each opponent)")
    print("=" * 70)
    if not league_id:
        print("No league id configured; skipped.")
    else:
        for view in ("mPositionalRatings", "kona_game_state"):
            try:
                response = client.league_view(int(league_id), season, views=view)
                payload = response.payload or {}
                found = {k: v for k, v in payload.items() if "osition" in k or "ating" in k}
                print(f"\nview={view}: HTTP {response.status_code}, "
                      f"top-level keys={list(payload.keys())[:12]}")
                if found:
                    _shape(found, depth=1)
            except Exception as exc:      # noqa: BLE001
                print(f"\nview={view}: FAILED -- {type(exc).__name__}: {exc}")

    # 3. Do the weekly splits we already fetch name the opponent?
    print("\n" + "=" * 70)
    print("3. WEEKLY STAT SPLITS  (do they already name the opponent?)")
    print("=" * 70)
    if not league_id:
        print("No league id configured; skipped.")
    else:
        try:
            response = client.league_view(
                int(league_id), season, views="kona_player_info",
                player_filter={"players": {"limit": 3, "sortPercOwned":
                                           {"sortAsc": False, "sortPriority": 1}}},
            )
            players = (response.payload or {}).get("players") or []
            print(f"HTTP {response.status_code}, players={len(players)}")
            for wrapper in players[:1]:
                player = wrapper.get("player") or {}
                print(f"  player keys: {list(player.keys())[:16]}")
                for stat in (player.get("stats") or [])[:4]:
                    keys = [k for k in stat if k != "stats" and k != "appliedStats"]
                    print(f"  stat entry keys: {keys}")
        except Exception as exc:      # noqa: BLE001
            print(f"FAILED -- {type(exc).__name__}: {exc}")

    print("\nDone. No data was written and no cookie was printed.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
