"""The autonomous Auto Mode cycle -- runs a team on a schedule, no browser open.

This is what finally makes Auto Mode *auto*. A scheduled process (the Windows
task `scripts/windows/auto-mode.ps1`, or the owner's "Run now" button) calls
`run_cycle`, which for every fully-enabled user sets their optimal lineup on
ESPN. It is the exact write the Auto tab performs by hand, minus the tap: the
standing consent is the owner's per-account grant plus the user's own opt-in,
both off by default, plus the install-wide switch.

Staging, same discipline as every other write here:

    LINEUP  -- executes. It only touches your own team and is fully reversible,
               and its ESPN write is verified, so the cycle performs it.
    IR      -- executes, as a *second* transaction: parking an Out player in an IR
               slot is reversible and frees a roster spot, but leagues differ on
               what tag ESPN accepts there, so a refusal must not take the week's
               lineup down with it. A healed player who cannot come off IR is
               reported, never dropped -- a drop is irreversible.
    WAIVERS -- planned and logged only (AUTO_WAIVER_EXECUTE is False). A drop is
               not reversible and a FAAB bid is real money, so the cycle does not
               fire claims until that write is confirmed against a live response
               and autonomous spending is explicitly turned on.
    TRADES  -- never auto-fired; surfaced for one-tap approval elsewhere.

Every action -- performed, held, or skipped -- is written to the Auto Mode
activity log with no credentials, so a scheduled run is as auditable as a manual
one. One user's failure never aborts the cycle for the others.
"""

from __future__ import annotations

import logging

from ..config import get_settings
from ..models import AutoModeRun, User
from . import automode, season as season_service
from .board import build_engine
from .importer import (
    get_active_league,
    pool_is_current,
    pool_is_stale,
    refresh_player_pool,
    refresh_rosters,
)
from .runtime_config import effective_settings, settings_for_user, user_config

log = logging.getLogger(__name__)

#: Lineup writing is verified and reversible, so the cycle performs it. Waivers
#: stay planned-only until their write is confirmed live and autonomous FAAB
#: spending is explicitly enabled.
AUTO_LINEUP_EXECUTE = True
AUTO_WAIVER_EXECUTE = False

#: Said when the player pool could not be brought up to date. Deliberately
#: explicit that nothing was written: silence here used to mean "your lineup was
#: just set from whatever we last knew", which is how an Out player gets started.
STALE_POOL_MESSAGE = (
    "Your lineup was left alone this cycle. ESPN's player data could not be "
    "refreshed, so the injury tags and week-{week} projections here may be out "
    "of date -- and a lineup set from stale data would undo anything you have "
    "fixed on ESPN since. Set it from the Week tab, or wait for the next cycle."
)


def _log(session, user, tier: str, statusname: str, summary: str) -> None:
    from ..espn.redaction import redact

    session.add(AutoModeRun(
        user_id=getattr(user, "id", None),
        username=getattr(user, "username", "") or "",
        tier=tier, status=statusname, summary=redact(summary)[:600],
    ))
    session.commit()


def eligible_users(session, *, install_on: bool) -> list[User]:
    """Users the cycle should act for: install on, granted, enabled, opted in."""
    if not install_on:
        return []
    granted = session.query(User).filter(
        User.can_auto_mode.is_(True), User.enabled.is_(True)
    ).all()
    out: list[User] = []
    for user in granted:
        config = user_config(session, user)
        if config is not None and getattr(config, "auto_mode", False):
            out.append(user)
    return out


def _week(settings) -> int:
    from .provider import build_provider

    try:
        return max(int(build_provider(settings).current_week), 1)
    except Exception:      # noqa: BLE001 - a bad week is not worth aborting a cycle
        return 1


#: Slots a move can send somebody to that take them OUT of the lineup.
BENCHING_SLOTS = {"BE", "IR"}


def _send_lineup(send, moves, safe_to_bench: set[int] | None = None):
    """Write the lineup, and do not let one impossible move cost the others.

    ESPN takes a lineup change as a single transaction: if any item is refused
    the whole batch is, and nothing moves. That matters now the cycle runs on
    Sunday afternoons, because ESPN locks each player when HIS game kicks off --
    so a batch holding one early-game player and three late ones would be
    refused in full, every cycle, for the rest of the day.

    The fallback is to send the moves one at a time. Two things make that safe,
    and both were learned the hard way:

    ORDER. Fixing a lineup is usually a chain, not a swap. Benching an inactive
    receiver frees his slot for the flex player, whose slot is then filled from
    the bench. The diff emits those fills BEFORE the vacate, which is fine for
    one atomic batch and useless one at a time -- each fill is refused because
    the slot it wants is still occupied, and only the vacate lands. That leaves
    an empty starting slot and no replacement, which is worse than not trying.
    So the fallback empties slots first and fills them after.

    WHAT MAY BE VACATED. A partial apply must not be able to cost points. A
    player projected at zero -- out, inactive, on bye -- is free to bench: if
    his replacement then turns out to be locked, an empty slot scores exactly
    what he would have. Anyone with real points to lose is left alone here; the
    next cycle can try the whole batch again, by which time the lock that
    refused it may be the only thing that has changed.
    """
    result = send(moves)
    if result.ok:
        return result, list(moves), []
    if len(moves) < 2:
        return result, [], list(moves)

    safe_to_bench = safe_to_bench if safe_to_bench is not None else set()
    vacates, fills, held = [], [], []
    for move in moves:
        if move.to_slot in BENCHING_SLOTS:
            if move.espn_player_id in safe_to_bench:
                vacates.append(move)
            else:
                # Benching him alone could leave a hole we cannot fill.
                held.append(move)
        else:
            fills.append(move)

    applied, refused, last_ok = [], list(held), None
    for move in vacates + fills:
        single = send([move])
        if single.ok:
            applied.append(move)
            last_ok = single
        else:
            refused.append(move)
    # Report success if anything at all got through: the lineup did change, and
    # the refusals are called out separately by name.
    return (last_ok or result), applied, refused


def _apply_lineup(session, league, settings, user, mine) -> dict:
    """Set this user's optimal lineup on ESPN. The same write the Auto tab makes."""
    from ..espn import lineup_write

    week = _week(settings)

    # Reported from real use: the user benched Kenneth Walker III on ESPN the
    # night he was ruled out, and the next cycle started him again. The cycle
    # refreshed ROSTERS before writing -- which carry slots, not injury tags --
    # and then optimised against a player pool that could be days old. It had
    # him fit, ranked him over the healthy back the user had promoted, and put
    # him back in. Every hour, undoing a correction the user had got right.
    #
    # So the data a lineup is decided from is refreshed here, not just the slots
    # it is diffed against.
    if not pool_is_current(session, league, week):
        refresh_player_pool(session, settings, week=week)

    # And if that did not work, we do not guess. A lineup written from a stale
    # pool is not a neutral no-op: it actively reverts whatever the user fixed
    # on ESPN in the meantime, because our stale copy still disagrees with them.
    # Leaving the lineup alone and saying so is the honest failure.
    #
    # Age is the bar, not this week's projections: ESPN is not always quick to
    # publish them, and standing down for three days would be its own outage.
    # Missing week numbers degrade to season averages and are labelled; an old
    # injury tag just quietly lies.
    if pool_is_stale(session, league):
        _log(session, user, "lineup", "needs_attention", STALE_POOL_MESSAGE.format(week=week))
        return {"tier": "lineup", "status": "skipped", "detail": "stale player data"}

    engine = build_engine(
        session, league, active_source=settings.projection_mode or "espn",
        allow_fantasypros=bool(settings.fantasypros_api_key),
    )
    my_ids = season_service.my_roster_ids(session, league)
    if not my_ids:
        _log(session, user, "lineup", "skipped", "No roster found for your team.")
        return {"tier": "lineup", "status": "skipped", "detail": "no roster"}

    # Scored for THIS week, so an OUT or bye player is actually benched.
    roster = automode.weekly_roster(session, league, engine, week, my_ids)
    current = automode.current_slots_by_id(mine)
    # Stash the hurt, leave IR alone, and never move someone we cannot move.
    ir = automode.ir_plan_for(
        roster, current, league,
        ir_return=automode.resolve_ir_return(user_config(session, user)),
    )
    # Whose game has already started. At two o'clock on a Sunday this is the
    # difference between a lineup ESPN will accept and a batch it refuses whole.
    locked = automode.locked_player_ids(session, league, week, roster)
    moves, stash = automode.lineup_and_ir_moves(
        roster, engine.shape, current, ir, locked=locked
    )
    if ir.blocked:
        # ESPN blocks every other roster move until a healed player leaves IR, so
        # this is worth saying out loud rather than leaving the user to wonder why
        # their waivers stopped working.
        _log(session, user, "lineup", "needs_attention", automode.ir_blocked_message(ir))
    if ir.from_ir:
        # Said, not done: see lineup_and_ir_moves. Nothing comes off IR on its own.
        _log(session, user, "lineup", "needs_attention", automode.ir_return_message(ir))

    def send(batch):
        return lineup_write.set_lineup(
            season=league.season,
            league_id=league.espn_league_id,
            team_id=mine.espn_team_id,
            swid=settings.espn_swid,
            espn_s2=settings.espn_s2,
            scoring_period_id=week,
            moves=batch,
        )

    # Anyone projected at nothing this week is free to bench even if the move
    # that replaces him fails -- an empty slot scores what he would have.
    free_to_bench = {
        p.espn_player_id for p in roster if (p.projected_points or 0.0) <= 0.05
    }
    result, moves, refused = _send_lineup(send, moves, safe_to_bench=free_to_bench)
    # A separate transaction: leagues differ on what tag ESPN will accept in an IR
    # slot, and a refused stash must not take the week's lineup down with it.
    stash_result = send(stash) if (result.ok and stash) else None
    if stash_result is not None and stash_result.ok:
        moves = moves + stash
    summary = (
        "Lineup already optimal -- no change." if not moves
        else "; ".join(f"{m.name} {m.from_slot}->{m.to_slot}" for m in moves)
    )
    if refused:
        # Almost always a player whose game has already kicked off. Nothing to
        # fix and nothing we could have done differently -- but the user should
        # not have to guess why one name did not move.
        _log(session, user, "lineup", "needs_attention",
             "ESPN would not move " +
             ", ".join(m.name for m in refused) +
             ". Usually that means their game has already started, so the slot "
             "is locked for the week. The rest of the lineup was set.")
    if stash_result is not None and not stash_result.ok:
        _log(session, user, "lineup", "needs_attention",
             f"ESPN refused the IR move for "
             f"{', '.join(name for _, name in ir.to_ir)} "
             f"(HTTP {stash_result.status_code}). Your league may only allow a true "
             f"IR designation. The lineup itself was set.")
    statusname = "applied" if result.ok else "rejected"
    _log(session, user, "lineup", statusname, f"HTTP {result.status_code}: {summary}")
    log.info(
        "Auto cycle set lineup for %s (team %s): ok=%s status=%s moves=%s",
        getattr(user, "username", "?"), mine.espn_team_id, result.ok,
        result.status_code, len(moves),
    )
    return {
        "tier": "lineup", "status": statusname, "ok": result.ok,
        "status_code": result.status_code, "moves": len(moves),
    }


def _run_user(session, user, base_settings) -> dict:
    """One user's cycle: refresh, set the lineup, hold waivers. Never raises."""
    out: dict = {"user": getattr(user, "username", "?"), "actions": []}
    try:
        settings = settings_for_user(session, user, get_settings())
        if not (settings.espn_swid and settings.espn_s2):
            _log(session, user, "lineup", "skipped", "No ESPN connection for this account.")
            out["actions"].append({"tier": "lineup", "status": "skipped", "detail": "no cookies"})
            return out

        # Refresh with this user's cookies -- also re-points is_mine at their team,
        # so the cycle sets the right lineup even with several users in one league.
        refresh_rosters(session, settings)

        league = get_active_league(session, settings)
        if league is None:
            _log(session, user, "lineup", "skipped", "No league imported for this account.")
            out["actions"].append({"tier": "lineup", "status": "skipped", "detail": "no league"})
            return out
        mine = season_service.my_team(session, league)
        if mine is None:
            _log(session, user, "lineup", "skipped", "Your team is not identified yet.")
            out["actions"].append({"tier": "lineup", "status": "skipped", "detail": "no team"})
            return out

        tiers = automode.resolve_tiers(user_config(session, user))
        if tiers.lineup and AUTO_LINEUP_EXECUTE:
            out["actions"].append(_apply_lineup(session, league, settings, user, mine))
        if tiers.waivers:
            # Held: autonomous claims spend FAAB and drop players, so they wait for
            # the waiver write to be confirmed live and for AUTO_WAIVER_EXECUTE.
            _log(session, user, "waivers", "held",
                 "Autonomous waiver claims are staged off; run them from the Waivers tab.")
            out["actions"].append({"tier": "waivers", "status": "held"})
    except Exception as exc:      # noqa: BLE001 - one user must not abort the cycle
        session.rollback()
        log.exception("Auto cycle failed for %s", getattr(user, "username", "?"))
        _log(session, user, "lineup", "error", f"Cycle error: {exc}")
        out["actions"].append({"tier": "lineup", "status": "error", "detail": str(exc)})
    return out


def run_cycle(session, *, only_user_id: int | None = None) -> dict:
    """Run the autonomous cycle for every eligible user (or just one).

    Returns a per-user summary. Writes nothing when the install switch is off.
    """
    base = effective_settings(session, get_settings())
    install_on = bool(getattr(base, "auto_mode_enabled", False))
    if not install_on:
        return {"install_enabled": False, "ran": [],
                "note": "Auto Mode is switched off for this installation."}

    users = eligible_users(session, install_on=install_on)
    if only_user_id is not None:
        users = [u for u in users if u.id == only_user_id]

    ran = [_run_user(session, user, base) for user in users]
    log.info("Auto cycle complete: %s user(s) processed.", len(ran))
    return {"install_enabled": True, "ran": ran}
