"""ESPN locks a player when HIS game kicks off, not when Sunday starts.

Until the NFL schedule was imported the app had no clock at all. It found out a
move was impossible by having ESPN refuse it -- and because ESPN validates a
lineup change as one transaction, one locked player lost the whole batch. That
is the difference between fixing a scratched starter at 12:30 and finding out
on Monday that nothing moved.

ESPN serves the whole season in one request, including its own
`validForLocking` flag, so none of this is inferred from a wall clock.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

from app.engine.league_shape import LeagueShape
from app.engine.weekly import WeeklyPlayer
from app.models import ProTeamGame
from app.services import automode

KICKOFF = datetime(2025, 12, 7, 18, 0, tzinfo=timezone.utc)   # noon Central


def _game(session, *, season, week, team_id, abbrev, opponent="CLE",
          kickoff=KICKOFF, locking=True, tbd=False):
    row = ProTeamGame(
        season=season, week=week, pro_team_id=team_id, pro_team=abbrev,
        opponent_pro_team_id=99, opponent=opponent, at_home=False,
        kickoff_at=kickoff, valid_for_locking=locking, start_time_tbd=tbd,
    )
    session.add(row)
    return row


def _player(pid, name, team, position="WR", points=10.0):
    return WeeklyPlayer(
        espn_player_id=pid, name=name, position=position, pro_team=team,
        week_points=points, season_points=points * 14, week=13,
    ).as_roster_player(use_week=True)


class _League:
    season = 2025


class TestWhoIsLocked:
    def test_a_game_already_started_locks_its_players(self, drafted_league):
        from app.db import session_scope

        with session_scope() as s:
            _game(s, season=2025, week=13, team_id=4, abbrev="CIN")
            s.flush()
            roster = [_player(1, "Higgins", "CIN")]
            locked = automode.locked_player_ids(
                s, _League(), 13, roster, now=KICKOFF + timedelta(minutes=30)
            )
        assert locked == {1}

    def test_a_game_still_to_come_locks_nobody(self, drafted_league):
        from app.db import session_scope

        with session_scope() as s:
            _game(s, season=2025, week=13, team_id=4, abbrev="CIN")
            s.flush()
            roster = [_player(1, "Higgins", "CIN")]
            locked = automode.locked_player_ids(
                s, _League(), 13, roster, now=KICKOFF - timedelta(hours=2)
            )
        assert locked == set()

    def test_the_late_slate_stays_movable_while_the_early_one_plays(self, drafted_league):
        """The whole reason the old Sunday blackout was wrong."""
        from app.db import session_scope

        with session_scope() as s:
            _game(s, season=2025, week=13, team_id=4, abbrev="CIN")
            _game(s, season=2025, week=13, team_id=9, abbrev="SEA",
                  kickoff=KICKOFF + timedelta(hours=3))
            s.flush()
            roster = [_player(1, "Early Guy", "CIN"), _player(2, "Late Guy", "SEA")]
            locked = automode.locked_player_ids(
                s, _League(), 13, roster, now=KICKOFF + timedelta(minutes=45)
            )
        assert locked == {1}

    def test_espns_own_flag_decides_whether_a_game_locks(self, drafted_league):
        from app.db import session_scope

        with session_scope() as s:
            _game(s, season=2025, week=13, team_id=4, abbrev="CIN", locking=False)
            s.flush()
            locked = automode.locked_player_ids(
                s, _League(), 13, [_player(1, "Higgins", "CIN")],
                now=KICKOFF + timedelta(hours=1),
            )
        assert locked == set()

    def test_a_kickoff_time_espn_has_not_set_locks_nobody(self, drafted_league):
        from app.db import session_scope

        with session_scope() as s:
            _game(s, season=2025, week=13, team_id=4, abbrev="CIN", tbd=True)
            s.flush()
            locked = automode.locked_player_ids(
                s, _League(), 13, [_player(1, "Higgins", "CIN")],
                now=KICKOFF + timedelta(hours=1),
            )
        assert locked == set()

    def test_no_schedule_means_nobody_is_locked(self, drafted_league):
        """A missing row is ignorance, not evidence.

        Wrong in this direction only leaves a lineup unimproved. Wrong the other
        way gets the batch refused and can empty a starting slot.
        """
        from app.db import session_scope

        with session_scope() as s:
            locked = automode.locked_player_ids(
                s, _League(), 13, [_player(1, "Higgins", "CIN")],
                now=KICKOFF + timedelta(hours=1),
            )
        assert locked == set()


class TestLockedPlayersAreNotMoved:
    @staticmethod
    def _shape():
        return LeagueShape.from_slots(
            10, {"WR": 2, "RB": 2, "FLEX": 1}, bench_slots=4
        )

    def test_the_chain_is_computed_from_the_men_who_can_still_move(self):
        """Higgins is scratched. The flex player's game has already started.

        Without locks the optimiser proposes flex-up-and-bench-in, ESPN refuses
        the batch whole, and nothing moves. Pinning the locked man instead gets
        the best lineup available from whoever can still be moved.
        """
        roster = [
            _player(1, "WR1", "CIN", points=18.0),
            _player(2, "Higgins", "CIN", points=0.0),
            _player(3, "RB1", "SEA", "RB", 16.0),
            _player(4, "RB2", "SEA", "RB", 12.0),
            _player(5, "Flex WR", "CIN", points=9.0),      # locked
            _player(6, "Bench WR", "SEA", points=8.0),
        ]
        current = {1: "WR", 2: "WR", 3: "RB", 4: "RB", 5: "FLEX", 6: "BE"}
        plan = automode.ir_plan_for(roster, current, type("L", (), {
            "ir_slots": 0, "bench_slots": 4, "roster_slots": {"WR": 2, "RB": 2},
        })())

        moves, _ = automode.lineup_and_ir_moves(
            roster, self._shape(), current, plan, locked={5}
        )
        by_id = {m.espn_player_id: (m.from_slot, m.to_slot) for m in moves}
        assert 5 not in by_id, "his game has started; he cannot be moved"
        assert by_id[2] == ("WR", "BE"), "the scratched man still comes out"
        assert by_id[6] == ("BE", "WR"), "and the bench fills the slot directly"
