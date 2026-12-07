"""Renting a defense for a matchup, not rostering one for the season.

Asked twice in a month, and the app could answer neither:

    "right now it shows the 49ers as a better pick but i am thinking bengals"
    "my kicker is on their bye week so I need to pick up a kicker out of
     these two, which one"

Both are one-week decisions, decided almost entirely by the opponent. The wire
ranked the candidates on rest-of-season value -- which averages over every
opponent they will ever face, and so throws away the single fact the question
turned on. So the user had to ask a human.

The matchup was never missing from the data. ESPN's weekly projection already
accounts for the opponent; we were using it at 30% weight against a season
average at 70%, for a position nobody holds for the season. Leaning on ESPN's
number rather than building a matchup model on top also avoids double-counting
ESPN's own adjustment, which is how these systems end up chasing soft draws.
"""

from __future__ import annotations

from app.engine.league_shape import LeagueShape
from app.engine.waivers import (
    SEASON_WEEK_BLEND,
    STREAMING_BLEND,
    best_streamer,
    blend_weights,
    recommend_waivers,
)
from app.engine.weekly import WeeklyPlayer


def _p(pid, name, position, season, week_points, *, bye=None, real=True):
    return WeeklyPlayer(
        espn_player_id=pid, name=name, position=position, pro_team="KC",
        season_points=season, week_points=week_points, bye_week=bye, week=1,
        availability="FREEAGENT", week_projection_is_real=real,
    )


def _shape():
    return LeagueShape.from_slots(
        team_count=10, roster_slots={"WR": 2, "DST": 1, "K": 1}, bench_slots=3,
    )


def _roster():
    return [
        _p(1, "My WR1", "WR", 210, 15.0),
        _p(2, "My WR2", "WR", 190, 13.0),
        _p(3, "My DST", "DST", 95, 5.0),
        _p(4, "My K", "K", 120, 8.0),
    ]


class TestTheBlendFollowsThePosition:
    def test_a_defense_is_valued_on_the_week(self):
        dst = _p(10, "Any DST", "DST", 100, 9.0)
        assert blend_weights(dst) == STREAMING_BLEND

    def test_a_receiver_is_valued_on_the_season(self):
        wr = _p(11, "Any WR", "WR", 180, 14.0)
        assert blend_weights(wr) == SEASON_WEEK_BLEND

    def test_without_a_real_week_number_there_is_nothing_to_lean_on(self):
        """The "weekly" figure is then the season average wearing a hat."""
        dst = _p(12, "Unpublished DST", "DST", 100, 7.1, real=False)
        assert blend_weights(dst) == SEASON_WEEK_BLEND


class TestTheMatchupDecidesAStreamer:
    def test_the_better_matchup_outranks_the_better_season(self):
        # Exactly the shape of the 49ers/Bengals question: one candidate is the
        # better defense in general, the other has the far better draw on Sunday.
        season_pick = _p(20, "Better All Year", "DST", 105, 5.5)
        matchup_pick = _p(21, "Better This Week", "DST", 98, 11.0)

        targets = recommend_waivers(
            roster=_roster(), free_agents=[season_pick, matchup_pick],
            shape=_shape(), week=1, faab_budget=100, roster_is_full=True,
        )
        assert targets, "both improve the lineup; neither should be dropped"
        assert targets[0].player.name == "Better This Week"

    def test_a_receiver_is_not_flipped_by_one_good_week(self):
        """The same numbers at wide receiver must still rank on the season.

        This is the guard on the change: a hot week is not a reason to drop a
        better receiver, and the Titans-defense-off-one-good-week mistake is
        exactly what over-weighting a single week looks like.
        """
        season_pick = _p(30, "Better All Year", "WR", 205, 8.0)
        matchup_pick = _p(31, "Better This Week", "WR", 160, 22.0)

        targets = recommend_waivers(
            roster=_roster(), free_agents=[season_pick, matchup_pick],
            shape=_shape(), week=1, faab_budget=100, roster_is_full=True,
        )
        assert targets[0].player.name == "Better All Year"


class TestTheFallbackStreamer:
    def test_this_week_decides_who_you_could_grab_today(self):
        wire = [
            _p(40, "Good Season", "DST", 110, 4.0),
            _p(41, "Good Matchup", "DST", 90, 12.0),
        ]
        pick = best_streamer(wire, "DST", exclude=0)
        assert pick is not None and pick.name == "Good Matchup"

    def test_a_future_bye_is_judged_on_the_season_instead(self):
        """We hold no projection for week 7, and this Sunday's draw is not it.

        Using the current week's matchup as a stand-in for a different week is
        worse than the season rate, not better -- it is confidently about the
        wrong game.
        """
        wire = [
            _p(50, "Good Season", "DST", 110, 4.0),
            _p(51, "Good Matchup", "DST", 90, 12.0),
        ]
        pick = best_streamer(wire, "DST", exclude=0, unavailable_week=7)
        assert pick is not None and pick.name == "Good Season"
