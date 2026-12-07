"""Auto Mode -- staged and gated three ways.

The properties that keep autopilot safe:
- Off by default: no plan runs until the install switch, the per-account
  capability, and the user's own opt-in all line up.
- Lineup writing is live (reversible, own-team-only) and user-triggered; waivers
  and trades stay dry-run until each payload is captured.
- The lineup planner produces real start/sit moves from the optimal lineup.
- Only the owner flips the install switch or grants the capability.
"""

from __future__ import annotations

from app.services import automode


def _tester_id(client) -> int:
    users = client.get("/api/admin/users").json()["users"]
    return next(u["id"] for u in users if u["username"] == "tester")


def _grant_auto_mode(client):
    """Owner grants themselves the capability and turns the install switch on."""
    assert client.post("/api/admin/auto-mode", json={"enabled": True}).status_code == 200
    uid = _tester_id(client)
    r = client.patch(f"/api/admin/users/{uid}", json={"can_auto_mode": True})
    assert r.status_code == 200 and r.json()["user"]["can_auto_mode"] is True


# --- write flags: lineup + waivers live, trades never auto-execute ---------


def test_lineup_and_waivers_write_trades_never_auto_execute():
    # Lineup (reversible) and waiver add/drop (guarded by a preview + confirm)
    # both write. Trades are never fired autonomously -- only surfaced for the
    # user's one-tap approval.
    assert automode.LINEUP_WRITE_ENABLED is True
    assert automode.WAIVER_WRITE_ENABLED is True
    assert automode.TRADE_AUTO_EXECUTE is False


def test_is_active_needs_all_three():
    assert automode.is_active(install_on=True, capable=True, user_on=True) is True
    assert automode.is_active(install_on=False, capable=True, user_on=True) is False
    assert automode.is_active(install_on=True, capable=False, user_on=True) is False
    assert automode.is_active(install_on=True, capable=True, user_on=False) is False


# --- gating + planning through the API -------------------------------------


def test_auto_mode_is_off_by_default(drafted_league):
    body = drafted_league.get("/api/season/automode").json()
    assert body["gates"] == {"install_enabled": False, "capable": False, "user_enabled": False}
    assert body["plan"]["active"] is False
    assert body["plan"]["reason"]


def test_settings_opt_in_requires_capability(drafted_league):
    # Turning on auto_mode without the granted capability is refused.
    resp = drafted_league.post("/api/season/automode/settings", json={"auto_mode": True})
    assert resp.status_code == 403


def test_lineup_plan_is_computed_and_ready_to_apply_when_active(drafted_league):
    _grant_auto_mode(drafted_league)
    ok = drafted_league.post(
        "/api/season/automode/settings", json={"auto_mode": True, "auto_lineup": True}
    )
    assert ok.status_code == 200 and ok.json()["auto_mode"] is True

    body = drafted_league.get("/api/season/automode").json()
    assert body["plan"]["active"] is True
    # The GET plan itself writes nothing -- the write happens on the Apply action.
    assert body["plan"]["dry_run"] is True
    lineup = body["plan"]["lineup"]
    assert lineup is not None
    # Lineup writing is live: the plan is ready to apply on demand.
    assert lineup["write_enabled"] is True
    assert lineup["status"] == "ready_to_apply"
    # The fixture benches everyone, so the plan wants to start the optimal set.
    assert lineup["start"] or lineup["already_optimal"]

    # And the cycle was logged to the activity trail.
    activity = body["activity"]
    assert any(a["tier"] == "lineup" for a in activity)


def test_admin_switch_and_capability_are_owner_only(drafted_league):
    from app.db import session_scope
    from app.models import User

    # Works as owner.
    assert drafted_league.post("/api/admin/auto-mode", json={"enabled": True}).status_code == 200

    with session_scope() as s:
        s.query(User).filter(User.username == "tester").first().role = "client"

    assert drafted_league.post("/api/admin/auto-mode", json={"enabled": False}).status_code == 403
    assert drafted_league.get("/api/admin/auto-mode").status_code == 403


class TestTheLineupReadsTheWeek:
    """Reported from real use: an OUT starter (Brock Bowers) stayed in the lineup
    and Auto Mode logged "Lineup already optimal -- no change" every cycle, while
    the Week screen correctly benched him.

    Cause: Auto Mode optimised on `engine.roster_players`, which carries the
    SEASON projection. An elite player who is OUT this week still ranked first, so
    the "optimal" lineup matched ESPN and the diff was empty. The lineup must be
    scored for the week being set.
    """

    def test_an_out_star_is_benched_not_started(self):
        from app.engine.roster import build_optimal_lineup
        from app.engine.league_shape import LeagueShape
        from app.engine.weekly import WeeklyPlayer

        shape = LeagueShape(team_count=10, dedicated={"TE": 1}, bench_slots=1)

        # A stud TE who is OUT this week, and a modest healthy TE.
        stud = WeeklyPlayer(
            espn_player_id=1, name="Bowers", position="TE",
            week_points=0.0, season_points=300.0, injury_status="OUT", week=1,
        )
        backup = WeeklyPlayer(
            espn_player_id=2, name="Backup TE", position="TE",
            week_points=8.0, season_points=80.0, week=1,
        )

        # Season basis (the bug): the OUT stud wins the TE slot.
        season_lineup = build_optimal_lineup(
            [p.as_roster_player(use_week=False) for p in (stud, backup)], shape
        )
        assert season_lineup.starters[0].player.name == "Bowers"

        # Week basis (the fix): the healthy player starts instead.
        week_lineup = build_optimal_lineup(
            [p.as_roster_player(use_week=True) for p in (stud, backup)], shape
        )
        assert week_lineup.starters[0].player.name == "Backup TE"

    def test_lineup_moves_benches_the_out_player(self):
        from app.engine.league_shape import LeagueShape
        from app.engine.weekly import WeeklyPlayer
        from app.services import automode

        shape = LeagueShape(team_count=10, dedicated={"TE": 1}, bench_slots=1)
        stud = WeeklyPlayer(
            espn_player_id=1, name="Bowers", position="TE",
            week_points=0.0, season_points=300.0, injury_status="OUT", week=1,
        )
        backup = WeeklyPlayer(
            espn_player_id=2, name="Backup TE", position="TE",
            week_points=8.0, season_points=80.0, week=1,
        )
        roster = [p.as_roster_player(use_week=True) for p in (stud, backup)]

        # ESPN currently has the OUT stud starting and the healthy TE benched.
        moves = automode.lineup_moves(roster, shape, {1: "TE", 2: "BE"})
        by_id = {m.espn_player_id: m for m in moves}
        assert by_id[1].to_slot == "BE", "the OUT player must be benched"
        assert by_id[2].to_slot == "TE", "the healthy player must start"


class TestInjuredReserve:
    """Two IR spots are free bench room -- until a player heals.

    Reported from real use: a hurt starter (Brock Bowers, OUT) sat on the bench
    taking up an active roster spot the user needed to add a player. ESPN lets him
    sit in an IR slot instead, at no cost to the active limit -- but the moment his
    tag clears, ESPN blocks *every* other roster move until he is off IR.

    The rules these tests pin down:
    - NOBODY is ever moved off IR automatically -- still hurt, healed, or
      anything in between (reported from real use: a user kept putting RJ Harvey
      on IR in the ESPN app and the next Auto Mode cycle kept putting him back on
      the bench, every hour);
    - a hurt player taking an active spot is stashed;
    - a player we read as healed is reported, not moved;
    - a healed player with NO bench room is reported, not dropped (option b);
    - the stash is a second ESPN transaction, so a league that refuses it still
      gets its lineup set.
    """

    @staticmethod
    def _roster(*specs):
        """(id, name, position, week_points, injury_status) -> roster players."""
        from app.engine.weekly import WeeklyPlayer

        return [
            WeeklyPlayer(
                espn_player_id=pid, name=name, position=pos,
                week_points=pts, season_points=pts * 16, injury_status=inj, week=1,
            ).as_roster_player(use_week=True)
            for pid, name, pos, pts, inj in specs
        ]

    class _League:
        def __init__(self, ir_slots, bench_slots=2, roster_slots=None):
            self.ir_slots = ir_slots
            self.bench_slots = bench_slots
            self.roster_slots = roster_slots or {"TE": 1}

    def test_ir_eligibility_follows_the_tag(self):
        assert automode.ir_eligible("OUT") is True
        assert automode.ir_eligible("injury_reserve") is True
        assert automode.ir_eligible("QUESTIONABLE") is False
        assert automode.ir_eligible(None) is False

    def test_a_hurt_bench_player_is_stashed_and_frees_a_spot(self):
        roster = self._roster(
            (1, "Starter TE", "TE", 10.0, None),
            (2, "Hurt Guy", "TE", 0.0, "OUT"),
        )
        plan = automode.ir_plan_for(
            roster, {1: "TE", 2: "BE"}, self._League(ir_slots=2, bench_slots=1)
        )
        assert [name for _, name in plan.to_ir] == ["Hurt Guy"]
        assert plan.blocked == [] and plan.needs_attention is False

    def test_a_still_hurt_player_is_left_on_ir(self):
        roster = self._roster(
            (1, "Starter TE", "TE", 10.0, None),
            (2, "Hurt Guy", "TE", 0.0, "OUT"),
        )
        current = {1: "TE", 2: "IR"}
        plan = automode.ir_plan_for(roster, current, self._League(ir_slots=2))
        assert plan.stay_in_ir == {2}
        assert plan.from_ir == [] and plan.to_ir == []

        # And no move yanks him off IR -- the bug this pinning prevents.
        moves, stash = automode.lineup_and_ir_moves(
            roster, _shape(), current, plan
        )
        assert [m.espn_player_id for m in moves] == []
        assert stash == []

    def test_a_healed_player_is_reported_never_moved_off_ir(self):
        """The RJ Harvey bug: Auto Mode undoing a deliberate IR placement.

        He is on IR in ESPN, our injury feed no longer calls him Out, and there is
        bench room -- the exact shape that used to produce an IR -> BE write every
        single cycle. ESPN validated the placement when the user made it; a tag we
        parsed into a guess does not outrank that, and taking him off costs an
        active roster spot. So he is named, and left alone.
        """
        roster = self._roster(
            (1, "Starter TE", "TE", 10.0, None),
            (2, "Healed Guy", "TE", 6.0, None),
        )
        current = {1: "TE", 2: "IR"}
        plan = automode.ir_plan_for(
            roster, current, self._League(ir_slots=2, bench_slots=2)
        )
        assert [name for _, name in plan.from_ir] == ["Healed Guy"]
        assert plan.blocked == []

        # Nothing is written -- not to the bench, not anywhere.
        moves, stash = automode.lineup_and_ir_moves(roster, _shape(), current, plan)
        assert [(m.espn_player_id, m.to_slot) for m in moves] == []
        assert stash == []

        # It is said instead, and loudly enough to reach the Auto tab.
        assert plan.needs_attention is True
        assert "Healed Guy" in automode.ir_return_message(plan)

    def test_a_healed_player_still_holds_his_ir_slot(self):
        """He is not moving, so his slot is not free room for a stash.

        Planning a stash into a slot that is still occupied just gets the whole
        write refused by ESPN.
        """
        roster = self._roster(
            (1, "Starter TE", "TE", 10.0, None),
            (2, "Healed Guy", "TE", 6.0, None),
            (3, "Hurt Guy", "TE", 0.0, "OUT"),
        )
        current = {1: "TE", 2: "IR", 3: "BE"}
        plan = automode.ir_plan_for(
            roster, current, self._League(ir_slots=1, bench_slots=2)
        )
        assert [name for _, name in plan.from_ir] == ["Healed Guy"]
        assert plan.to_ir == [], "the only IR slot is still taken"
        assert plan.ir_free == 0

        _, stash = automode.lineup_and_ir_moves(roster, _shape(), current, plan)
        assert stash == []

    def test_an_ir_placement_survives_a_repeated_cycle(self):
        """Run the same plan twice: the second pass must be a no-op, not a flip.

        Auto Mode runs hourly. A bug that only shows up on repetition is exactly
        what the user saw, so the test repeats too.
        """
        roster = self._roster(
            (1, "Starter TE", "TE", 10.0, None),
            (2, "Healed Guy", "TE", 6.0, None),
        )
        current = {1: "TE", 2: "IR"}
        for _ in range(3):
            plan = automode.ir_plan_for(
                roster, current, self._League(ir_slots=2, bench_slots=2)
            )
            moves, stash = automode.lineup_and_ir_moves(
                roster, _shape(), current, plan
            )
            assert moves == [] and stash == []
            # Whatever we would have written, apply it and go round again.
            for move in list(moves) + list(stash):
                current[move.espn_player_id] = move.to_slot
            assert current[2] == "IR", "he must still be on IR next cycle"

    def test_a_healed_player_with_a_full_bench_is_reported_not_dropped(self):
        # bench_slots=0 and the one active slot already taken: no room for him.
        roster = self._roster(
            (1, "Starter TE", "TE", 10.0, None),
            (2, "Healed Guy", "TE", 6.0, None),
        )
        current = {1: "TE", 2: "IR"}
        plan = automode.ir_plan_for(
            roster, current, self._League(ir_slots=2, bench_slots=0)
        )
        assert [name for _, name in plan.blocked] == ["Healed Guy"]
        assert plan.needs_attention is True
        assert plan.from_ir == []

        # He stays pinned to IR: we must not compute a move ESPN will not allow.
        moves, stash = automode.lineup_and_ir_moves(roster, _shape(), current, plan)
        assert all(m.espn_player_id != 2 for m in moves)
        assert stash == []
        assert "Healed Guy" in automode.ir_blocked_message(plan)

    def test_the_drop_choice_only_names_the_player(self):
        roster = self._roster(
            (1, "Starter TE", "TE", 10.0, None),
            (2, "Healed Guy", "TE", 6.0, None),
            (3, "Scrub", "TE", 1.0, None),
            (4, "Decent", "TE", 9.0, None),
        )
        current = {1: "TE", 2: "IR", 3: "BE", 4: "BE"}
        league = self._League(ir_slots=1, bench_slots=0)

        alert = automode.ir_plan_for(roster, current, league, ir_return="alert")
        assert alert.blocked and alert.drop_candidate is None

        drop = automode.ir_plan_for(roster, current, league, ir_return="drop")
        # The cheapest bench player is named -- and that is all that happens.
        assert drop.drop_candidate == (3, "Scrub")
        _, stash = automode.lineup_and_ir_moves(roster, _shape(), current, drop)
        assert stash == [], "naming a drop must never move or drop anybody"
        assert "Scrub" in automode.ir_blocked_message(drop)

    def test_the_stash_is_a_second_transaction(self):
        # A hurt starter has to come OUT of his starting slot before he can go to
        # IR. Phase one benches him and promotes the healthy player; phase two
        # moves him to IR. Bundled together, one refused IR item would take the
        # whole lineup down with it.
        roster = self._roster(
            (1, "Hurt Stud", "TE", 0.0, "OUT"),
            (2, "Healthy TE", "TE", 8.0, None),
        )
        current = {1: "TE", 2: "BE"}
        plan = automode.ir_plan_for(
            roster, current, self._League(ir_slots=1, bench_slots=1)
        )
        moves, stash = automode.lineup_and_ir_moves(roster, _shape(), current, plan)

        by_id = {m.espn_player_id: m for m in moves}
        assert by_id[1].to_slot == "BE", "phase one parks him on the bench"
        assert by_id[2].to_slot == "TE", "and starts the healthy player"
        assert len(stash) == 1
        assert (stash[0].espn_player_id, stash[0].from_slot, stash[0].to_slot) == (1, "BE", "IR")

    def test_no_ir_slots_means_no_ir_plan(self):
        roster = self._roster((1, "Hurt Guy", "TE", 0.0, "OUT"))
        plan = automode.ir_plan_for(roster, {1: "BE"}, self._League(ir_slots=0))
        assert plan.to_ir == [] and plan.blocked == [] and plan.ir_slots == 0

    def test_the_return_preference_defaults_to_alert(self):
        class Config:
            auto_ir_return = None

        assert automode.resolve_ir_return(Config()) == "alert"
        assert automode.resolve_ir_return(None) == "alert"
        Config.auto_ir_return = "DROP"
        assert automode.resolve_ir_return(Config()) == "drop"
        Config.auto_ir_return = "nonsense"
        assert automode.resolve_ir_return(Config()) == "alert"


def test_the_status_plan_carries_the_ir_picture(drafted_league):
    # The IR panel on the Auto tab reads this, so it has to be in the payload --
    # and it is there whether or not the lineup tier is on, because a jammed IR
    # slot blocks every other move either way.
    _grant_auto_mode(drafted_league)
    assert drafted_league.post(
        "/api/season/automode/settings", json={"auto_mode": True, "auto_ir_return": "drop"}
    ).status_code == 200

    body = drafted_league.get("/api/season/automode").json()
    assert body["ir_return"] == "drop"
    assert "ir" in body["plan"]
    ir = body["plan"]["ir"]
    if ir is not None:
        assert set(ir) >= {"ir_slots", "ir_free", "to_ir", "from_ir", "blocked",
                           "drop_candidate", "needs_attention"}


def test_a_bad_ir_choice_is_refused(drafted_league):
    _grant_auto_mode(drafted_league)
    assert drafted_league.post(
        "/api/season/automode/settings", json={"auto_ir_return": "trade_him"}
    ).status_code == 422


def _shape():
    from app.engine.league_shape import LeagueShape

    return LeagueShape(team_count=10, dedicated={"TE": 1}, bench_slots=2)


class TestNoPointlessMoves:
    """Seen on screen: ESPN had Waddle at WR and Watson at FLEX; we proposed
    Watson to WR and Waddle to FLEX. Both start either way and the projected
    total is identical -- two writes that change nothing, re-sent every cycle.

    The optimiser fills slots most-restrictive-first, which is why it hands
    equivalent starters each other's slots. Settling them back onto ESPN's
    assignment is free: a swap between two starters each eligible for the other's
    slot cannot change the score.
    """

    @staticmethod
    def _shape():
        # Two dedicated WR slots plus a FLEX -- the shape that produced the
        # pointless swap on screen.
        from app.engine.league_shape import LeagueShape

        return LeagueShape.from_slots(
            team_count=10, roster_slots={"WR": 2, "FLEX": 1}, bench_slots=3,
        )

    @staticmethod
    def _players(*specs):
        from app.engine.weekly import WeeklyPlayer

        return [
            WeeklyPlayer(
                espn_player_id=pid, name=name, position=pos,
                week_points=pts, season_points=pts * 16, week=1,
            ).as_roster_player(use_week=True)
            for pid, name, pos, pts in specs
        ]

    def test_two_starters_are_not_swapped_for_nothing(self):
        shape = self._shape()
        roster = self._players(
            (1, "Waddle", "WR", 15.7),
            (2, "Watson", "WR", 16.8),
            (3, "Higgins", "WR", 16.0),
        )
        # ESPN: Waddle WR, Watson FLEX, Higgins WR -- all three already starting.
        current = {1: "WR", 2: "FLEX", 3: "WR"}
        moves = automode.lineup_moves(roster, shape, current)
        assert moves == [], (
            "everyone who should start is already starting -- swapping slots "
            f"changes nothing, got {[(m.name, m.from_slot, m.to_slot) for m in moves]}"
        )

    def test_a_real_upgrade_still_moves(self):
        shape = self._shape()
        roster = self._players(
            (1, "Waddle", "WR", 15.7),
            (2, "Watson", "WR", 16.8),
            (3, "Higgins", "WR", 16.0),
            (4, "Bench Guy", "WR", 2.0),
        )
        # ESPN benches Watson and starts the scrub: that is a real change.
        current = {1: "WR", 2: "BE", 3: "WR", 4: "FLEX"}
        moves = {m.espn_player_id: m.to_slot for m in automode.lineup_moves(roster, shape, current)}
        assert moves.get(2) in {"WR", "FLEX"}, "the better player has to get in"
        assert moves.get(4) == "BE", "and the scrub has to come out"

    def test_an_ineligible_swap_is_refused(self):
        from app.engine.league_shape import LeagueShape

        # A dedicated TE slot cannot hold a WR, so no swap is available and the
        # real move stands.
        shape = LeagueShape(team_count=10, dedicated={"WR": 1, "TE": 1}, bench_slots=2)
        roster = self._players((1, "Wideout", "WR", 12.0), (2, "Tight End", "TE", 9.0))
        moves = automode.lineup_moves(roster, shape, {1: "TE", 2: "WR"})
        by_id = {m.espn_player_id: m.to_slot for m in moves}
        assert by_id[1] == "WR" and by_id[2] == "TE"


class TestTheCycleNeverStartsARuledOutPlayer:
    """The Kenneth Walker III report, at the level the user actually saw it.

    He was tagged Out. The user benched him on ESPN the night before and
    promoted a healthy back. The next cycle moved him straight back into the
    starting slot -- so the writes themselves are what this pins, not the plan
    behind them.
    """

    @staticmethod
    def _roster(*specs):
        from app.engine.weekly import WeeklyPlayer

        return [
            WeeklyPlayer(
                espn_player_id=pid, name=name, position=pos,
                week_points=pts, season_points=season, injury_status=inj, week=1,
            ).as_roster_player(use_week=True)
            for pid, name, pos, pts, season, inj in specs
        ]

    @staticmethod
    def _two_rb_shape():
        from app.engine.league_shape import LeagueShape

        return LeagueShape(team_count=10, dedicated={"RB": 1}, bench_slots=3)

    def test_an_out_back_is_not_promoted_over_a_healthy_one(self):
        # The shape the bug needed: the hurt man outranks everyone on the season,
        # and the week numbers have both at zero -- which is what a pool that has
        # not been rescored for the week looks like.
        roster = self._roster(
            (1, "Hurt Star", "RB", 0.0, 240.0, "OUT"),
            (2, "Healthy Backup", "RB", 0.0, 90.0, None),
        )
        current = {1: "BE", 2: "RB"}      # what the user set on ESPN last night
        moves = automode.lineup_moves(roster, self._two_rb_shape(), current)
        assert moves == [], "the user's own correction must be left standing"

    def test_an_out_starter_is_benched_for_a_healthy_back(self):
        roster = self._roster(
            (1, "Hurt Star", "RB", 0.0, 240.0, "OUT"),
            (2, "Healthy Backup", "RB", 0.0, 90.0, None),
        )
        current = {1: "RB", 2: "BE"}
        moves = automode.lineup_moves(roster, self._two_rb_shape(), current)
        by_id = {m.espn_player_id: m.to_slot for m in moves}
        assert by_id == {1: "BE", 2: "RB"}

    def test_the_same_cycle_run_again_changes_nothing(self):
        """Hourly means a bug that flips a slot flips it back, forever."""
        roster = self._roster(
            (1, "Hurt Star", "RB", 0.0, 240.0, "OUT"),
            (2, "Healthy Backup", "RB", 0.0, 90.0, None),
        )
        current = {1: "RB", 2: "BE"}
        shape = self._two_rb_shape()
        for cycle in range(3):
            moves = automode.lineup_moves(roster, shape, current)
            for move in moves:
                current[move.espn_player_id] = move.to_slot
            assert current[2] == "RB", f"cycle {cycle} benched the man who can play"
            assert current[1] == "BE"


class TestAnInactiveStarterIsReplacedNotJustBenched:
    """Asked directly: it should not warn me, it should move somebody in.

    "Potentially move a flex player to the slot where Tee Higgins was and then
    move another player into the flex spot."

    That is a chain, not a swap, and it is what the optimiser produces -- it
    rebuilds the whole lineup from the roster rather than patching the one slot
    that went wrong, so the knock-on moves fall out of the diff for free.
    Pinned here because it is the behaviour the user asked for by name.
    """

    @staticmethod
    def _roster():
        from app.engine.weekly import WeeklyPlayer

        def p(pid, name, pos, week_points, season, injury=None):
            return WeeklyPlayer(
                espn_player_id=pid, name=name, position=pos, week=13,
                week_points=week_points, season_points=season,
                injury_status=injury,
            ).as_roster_player(use_week=True)

        return [
            p(1, "WR1", "WR", 18.0, 200),
            p(2, "Higgins", "WR", 0.0, 190, "OUT"),
            p(3, "RB1", "RB", 16.0, 180),
            p(4, "RB2", "RB", 12.0, 150),
            p(5, "Flex WR", "WR", 9.0, 120),
            p(6, "Bench RB", "RB", 8.0, 110),
            p(7, "Bench scrub", "WR", 2.0, 40),
        ]

    @staticmethod
    def _shape():
        from app.engine.league_shape import LeagueShape

        return LeagueShape.from_slots(
            10, {"WR": 2, "RB": 2, "FLEX": 1}, bench_slots=4
        )

    def test_the_flex_moves_up_and_the_bench_fills_the_flex(self):
        current = {1: "WR", 2: "WR", 3: "RB", 4: "RB", 5: "FLEX", 6: "BE", 7: "BE"}
        moves = automode.lineup_moves(self._roster(), self._shape(), current)
        by_id = {m.espn_player_id: (m.from_slot, m.to_slot) for m in moves}

        assert by_id[2] == ("WR", "BE"), "the inactive man comes out"
        assert by_id[5] == ("FLEX", "WR"), "the flex player moves up into his slot"
        assert by_id[6] == ("BE", "FLEX"), "and the bench fills the flex"
        assert len(moves) == 3, "no other slot should be disturbed"

    def test_no_starting_slot_is_left_empty(self):
        current = {1: "WR", 2: "WR", 3: "RB", 4: "RB", 5: "FLEX", 6: "BE", 7: "BE"}
        moves = automode.lineup_moves(self._roster(), self._shape(), current)
        after = dict(current)
        for move in moves:
            after[move.espn_player_id] = move.to_slot
        filled = [slot for slot in after.values() if slot not in {"BE", "IR"}]
        assert sorted(filled) == ["FLEX", "RB", "RB", "WR", "WR"]

    def test_the_best_bench_player_is_the_one_promoted(self):
        """Not merely *a* body -- the right one."""
        current = {1: "WR", 2: "WR", 3: "RB", 4: "RB", 5: "FLEX", 6: "BE", 7: "BE"}
        moves = automode.lineup_moves(self._roster(), self._shape(), current)
        promoted = {m.espn_player_id for m in moves if m.from_slot == "BE"}
        assert promoted == {6}, "the 8-point back, not the 2-point scrub"
