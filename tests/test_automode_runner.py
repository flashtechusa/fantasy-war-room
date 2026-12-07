"""The autonomous Auto Mode cycle -- the scheduler that runs a team on its own.

Properties that keep an unattended run safe:
- Off by default: the cycle writes nothing unless the install switch, the
  per-account grant, and the user's own opt-in all line up.
- It performs the same lineup write the Auto tab does -- and nothing more:
  waivers are held (AUTO_WAIVER_EXECUTE is False) and trades are never fired.
- Every action is logged, credential-free, and one user's failure never aborts
  the cycle for the others.
- The on-demand triggers (user "Run now", owner "run install cycle") are gated
  the same way and just call the cycle.
"""

from __future__ import annotations

import app.espn.lineup_write as lineup_write
from app.services import automode_runner


def _tester_id(client) -> int:
    users = client.get("/api/admin/users").json()["users"]
    return next(u["id"] for u in users if u["username"] == "tester")


def _enable_everything(client):
    """Install switch on, capability granted, user opted in with the lineup tier."""
    assert client.post("/api/admin/auto-mode", json={"enabled": True}).status_code == 200
    uid = _tester_id(client)
    assert client.patch(f"/api/admin/users/{uid}", json={"can_auto_mode": True}).status_code == 200
    r = client.post("/api/season/automode/settings",
                    json={"auto_mode": True, "auto_lineup": True})
    assert r.status_code == 200 and r.json()["auto_mode"] is True


def _set_espn_cookies(swid="{TEST-SWID}", s2="test-s2"):
    from app.db import session_scope
    from app.services import runtime_config

    with session_scope() as s:
        runtime_config.write_overrides(s, {"espn_swid": swid, "espn_s2": s2})


def _patch_cycle(monkeypatch, *, ok=True, status_code=200):
    """No-op the live refresh and week lookup; capture the lineup write."""
    captured = {}

    def fake_set(**kwargs):
        captured.update(kwargs)
        return lineup_write.LineupResult(
            ok=ok, status_code=status_code, url="u",
            moves=kwargs.get("moves", []), response="{}",
        )

    monkeypatch.setattr(lineup_write, "set_lineup", fake_set)
    monkeypatch.setattr(automode_runner, "refresh_rosters", lambda *a, **k: True)
    # The cycle re-imports the player pool before deciding anything (injury tags
    # go stale and do not say so). Nothing in a test may reach ESPN, so this is
    # the local stand-in; the tests that care about freshness patch it again.
    monkeypatch.setattr(automode_runner, "refresh_player_pool", lambda *a, **k: True)
    monkeypatch.setattr(automode_runner, "_week", lambda *a, **k: 1)
    return captured


# --- staging flags ----------------------------------------------------------


def test_only_lineup_executes_in_the_cycle():
    assert automode_runner.AUTO_LINEUP_EXECUTE is True
    assert automode_runner.AUTO_WAIVER_EXECUTE is False


# --- the cycle service ------------------------------------------------------


def test_cycle_is_a_noop_when_the_install_switch_is_off(drafted_league, monkeypatch):
    _enable_everything(drafted_league)
    # Turn the install switch back off; nothing should run.
    assert drafted_league.post("/api/admin/auto-mode", json={"enabled": False}).status_code == 200
    captured = _patch_cycle(monkeypatch)

    from app.db import session_scope

    with session_scope() as s:
        result = automode_runner.run_cycle(s)
    assert result["install_enabled"] is False
    assert not captured  # never wrote to ESPN


def test_cycle_sets_the_lineup_for_an_enabled_user(drafted_league, monkeypatch):
    _enable_everything(drafted_league)
    _set_espn_cookies()
    captured = _patch_cycle(monkeypatch)

    from app.db import session_scope

    with session_scope() as s:
        result = automode_runner.run_cycle(s)
    assert result["install_enabled"] is True
    ran = result["ran"]
    assert any(r["user"] == "tester" for r in ran)
    tiers = [a["tier"] for r in ran for a in r["actions"]]
    assert "lineup" in tiers
    # The fixture benches everyone, so a real lineup write was attempted.
    assert captured and captured.get("team_id")


def test_cycle_holds_waivers(drafted_league, monkeypatch):
    _enable_everything(drafted_league)
    _set_espn_cookies()
    _patch_cycle(monkeypatch)
    # Opt the waivers tier in too.
    assert drafted_league.post("/api/season/automode/settings",
                               json={"auto_waivers": True}).status_code == 200

    from app.db import session_scope

    with session_scope() as s:
        result = automode_runner.run_cycle(s)
    actions = [a for r in result["ran"] if r["user"] == "tester" for a in r["actions"]]
    waiver = next((a for a in actions if a["tier"] == "waivers"), None)
    assert waiver is not None and waiver["status"] == "held"


def test_cycle_skips_a_user_with_no_cookies(drafted_league, monkeypatch):
    _enable_everything(drafted_league)  # capability + opt-in, but no cookies set
    captured = _patch_cycle(monkeypatch)

    from app.db import session_scope

    with session_scope() as s:
        result = automode_runner.run_cycle(s)
    actions = [a for r in result["ran"] if r["user"] == "tester" for a in r["actions"]]
    assert actions and actions[0]["status"] == "skipped"
    assert not captured  # nothing sent


# --- on-demand triggers -----------------------------------------------------


def test_run_now_is_forbidden_without_capability(drafted_league):
    assert drafted_league.post("/api/season/automode/run").status_code == 403


def test_run_now_reports_when_not_opted_in(drafted_league, monkeypatch):
    # Capability granted + install on, but the user has not opted in.
    assert drafted_league.post("/api/admin/auto-mode", json={"enabled": True}).status_code == 200
    uid = _tester_id(drafted_league)
    drafted_league.patch(f"/api/admin/users/{uid}", json={"can_auto_mode": True})
    _patch_cycle(monkeypatch)

    resp = drafted_league.post("/api/season/automode/run")
    assert resp.status_code == 200
    body = resp.json()
    assert body["ran"] is False and "opt-in" in body["reason"].lower()


def test_run_now_runs_my_cycle(drafted_league, monkeypatch):
    _enable_everything(drafted_league)
    _set_espn_cookies()
    captured = _patch_cycle(monkeypatch)

    resp = drafted_league.post("/api/season/automode/run")
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["ran"] is True
    assert any(a["tier"] == "lineup" for a in body["actions"])
    assert captured  # the lineup write was attempted


def test_admin_run_is_owner_only(drafted_league):
    from app.db import session_scope
    from app.models import User

    with session_scope() as s:
        s.query(User).filter(User.username == "tester").first().role = "client"
    assert drafted_league.post("/api/admin/auto-mode/run").status_code == 403


# --- the scheduler entry point ----------------------------------------------


def test_cli_prints_a_per_user_summary(monkeypatch, capsys):
    import contextlib

    import app.automode_cycle as cli

    monkeypatch.setattr(cli, "init_db", lambda: None)

    @contextlib.contextmanager
    def fake_scope():
        yield object()

    monkeypatch.setattr(cli, "session_scope", fake_scope)
    monkeypatch.setattr(cli, "run_cycle", lambda session, only_user_id=None: {
        "install_enabled": True,
        "ran": [{"user": "tester", "actions": [{"tier": "lineup", "status": "applied"}]}],
    })
    code = cli.main([])
    out = capsys.readouterr().out
    assert code == 0 and "tester" in out and "lineup=applied" in out


def test_cli_says_nothing_to_do_when_switch_off(monkeypatch, capsys):
    import contextlib

    import app.automode_cycle as cli

    monkeypatch.setattr(cli, "init_db", lambda: None)

    @contextlib.contextmanager
    def fake_scope():
        yield object()

    monkeypatch.setattr(cli, "session_scope", fake_scope)
    monkeypatch.setattr(cli, "run_cycle",
                        lambda session, only_user_id=None: {"install_enabled": False, "ran": []})
    assert cli.main([]) == 0
    assert "nothing to do" in capsys.readouterr().out.lower()


# --- freshness: the data a lineup is decided from ---------------------------


class TestTheCycleWillNotDecideFromStaleData:
    """Reported from real use: an Out player kept being put back in the lineup.

    The user benched Kenneth Walker III on ESPN the night he was ruled out. The
    next cycle started him again, and the next, and the next. The cycle refreshed
    ROSTERS before writing -- slots, not injury tags -- and then optimised against
    a player pool that could be days old, which still had him fit and ranked him
    over the healthy back the user had promoted.

    Two rules come out of it:
    - the pool is refreshed before a lineup is decided, not just the slots it is
      diffed against;
    - if that refresh fails and the pool is genuinely old, nothing is written.
      A lineup set from stale data is not a harmless no-op -- it actively undoes
      whatever the user has fixed on ESPN since.
    """

    @staticmethod
    def _age_the_pool(seconds: float) -> None:
        from datetime import timedelta, timezone

        from app.db import session_scope
        from app.models import Player, utcnow

        when = utcnow().astimezone(timezone.utc) - timedelta(seconds=seconds)
        with session_scope() as s:
            for player in s.query(Player).all():
                player.updated_at = when

    def test_the_pool_is_refreshed_before_the_lineup_is_decided(
        self, drafted_league, monkeypatch
    ):
        _enable_everything(drafted_league)
        _set_espn_cookies()
        _patch_cycle(monkeypatch)
        calls: list = []
        monkeypatch.setattr(
            automode_runner, "refresh_player_pool",
            lambda *a, **k: calls.append(k.get("week")) or True,
        )
        from app.services.importer import POOL_STALE_AFTER

        self._age_the_pool(POOL_STALE_AFTER + 60)

        from app.db import session_scope

        with session_scope() as s:
            automode_runner.run_cycle(s)
        assert calls, "the cycle must re-import the pool, not just the rosters"

    def test_nothing_is_written_when_the_pool_cannot_be_freshened(
        self, drafted_league, monkeypatch
    ):
        _enable_everything(drafted_league)
        _set_espn_cookies()
        captured = _patch_cycle(monkeypatch)
        # ESPN unreachable: the refresh fails and the pool stays old.
        monkeypatch.setattr(automode_runner, "refresh_player_pool", lambda *a, **k: False)
        self._age_the_pool(60 * 60 * 24 * 3)

        from app.db import session_scope

        with session_scope() as s:
            result = automode_runner.run_cycle(s)

        assert not captured, "a lineup must not be written from a three-day-old pool"
        actions = [a for r in result["ran"] if r["user"] == "tester" for a in r["actions"]]
        lineup = next(a for a in actions if a["tier"] == "lineup")
        assert lineup["status"] == "skipped"

        # And it is said out loud -- silence here reads as "your lineup is set".
        from app.models import AutoModeRun

        with session_scope() as s:
            rows = s.query(AutoModeRun).filter(AutoModeRun.tier == "lineup").all()
            assert any(r.status == "needs_attention" for r in rows)
            assert any("could not be refreshed" in (r.summary or "") for r in rows)

    def test_a_fresh_pool_with_no_week_projections_still_runs(
        self, drafted_league, monkeypatch
    ):
        """Missing week numbers are not a reason to stand down for three days.

        ESPN is not always quick to publish a new week's projections. Those
        degrade to labelled season averages; an old injury tag just lies. So age
        is the bar, and a freshly imported pool runs even with no week splits.
        """
        _enable_everything(drafted_league)
        _set_espn_cookies()
        captured = _patch_cycle(monkeypatch)
        monkeypatch.setattr(automode_runner, "refresh_player_pool", lambda *a, **k: False)
        monkeypatch.setattr(automode_runner, "pool_is_current", lambda *a, **k: False)
        self._age_the_pool(5)  # imported moments ago

        from app.db import session_scope

        with session_scope() as s:
            automode_runner.run_cycle(s)
        assert captured, "a fresh pool must still set the lineup"


# --- Sunday: locked players, and the rest of the lineup ---------------------


class TestOneLockedPlayerDoesNotCostTheLineup:
    """The cycle now runs on Sunday afternoons, which it never used to.

    It was blacked out from 11:00, so the most valuable run of the week -- the
    one after the inactive reports, about ninety minutes before kickoff -- never
    happened. Tee Higgins was declared inactive and started anyway.

    Running in that window brings ESPN's per-player locks into play: a man whose
    game has kicked off cannot be moved, and ESPN takes a lineup change as one
    transaction, so a single locked player would otherwise refuse the whole
    batch and leave three movable players sitting wrong for the rest of the day.
    """

    @staticmethod
    def _moves(*ids):
        from app.espn.lineup_write import LineupMove

        return [
            LineupMove(espn_player_id=i, name=f"Player {i}", from_slot="BE", to_slot="WR")
            for i in ids
        ]

    @staticmethod
    def _cascade():
        """The real shape of fixing an inactive starter, in the diff's own order.

        Benching an inactive receiver frees his slot for the flex player, whose
        slot is then filled from the bench. The optimiser emits the fills first.
        """
        from app.espn.lineup_write import LineupMove

        return [
            LineupMove(espn_player_id=5, name="Flex WR", from_slot="FLEX", to_slot="WR"),
            LineupMove(espn_player_id=6, name="Bench RB", from_slot="BE", to_slot="FLEX"),
            LineupMove(espn_player_id=2, name="Higgins", from_slot="WR", to_slot="BE"),
        ]

    #: Starting slots and how many of each -- two receiver slots, one flex.
    CAPACITY = {"WR": 2, "RB": 2, "FLEX": 1}

    @classmethod
    def _slot_aware_sender(cls, locked: set[int], occupied: dict):
        """ESPN, near enough.

        A batch is refused if it would overfill a starting slot, or if it
        touches a player whose game has kicked off. The bench is unlimited.
        """
        from app.espn.lineup_write import LineupResult

        state = dict(occupied)

        def refuse(batch):
            return LineupResult(ok=False, status_code=400, url="u",
                                moves=list(batch), response="{}")

        def send(batch):
            if any(m.espn_player_id in locked for m in batch):
                return refuse(batch)
            trial = dict(state)
            for move in batch:
                trial[move.espn_player_id] = move.to_slot
            for slot, capacity in cls.CAPACITY.items():
                if sum(1 for s in trial.values() if s == slot) > capacity:
                    return refuse(batch)
            state.clear()
            state.update(trial)
            return LineupResult(ok=True, status_code=200, url="u",
                                moves=list(batch), response="{}")

        return send, state

    @staticmethod
    def _sender(locked: set[int]):
        """ESPN: refuses any batch containing a locked player, as it really does."""
        from app.espn.lineup_write import LineupResult

        sent: list[list] = []

        def send(batch):
            sent.append(list(batch))
            ok = not any(m.espn_player_id in locked for m in batch)
            return LineupResult(
                ok=ok, status_code=200 if ok else 400, url="u",
                moves=list(batch), response="{}",
            )

        return send, sent

    def test_the_movable_players_still_move(self):
        send, sent = self._sender(locked={2})
        moves = self._moves(1, 2, 3)
        result, applied, refused = automode_runner._send_lineup(send, moves)

        assert [m.espn_player_id for m in applied] == [1, 3]
        assert [m.espn_player_id for m in refused] == [2]
        assert result.ok is True
        # The batch first, then one at a time -- not one-at-a-time by default.
        assert len(sent[0]) == 3 and all(len(b) == 1 for b in sent[1:])

    def test_a_clean_batch_is_sent_once(self):
        send, sent = self._sender(locked=set())
        result, applied, refused = automode_runner._send_lineup(send, self._moves(1, 2, 3))
        assert result.ok and len(applied) == 3 and refused == []
        assert len(sent) == 1, "no retry when ESPN took the batch"

    def test_everything_locked_is_reported_not_claimed(self):
        send, _ = self._sender(locked={1, 2})
        result, applied, refused = automode_runner._send_lineup(send, self._moves(1, 2))
        assert applied == [] and len(refused) == 2
        assert result.ok is False

    def test_a_single_refused_move_is_not_retried(self):
        send, sent = self._sender(locked={1})
        result, applied, refused = automode_runner._send_lineup(send, self._moves(1))
        assert result.ok is False and applied == []
        assert [m.espn_player_id for m in refused] == [1]
        assert len(sent) == 1


class TestFixingAnInactiveStarterIsAChainNotASwap:
    """Asked directly: it should not warn me, it should move somebody in.

    "Potentially move a flex player to the slot where Tee Higgins was and then
    move another player into the flex spot."

    That is what the optimiser already computes -- it rebuilds the whole lineup
    rather than patching one slot, so the chain falls out of the diff. What did
    not work was sending that chain one move at a time, which is what the
    locked-player fallback does. The diff emits the fills before the vacate, so
    every fill was refused for a slot that was still occupied and only the
    vacate landed: an empty receiver slot and no replacement.
    """

    _slot_aware_sender = TestOneLockedPlayerDoesNotCostTheLineup._slot_aware_sender
    _cascade = staticmethod(TestOneLockedPlayerDoesNotCostTheLineup._cascade)

    #: Higgins projects nothing, so benching him can never cost anything.
    FREE = {2}

    def test_the_whole_chain_lands_one_move_at_a_time(self):
        # Player 9 is locked and in the batch, so ESPN refuses it whole and the
        # fallback has to carry the chain by itself.
        occupied = {1: "WR", 2: "WR", 5: "FLEX", 6: "BE"}
        send, state = self._slot_aware_sender(locked=set(), occupied=occupied)
        moves = self._cascade()

        # Force the fallback: refuse the batch once, then behave normally.
        calls = {"n": 0}

        def flaky(batch):
            calls["n"] += 1
            if calls["n"] == 1:
                from app.espn.lineup_write import LineupResult

                return LineupResult(ok=False, status_code=400, url="u",
                                    moves=list(batch), response="{}")
            return send(batch)

        result, applied, refused = automode_runner._send_lineup(
            flaky, moves, safe_to_bench=self.FREE
        )
        assert refused == [], "every move in the chain is possible in the right order"
        assert len(applied) == 3 and result.ok
        assert state[2] == "BE" and state[5] == "WR" and state[6] == "FLEX"

    def test_a_starter_with_points_is_not_benched_on_his_own(self):
        """The guard: a partial apply must not be able to cost points.

        If the man replacing him is locked, benching a player who was going to
        score leaves a hole. Leave it for the next cycle instead.
        """
        from app.espn.lineup_write import LineupMove, LineupResult

        moves = [
            LineupMove(espn_player_id=5, name="Locked WR", from_slot="BE", to_slot="WR"),
            LineupMove(espn_player_id=1, name="Good WR", from_slot="WR", to_slot="BE"),
        ]
        sent = []

        def send(batch):
            sent.append(list(batch))
            ok = len(sent) > 1 and all(m.espn_player_id != 5 for m in batch)
            return LineupResult(ok=ok, status_code=200 if ok else 400, url="u",
                                moves=list(batch), response="{}")

        _, applied, refused = automode_runner._send_lineup(
            send, moves, safe_to_bench=set()
        )
        assert applied == [], "nothing may move if the replacement cannot"
        assert len(refused) == 2
        assert all(m.espn_player_id != 1 for b in sent[1:] for m in b), \
            "the scoring starter must never be benched alone"
