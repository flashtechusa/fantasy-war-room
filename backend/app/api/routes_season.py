"""Phase 8 -- in-season decisions: start/sit, waivers, trades."""

from __future__ import annotations

import logging
import time

from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Query, status
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.orm import Session

from ..config import Settings
from ..db import get_db
from ..engine.roster_move import active_roster_limit, analyse_roster_move
from ..engine.trades import analyse_trade
from ..engine.valuation import ValuationEngine
from ..engine import waivers as waiver_rules
from ..engine.waivers import explain_by_position, recommend_waivers
from ..engine.weekly import WeeklyPlayer, optimise_lineup
from datetime import timedelta

from ..espn import lineup_write, trade_write, waiver_write
from ..espn.client import EspnConnectionError, EspnNotConfigured
from ..espn.redaction import redact
from ..models import AutoModeRun, League, Player, TradeSendLog, WaiverClaimLog, utcnow
from ..services import importer as importer_module
from ..services import season as season_service
from ..services.board import league_shape
from ..services.importer import import_free_agents
from ..services.provider import build_provider
from .deps import engine_dep, league_dep, settings_dep
from .routes_auth import require_user

log = logging.getLogger(__name__)
router = APIRouter(prefix="/api/season", tags=["season"])

#: How deep down each position's wire to look. Per position rather than
#: overall, so a position with small point totals is never crowded out.
WIRE_DEPTH_PER_POSITION = 40


def _game_fields(game, locked: bool) -> dict:
    """Who he plays, when, and whether that has already started."""
    if game is None:
        return {"opponent": "", "at_home": None, "kickoff_at": None, "locked": False}
    return {
        "opponent": game.opponent or "",
        "at_home": bool(game.at_home),
        "kickoff_at": game.kickoff_at,
        "locked": locked,
    }


def _serialize_player(player: WeeklyPlayer, games=None, locked_ids=None) -> dict:
    game = None
    if games:
        game = games.get((player.pro_team or "").upper())
    out = _game_fields(game, player.espn_player_id in (locked_ids or set()))
    return {
        **out,
        "espn_player_id": player.espn_player_id,
        "name": player.name,
        "position": player.position,
        "pro_team": player.pro_team,
        "week_points": player.week_points,
        "season_points": player.season_points,
        "vor": round(player.vor, 1),
        "bye_week": player.bye_week,
        "injury_status": player.injury_status,
        "percent_owned": player.percent_owned,
        "on_bye": player.on_bye,
        "week_projection_is_real": player.week_projection_is_real,
        "week_projection_missing": player.week_projection_missing,
    }


def _schedule_context(session, league, week: int, roster):
    """({team abbrev: game}, {locked player ids}) for this week.

    Never raises. A missing schedule means the screen shows no opponents and
    nobody is treated as locked, which is how the app behaved before it had one
    -- degraded, not broken.
    """
    try:
        from ..services import automode
        from ..services.importer import games_for_week

        games = games_for_week(session, league.season, week)
        by_abbrev = {g.pro_team.upper(): g for g in games.values() if g.pro_team}
        locked = automode.locked_player_ids(session, league, week, roster)
        return by_abbrev, locked
    except Exception:      # noqa: BLE001 - freshness must never break the screen
        log.warning("Could not read the schedule for week %s (non-fatal).", week)
        return {}, set()


def _serialize_ir(plan) -> dict:
    """The IR picture: who to stash, who must come off, who is stuck there."""
    from ..services.automode import serialize_ir

    return serialize_ir(plan)


def _resolve_week(week: int | None, settings: Settings) -> int:
    if week and week > 0:
        return week
    try:
        return build_provider(settings).current_week
    except Exception:      # noqa: BLE001 - a bad week is not worth a 500
        return 1


# ---------------------------------------------------------------------------
# Self-freshening: keep injuries, byes and rosters current without a manual
# "Refresh players". The weekly screens read the stored pool, which used to go
# stale until someone pressed the button -- so a doubtful player showed no tag
# and a bye wasn't reflected. When the pool is old, refresh it in the background
# after answering, so the *next* load is current; the response stays fast.
# ---------------------------------------------------------------------------

#: Don't attempt a background refresh more than this often, per league.
_POOL_REFRESH_MIN_INTERVAL = 30 * 60
#: Consider the pool stale (worth refreshing) once it is older than this. One
#: definition, shared with the autonomous cycle -- which refuses to set a lineup
#: from a pool this screen would already be refreshing behind your back.
_POOL_STALE_AFTER = importer_module.POOL_STALE_AFTER
_last_pool_refresh: dict[int, float] = {}


def _refresh_pool_job(settings: Settings) -> None:
    """Re-import the player pool and rosters. Runs in the background, own session."""
    from ..db import session_scope
    from ..services import importer

    try:
        with session_scope() as session:
            league = importer.get_active_league(session, settings)
            if league is None:
                return
            # For the current scoring period: ESPN only includes a week's projected
            # splits when asked for that week.
            importer.import_players(session, league, build_provider(settings), settings)
            importer.refresh_rosters(session, settings)
        log.info("Background player-pool refresh complete.")
    except Exception:      # noqa: BLE001 - best-effort; the manual button still works
        log.warning("Background player-pool refresh failed.")


def _maybe_refresh_pool(
    background_tasks: BackgroundTasks, session: Session, league: League, settings: Settings
) -> None:
    """Schedule a background pool refresh when the data is stale and ESPN is connected.

    Wrapped so it can NEVER break the page: this is a best-effort freshness
    optimization, so any failure here is swallowed and the (possibly stale) board
    is served rather than a 500.
    """
    try:
        from ..services import importer

        if not (settings.espn_swid and settings.espn_s2):
            return  # No credentials (demo / not connected) -- nothing to refresh from.
        now = time.monotonic()
        if now - _last_pool_refresh.get(league.id, 0.0) < _POOL_REFRESH_MIN_INTERVAL:
            return
        age = importer.data_age_seconds(session, league)
        # Age is not the only reason to re-import. When the week rolls over the
        # pool is minutes old but holds nothing for the new scoring period, and
        # every weekly number quietly becomes a season average -- so a missing
        # week counts as stale however fresh the rows are.
        week = _resolve_week(None, settings)
        if (
            age is not None and age < _POOL_STALE_AFTER
            and importer.has_weekly_projections(session, league, week)
        ):
            return
        _last_pool_refresh[league.id] = now
        background_tasks.add_task(_refresh_pool_job, settings)
    except Exception:      # noqa: BLE001 - freshness must never break the screen
        log.warning("Skipping background pool refresh (non-fatal).")


# ---------------------------------------------------------------------------
# Start / sit
# ---------------------------------------------------------------------------


@router.get("/lineup")
def start_sit(
    background_tasks: BackgroundTasks,
    week: int | None = Query(None, ge=1, le=18),
    session: Session = Depends(get_db),
    league: League = Depends(league_dep),
    engine: ValuationEngine = Depends(engine_dep),
    settings: Settings = Depends(settings_dep),
) -> dict:
    """Your best starting lineup for a week, and why each call was made."""
    _maybe_refresh_pool(background_tasks, session, league, settings)
    week = _resolve_week(week, settings)
    roster_ids = season_service.my_roster_ids(session, league)
    if not roster_ids:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=(
                "No roster found. Import your league, and set FWR_MY_TEAM_ID (or your "
                "team name) so the app knows which team is yours."
            ),
        )

    roster = season_service.build_weekly_players(
        session, league, engine, week, espn_player_ids=roster_ids
    )

    # Injured reserve is part of the roster picture, so the Week screen shows it
    # the way it shows the bench. Players parked there are NOT available to start,
    # so they come out of the optimiser entirely rather than being ranked and then
    # benched -- otherwise a stashed player could be handed a starting slot we are
    # not allowed to put him in.
    from ..services import automode

    mine = season_service.my_team(session, league)
    current_slots = automode.current_slots_by_id(mine) if mine is not None else {}
    ir_ids = {pid for pid, slot in current_slots.items() if (slot or "").upper() == "IR"}
    on_ir = [p for p in roster if p.espn_player_id in ir_ids]
    roster = [p for p in roster if p.espn_player_id not in ir_ids]

    result = optimise_lineup(roster, league_shape(league), week)

    # The moves Apply would actually send. Computed here by the same functions the
    # write path uses, rather than inferred from the tables below -- the screen and
    # the write then cannot drift apart (they did: the Start table showed two
    # starters swapping slots, a change Auto Mode correctly declines to make).
    pending_moves: list[dict] = []
    try:
        ir_plan = automode.ir_plan_for(roster + on_ir, current_slots, league)
        lineup_batch, stash_batch = automode.lineup_and_ir_moves(
            roster + on_ir, engine.shape, current_slots, ir_plan,
            # Same pins the write uses, so the preview cannot promise a move
            # that ESPN has already locked.
            locked=automode.locked_player_ids(session, league, week, roster + on_ir),
        )
        pending_moves = [
            {"espn_player_id": m.espn_player_id, "name": m.name,
             "from_slot": m.from_slot, "to_slot": m.to_slot}
            for m in (lineup_batch + stash_batch)
        ]
    except Exception:      # noqa: BLE001 - a preview must never break the screen
        log.warning("Could not compute pending lineup moves (non-fatal).")

    # Two different states, and conflating them reads as a broken screen: an
    # estimate is a rough number, a missing projection is no number at all.
    estimated = [
        p.name for p in roster
        if not p.week_projection_is_real and not p.week_projection_missing
    ]
    not_playing = [p.name for p in roster if p.week_projection_missing]
    # ESPN publishes real per-week splits only a short way ahead. Past that the
    # fallback is the season total spread evenly, which is the *same number
    # every week* -- so consecutive future weeks look identical and the screen
    # reads as broken. Say which case we are in rather than leaving the reader
    # to infer it from a list of names.
    if not roster:
        projection_basis = "none"
    elif not estimated:
        projection_basis = "espn_weekly"
    elif len(estimated) == len(roster):
        projection_basis = "season_average"
    else:
        projection_basis = "mixed"

    # Who each man plays, when, and whether that has already kicked off. Built
    # once and threaded through every serialised player on this screen.
    games, locked_ids = _schedule_context(session, league, week, roster + on_ir)

    def show(player):
        return _serialize_player(player, games=games, locked_ids=locked_ids)

    return {
        "week": week,
        "projection_basis": projection_basis,
        "estimated_count": len(estimated),
        "roster_count": len(roster),
        "projected_points": result.projected_points,
        "points_vs_naive": result.points_vs_naive,
        "starters": [
            {
                "slot": decision.slot,
                "player": show(decision.player) if decision.player else None,
                "next_best": (
                    show(decision.next_best) if decision.next_best else None
                ),
                "margin": decision.margin,
                "close_call": decision.close_call,
                "warning": decision.warning,
                "reason": decision.reason,
            }
            for decision in result.starters
        ],
        "bench": [show(p) for p in result.bench],
        "warnings": result.warnings,
        "close_calls": [
            {
                "slot": d.slot,
                "starting": d.player.name if d.player else None,
                "over": d.next_best.name if d.next_best else None,
                "margin": d.margin,
            }
            for d in result.close_calls
        ],
        "unfilled_slots": result.unfilled_slots,
        "estimated_projections": estimated,
        # ESPN published this week and left these players out of it.
        "no_projection": not_playing,
        # What ESPN has RIGHT NOW, so the screen can show where its recommendation
        # differs from your actual lineup. Without this the Start table reads as a
        # statement of fact ("he IS starting") rather than advice ("he SHOULD").
        "current_slots": {str(pid): slot for pid, slot in current_slots.items()},
        # The exact writes Apply would send -- computed by the same code that
        # sends them, so the screen can never disagree with what actually happens.
        "pending_moves": pending_moves,
        "ir": {
            "slots": int(getattr(league, "ir_slots", 0) or 0),
            "used": len(on_ir),
            "open": max(int(getattr(league, "ir_slots", 0) or 0) - len(on_ir), 0),
            "players": [show(p) for p in on_ir],
            # Healed, so ESPN will not let him stay -- and blocks every other
            # roster move until he is off IR.
            "must_return": [
                show(p) for p in on_ir
                if not automode.ir_eligible(p.injury_status)
            ],
        },
        "espn_sync": _sync_stamp(session, league),
    }


# ---------------------------------------------------------------------------
# "Why not him?" -- one player, and what the app thinks of him
# ---------------------------------------------------------------------------


def _rating_basis(engine, espn_player_id: int) -> dict | None:
    """Where this player's rating came from -- projection, production, or both."""
    source = next(
        (p for p in getattr(engine, "players", []) if p.espn_player_id == espn_player_id),
        None,
    )
    if source is None:
        return None
    try:
        return engine.rating_basis(source)
    except Exception:      # noqa: BLE001 - an explanation is never worth a 500
        return None


@router.get("/player-explain")
def player_explain(
    name: str = Query("", description="Part of a player's name."),
    espn_player_id: int | None = Query(None, description="Exact id, if you have it."),
    week: int | None = Query(None, ge=1, le=18),
    session: Session = Depends(get_db),
    league: League = Depends(league_dep),
    engine: ValuationEngine = Depends(engine_dep),
    settings: Settings = Depends(settings_dep),
) -> dict:
    """Why a particular player is, or is not, a recommendation.

    Asked for after three rounds of screenshots about one receiver: the wire
    drops a candidate who does not help, silently and with no way to ask why.
    Every exclusion the ranking applies is reported here in the order it applies,
    with the arithmetic behind it -- including the rules that run BEFORE any
    ranking, which are the ones nobody can see from the outside.
    """
    from ..engine import waivers as rules
    from ..services import automode

    week = _resolve_week(week, settings)
    pool = session.scalars(
        select(Player).where(
            Player.season == league.season, Player.source == league.source
        )
    ).all()

    if espn_player_id is not None:
        matches = [p for p in pool if p.espn_player_id == espn_player_id]
    else:
        needle = (name or "").strip().lower()
        if len(needle) < 3:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Give me at least three letters of a name.",
            )
        matches = [p for p in pool if needle in (p.name or "").lower()]

    if not matches:
        return {
            "found": False,
            "searched": name or str(espn_player_id),
            "reason": (
                "Nobody by that name is in this league's player pool. If he was "
                "just signed or called up, hit Refresh players on the League screen."
            ),
        }
    if len(matches) > 1:
        return {
            "found": False,
            "ambiguous": True,
            "searched": name,
            "candidates": [
                {"espn_player_id": p.espn_player_id, "name": p.name,
                 "position": p.position, "pro_team": p.pro_team}
                for p in matches[:10]
            ],
            "reason": "More than one player matches. Pick one.",
        }

    row = matches[0]
    scored = season_service.build_weekly_players(
        session, league, engine, week, espn_player_ids={row.espn_player_id}
    )
    player = scored[0] if scored else None
    my_ids = season_service.my_roster_ids(session, league)

    who_has_him = None
    for team in league.teams:
        if any(
            entry.get("espn_player_id") == row.espn_player_id
            for entry in (team.roster or [])
        ):
            who_has_him = team.name
            break

    out: dict = {
        "found": True,
        "week": week,
        "player": _serialize_player(player) if player else {
            "espn_player_id": row.espn_player_id, "name": row.name,
            "position": row.position, "pro_team": row.pro_team,
        },
        "rating": _rating_basis(engine, row.espn_player_id),
        "rostered_by": who_has_him,
        "on_my_team": row.espn_player_id in my_ids,
    }

    # The exclusions, in the order the ranking applies them.
    if row.espn_player_id in my_ids:
        out["verdict"] = "You already have him."
        return out
    if who_has_him:
        out["verdict"] = f"{who_has_him} has him, so he is not available."
        return out
    if player is not None and not rules.is_signed(player):
        out["verdict"] = (
            "He is on no NFL roster, so he cannot score. Players without a team "
            "are kept off the wire however good their old projection looks."
        )
        return out
    if player is None:
        out["verdict"] = "He is in the pool but has no scoring data yet."
        return out

    # He is available: show the arithmetic the ranking would have done -- on the
    # same active roster the ranking uses, IR players excluded.
    roster = season_service.build_weekly_players(
        session, league, engine, week, espn_player_ids=my_ids
    )
    mine = season_service.my_team(session, league)
    on_ir = {
        pid for pid, slot in (automode.current_slots_by_id(mine) if mine else {}).items()
        if (slot or "").upper() == "IR"
    }
    roster = [p for p in roster if p.espn_player_id not in on_ir]
    shape = league_shape(league)
    targets = recommend_waivers(
        roster=roster, free_agents=[player], shape=shape, week=week,
        faab_budget=league.acquisition_budget,
        faab_remaining=settings.faab_remaining,
        roster_is_full=len(roster) >= shape.roster_size,
        limit=1,
    )
    if targets:
        t = targets[0]
        out["math"] = {
            "week_gain": t.week_gain, "season_gain": t.season_gain,
            "insurance_gain": t.insurance_gain, "insures": t.insures,
            "depth_gain": t.depth_gain,
            "covers_byes": t.covers_byes, "verdict": t.verdict,
            "drop": _serialize_player(t.drop) if t.drop else None,
            "reasons": t.reasons,
        }
        out["verdict"] = (
            f"Worth adding ({t.verdict}): "
            + (t.reasons[0] if t.reasons else "he improves your team.")
        )
        return out

    # He helps nothing -- say what he was measured against rather than going quiet.
    insurance, insures = rules.insurance_value(roster, shape, player, None)
    best = max(
        (p for p in roster if p.position == player.position),
        key=lambda p: p.season_points, default=None,
    )
    out["math"] = {
        "week_gain": 0.0, "season_gain": 0.0,
        "insurance_gain": insurance, "insures": insures, "depth_gain": 0.0,
        "covers_byes": [],
        "verdict": "no gain", "drop": None, "reasons": [],
    }
    out["verdict"] = (
        f"He does not beat anyone you start at {player.position}"
        + (f" (your best is {best.name})" if best else "")
        + ", and he is not worth enough as cover behind them to be worth a "
        "roster spot."
    )
    return out


# ---------------------------------------------------------------------------
# Waivers
# ---------------------------------------------------------------------------


@router.post("/waivers/refresh")
def refresh_waivers(
    week: int | None = Query(None, ge=1, le=18),
    session: Session = Depends(get_db),
    league: League = Depends(league_dep),
    settings: Settings = Depends(settings_dep),
) -> dict:
    """Re-pull the free-agent pool from ESPN. Free agents move daily."""
    try:
        count = import_free_agents(
            session, league, build_provider(settings), settings, week=week
        )
    except EspnNotConfigured as exc:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT, detail=str(exc)
        ) from exc
    except EspnConnectionError as exc:
        raise HTTPException(status_code=status.HTTP_502_BAD_GATEWAY, detail=str(exc)) from exc
    from ..services import board as board_service

    board_service.clear_cache()
    return {"free_agents_imported": count}


@router.get("/waivers")
def waivers(
    background_tasks: BackgroundTasks,
    week: int | None = Query(None, ge=1, le=18),
    limit: int = Query(15, ge=1, le=50),
    session: Session = Depends(get_db),
    league: League = Depends(league_dep),
    engine: ValuationEngine = Depends(engine_dep),
    settings: Settings = Depends(settings_dep),
) -> dict:
    """Free agents ranked by what they'd actually add to your lineup."""
    _maybe_refresh_pool(background_tasks, session, league, settings)
    week = _resolve_week(week, settings)
    roster_ids = season_service.my_roster_ids(session, league)
    roster = season_service.build_weekly_players(
        session, league, engine, week, espn_player_ids=roster_ids
    )
    # Per position, not a flat cut. Sorting the whole wire by projected points
    # and keeping the top 180 is position-blind: quarterbacks project three
    # times what a kicker does, so a deep wire silently starves K and DST out
    # of the candidate pool entirely -- exactly when one of them is the upgrade
    # you needed.
    everyone = season_service.build_weekly_players(
        session, league, engine, week, availability={"FREEAGENT", "WAIVERS"}
    )
    # A player's stored availability can be stale after a draft or a trade, so it
    # cannot be trusted alone: it was listing rostered stars (Gibbs, Nacua) as
    # free agents. Anyone on any team's roster is by definition not a free agent,
    # so exclude every rostered id -- the authoritative signal -- outright.
    rostered_everywhere: set[int] = set()
    for ids in season_service.rosters_by_team(session, league).values():
        rostered_everywhere |= ids
    everyone = [p for p in everyone if p.espn_player_id not in rostered_everywhere]
    # A player on no NFL roster scores nothing, whatever projection ESPN still
    # carries for him. Filtered HERE, before the per-position cut below, because
    # an unsigned player who survives into the top-N for his position pushes a
    # real candidate out of the pool entirely.
    signed = [p for p in everyone if waiver_rules.is_signed(p)]
    unsigned_hidden = len(everyone) - len(signed)
    everyone = signed
    by_position: dict[str, list] = {}
    for player in everyone:
        by_position.setdefault(player.position, []).append(player)
    free_agents = [
        player
        for group in by_position.values()
        for player in sorted(group, key=lambda p: p.season_points, reverse=True)[
            :WIRE_DEPTH_PER_POSITION
        ]
    ]

    shape = league_shape(league)
    # A player parked on IR does not occupy an active roster spot -- that is the
    # point of the slot. Counting him made the wire demand a drop one player early,
    # exactly when the IR stash had just freed the room to add somebody.
    from ..services import automode

    mine_team = season_service.my_team(session, league)
    current_slots = automode.current_slots_by_id(mine_team) if mine_team else {}
    ir_ids = {
        pid for pid, slot in current_slots.items() if (slot or "").upper() == "IR"
    }
    active_roster = [p for p in roster if p.espn_player_id not in ir_ids]
    targets = recommend_waivers(
        # The ACTIVE roster, not everyone. A player on IR cannot be started, so
        # he must not appear in the lineup maths -- and dropping him frees an IR
        # slot, not the active spot an add needs, so he must not be offered as
        # the drop either. Reported from real use: the wire named a running back
        # sitting on IR as the man to cut.
        roster=active_roster,
        free_agents=free_agents,
        shape=shape,
        week=week,
        faab_budget=league.acquisition_budget,
        faab_remaining=settings.faab_remaining,
        roster_is_full=len(active_roster) >= shape.roster_size,
        limit=limit,
    )

    verdicts = explain_by_position(
        roster, free_agents, shape, waiver_rules.upgrade_ids(targets)
    )

    return {
        "week": week,
        "espn_sync": _sync_stamp(session, league),
        # Said out loud rather than filtered silently: a quiet exclusion invites
        # the opposite question ("why isn't he on my wire?").
        "unsigned_hidden": unsigned_hidden,
        "roster_size": len(roster),
        "roster_is_full": len(roster) >= shape.roster_size,
        "free_agents_considered": len(free_agents),
        "free_agents_available": len(everyone),
        # Why the list below looks the way it does. A wire that returns one
        # position reads as broken without this.
        "by_position": [
            {
                "position": v.position,
                "considered": v.considered,
                "best_name": v.best_name,
                "best_points": v.best_points,
                "incumbent_name": v.incumbent_name,
                "incumbent_points": v.incumbent_points,
                "helps": v.helps,
                "note": v.note,
            }
            for v in verdicts
        ],
        "uses_faab": league.uses_faab,
        "faab_budget": league.acquisition_budget,
        "faab_remaining": settings.faab_remaining,
        "targets": [
            {
                "player": _serialize_player(t.player),
                "week_gain": t.week_gain,
                "season_gain": t.season_gain,
                "drop": _serialize_player(t.drop) if t.drop else None,
                "priority": t.priority,
                "faab_bid": t.faab_bid,
                "faab_pct": t.faab_pct,
                "verdict": t.verdict,
                "reasons": t.reasons,
                # The bench case: what he is worth when a starter is out, and
                # which byes he would cover.
                "insurance_gain": t.insurance_gain,
                "insures": t.insures,
                "covers_byes": t.covers_byes,
                "depth_gain": t.depth_gain,
            }
            for t in targets
        ],
    }


# ---------------------------------------------------------------------------
# Trades
# ---------------------------------------------------------------------------


class TradeRequest(BaseModel):
    give: list[int] = Field(default_factory=list, description="ESPN player ids you send")
    receive: list[int] = Field(default_factory=list, description="ESPN player ids you get")
    their_team_id: int | None = Field(
        default=None, description="Evaluate their side too, when known"
    )
    week: int | None = Field(default=None, ge=1, le=18)


@router.post("/trade")
def trade(
    payload: TradeRequest,
    session: Session = Depends(get_db),
    league: League = Depends(league_dep),
    engine: ValuationEngine = Depends(engine_dep),
    settings: Settings = Depends(settings_dep),
) -> dict:
    """What a proposed trade does to both starting lineups."""
    if not payload.give and not payload.receive:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Pick at least one player to give or receive.",
        )

    week = _resolve_week(payload.week, settings)
    roster_ids = season_service.my_roster_ids(session, league)
    wanted = roster_ids | set(payload.give) | set(payload.receive)

    their_ids: set[int] = set()
    if payload.their_team_id:
        their_ids = season_service.team_roster_ids(league, payload.their_team_id)
        wanted |= their_ids

    everyone = {
        p.espn_player_id: p
        for p in season_service.build_weekly_players(
            session, league, engine, week, espn_player_ids=wanted
        )
    }

    missing = [pid for pid in payload.give + payload.receive if pid not in everyone]
    if missing:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Unknown player id(s): {missing}. Refresh the player pool.",
        )

    my_roster = [everyone[pid] for pid in roster_ids if pid in everyone]
    give = [everyone[pid] for pid in payload.give]
    receive = [everyone[pid] for pid in payload.receive]
    their_roster = [everyone[pid] for pid in their_ids if pid in everyone] or None

    their_label = "Their team"
    if payload.their_team_id:
        match = next(
            (t for t in league.teams if t.espn_team_id == payload.their_team_id), None
        )
        if match:
            their_label = match.name

    result = analyse_trade(
        my_roster=my_roster,
        give=give,
        receive=receive,
        shape=league_shape(league),
        week=week,
        their_roster=their_roster,
        their_label=their_label,
    )

    def side(payload_side) -> dict | None:
        if payload_side is None:
            return None
        return {
            "label": payload_side.label,
            "gives": [_serialize_player(p) for p in payload_side.gives],
            "gets": [_serialize_player(p) for p in payload_side.gets],
            "week_before": payload_side.week_before,
            "week_after": payload_side.week_after,
            "season_before": payload_side.season_before,
            "season_after": payload_side.season_after,
            "week_delta": payload_side.week_delta,
            "season_delta": payload_side.season_delta,
            "roster_change": payload_side.roster_change,
            "position_changes": payload_side.position_changes,
            "notes": payload_side.notes,
        }

    return {
        "week": result.week,
        "verdict": result.verdict,
        "summary": result.summary,
        "reasons": result.reasons,
        "my_side": side(result.my_side),
        "their_side": side(result.their_side),
    }


def _serialize_proposal(p) -> dict:
    return {
        "their_team_id": p.their_team_id,
        "their_label": p.their_label,
        "give": [_serialize_player(x) for x in p.give],
        "receive": [_serialize_player(x) for x in p.receive],
        "my_week_delta": p.my_week_delta,
        "my_season_delta": p.my_season_delta,
        "their_week_delta": p.their_week_delta,
        "their_season_delta": p.their_season_delta,
        "my_delta": p.my_delta,
        "their_delta": p.their_delta,
        "kind": p.kind,
        "headline": p.headline,
        "reasons": p.reasons,
        "notes": p.notes,
    }


@router.get("/trade-finder")
def trade_finder(
    horizon: str = Query("season", pattern="^(season|week)$"),
    include_longshots: bool = Query(True),
    week: int | None = Query(None, ge=1, le=18),
    session: Session = Depends(get_db),
    league: League = Depends(league_dep),
    engine: ValuationEngine = Depends(engine_dep),
    settings: Settings = Depends(settings_dep),
) -> dict:
    """Proposed trades with other teams that improve your starting lineup.

    `horizon` sets both the ranking and the accept/reject bar: `season`
    (rest-of-season lineup points) or `week` (win-now). Nothing is sent to ESPN
    -- these are ranked proposals to execute yourself.
    """
    resolved_week = _resolve_week(week, settings)
    result = season_service.propose_trades(
        session, league, engine, resolved_week,
        horizon=horizon, include_longshots=include_longshots,
    )
    return {
        "week": resolved_week,
        "horizon": result["horizon"],
        "reason": result.get("reason"),
        "mutual": [_serialize_proposal(p) for p in result["mutual"]],
        "longshots": [_serialize_proposal(p) for p in result["longshots"]],
    }


class TradePreviewRequest(BaseModel):
    their_team_id: int = Field(..., description="ESPN team id to propose the trade to.")
    give_ids: list[int] = Field(default_factory=list, description="Player ids you send.")
    receive_ids: list[int] = Field(default_factory=list, description="Player ids you receive.")


class TradeSendRequest(TradePreviewRequest):
    confirm: bool = Field(
        False, description="Must be true. A deliberate second step -- this sends a real proposal."
    )
    drop_ids: list[int] = Field(
        default_factory=list,
        description="Player ids to drop if the trade overflows your roster. Required, "
        "and exactly as many as the overflow, when a roster move is needed.",
    )


def require_trade_sender(user=Depends(require_user)):
    """Only accounts the owner has granted the trade-send capability get here."""
    if not getattr(user, "can_send_trades", False):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Sending trades to ESPN is not enabled for your account.",
        )
    return user


def _resolve_trade(session, league, engine, their_team_id, give_ids, receive_ids):
    """Shared by preview and send: resolve my team, their team, and the players.

    Raises HTTPException on anything that would make the proposal malformed, so
    both paths reject the same bad input identically -- the send never accepts
    something the preview would not have shown.
    """
    mine = season_service.my_team(session, league)
    if mine is None:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Your team is not identified yet, so a trade cannot be addressed.",
        )
    their_team = next((t for t in league.teams if t.espn_team_id == their_team_id), None)
    if their_team is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="No such team.")
    if their_team.espn_team_id == mine.espn_team_id:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST, detail="That is your own team."
        )

    by_id = {p.espn_player_id: p for p in engine.players}

    def resolve(ids: list[int]) -> list[trade_write.TradePlayer]:
        out = []
        for pid in ids:
            p = by_id.get(pid)
            if p is None:
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail=f"Player {pid} is not in this league's pool.",
                )
            out.append(trade_write.TradePlayer(pid, p.name, p.position))
        return out

    give = resolve(give_ids)
    receive = resolve(receive_ids)
    if not give and not receive:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="A trade needs at least one player on one side.",
        )
    return mine, their_team, give, receive


def _roster_move(session, league, engine, mine, their_team, give_ids, receive_ids):
    """Analyse whether this trade overflows either roster, and rank my safest drops."""
    rosters = season_service.rosters_by_team(session, league)
    return analyse_roster_move(
        shape=engine.shape,
        roster_limit=active_roster_limit(league.roster_slots, league.bench_slots),
        my_team_id=mine.espn_team_id, my_team_name=mine.name,
        their_team_id=their_team.espn_team_id, their_team_name=their_team.name,
        my_current=engine.roster_players(rosters.get(mine.espn_team_id) or set()),
        their_current=engine.roster_players(rosters.get(their_team.espn_team_id) or set()),
        give=engine.roster_players(set(give_ids)),
        receive=engine.roster_players(set(receive_ids)),
    )


def _serialize_roster_move(a) -> dict:
    def team(t) -> dict:
        return {
            "team_id": t.team_id, "team_name": t.team_name,
            "current_size": t.current_size, "resulting_size": t.resulting_size,
            "limit": t.limit, "drops_required": t.drops_required,
        }

    return {
        "mine": team(a.mine),
        "theirs": team(a.theirs),
        "requires_drop": a.mine.drops_required > 0,
        "their_overflow": a.theirs.drops_required > 0,
        "recommended_ids": a.recommended_ids,
        "candidates": [
            {
                "espn_player_id": c.espn_player_id, "name": c.name, "position": c.position,
                "projected_points": c.projected_points, "vor": c.vor,
                "is_starter": c.is_starter, "lineup_impact": c.lineup_impact,
                "creates_hole": c.creates_hole,
                "recommended": c.espn_player_id in a.recommended_ids,
            }
            for c in a.candidates[:10]
        ],
    }


@router.post("/trade/preview")
def trade_preview(
    payload: TradePreviewRequest,
    session: Session = Depends(get_db),
    league: League = Depends(league_dep),
    engine: ValuationEngine = Depends(engine_dep),
    settings: Settings = Depends(settings_dep),
    user=Depends(require_trade_sender),
) -> dict:
    """Build the trade proposal and show it. Sends nothing; the SWID is masked.

    Gated on the owner-granted capability. Returns the exact request a live send
    would make (method, url, body) plus a plain-English summary, so the payload
    can be verified before sending. `sent` is always False here.
    """
    mine, their_team, give, receive = _resolve_trade(
        session, league, engine, payload.their_team_id, payload.give_ids, payload.receive_ids
    )
    preview = trade_write.preview_trade(
        season=league.season,
        league_id=league.espn_league_id,
        my_team_id=mine.espn_team_id,
        my_team_name=mine.name,
        their_team_id=their_team.espn_team_id,
        their_team_name=their_team.name,
        swid=settings.espn_swid,
        give=give,
        receive=receive,
        # ESPN requires the *current* scoring period on a trade; 1 before the
        # season opens. A hardcoded 0 is rejected with SCORINGPERIOD_NOT_CURRENT.
        scoring_period_id=_resolve_week(None, settings),
    )
    move = _roster_move(
        session, league, engine, mine, their_team, payload.give_ids, payload.receive_ids
    )
    return {
        "send_enabled": trade_write.SEND_ENABLED,
        "sent": preview.sent,
        "summary": preview.summary,
        "note": preview.note,
        "request": {"method": preview.method, "url": preview.url, "body": preview.body},
        "roster_move": _serialize_roster_move(move),
    }


#: A successfully sent, identical proposal within this window is treated as a
#: duplicate and refused, so a double-tap or a retry cannot fire it twice.
_DUPLICATE_WINDOW = timedelta(hours=24)


def _audit(session, *, user, league, mine, their_team, give, receive, fp,
           outcome, ok, status_code, detail):
    """Record an attempt -- what was tried and how it went, never any credential."""
    session.add(TradeSendLog(
        user_id=getattr(user, "id", None),
        username=getattr(user, "username", "") or "",
        espn_league_id=league.espn_league_id,
        season=league.season,
        my_team_id=getattr(mine, "espn_team_id", None),
        their_team_id=getattr(their_team, "espn_team_id", None),
        give_ids=[p.espn_player_id for p in give],
        receive_ids=[p.espn_player_id for p in receive],
        fingerprint=fp,
        outcome=outcome,
        ok=ok,
        status_code=status_code,
        detail=redact(detail)[:500],
    ))
    session.commit()


def _revalidate_rosters(session, league, mine, their_team, give, receive):
    """Immediately before send: confirm each player is still where the trade says.

    Rosters change -- a player you meant to give may already be gone, or the one
    you want may have moved. Checked against the app's latest known rosters and
    failed closed: if anything no longer lines up, the send is refused rather
    than proposing a trade that cannot stand.
    """
    rosters = season_service.rosters_by_team(session, league)
    mine_now = rosters.get(mine.espn_team_id) or set()
    theirs_now = rosters.get(their_team.espn_team_id) or set()
    gone_mine = [p.name for p in give if p.espn_player_id not in mine_now]
    gone_theirs = [p.name for p in receive if p.espn_player_id not in theirs_now]
    if gone_mine or gone_theirs:
        problems = []
        if gone_mine:
            problems.append(f"no longer on your roster: {', '.join(gone_mine)}")
        if gone_theirs:
            problems.append(f"no longer on {their_team.name}: {', '.join(gone_theirs)}")
        return "; ".join(problems)
    return None


@router.post("/trade/send")
def trade_send(
    payload: TradeSendRequest,
    session: Session = Depends(get_db),
    league: League = Depends(league_dep),
    engine: ValuationEngine = Depends(engine_dep),
    settings: Settings = Depends(settings_dep),
    user=Depends(require_trade_sender),
) -> dict:
    """Stage 2: actually POST the trade proposal to ESPN. Irreversible.

    Every send must clear, in order: the install-wide kill switch, the per-user
    capability (already checked by the dependency), an explicit confirm, present
    ESPN cookies, a fresh roster revalidation, and a duplicate check. Each attempt
    -- allowed or refused -- is written to the audit log with no credentials, and
    ESPN's raw (redacted) response is returned so a rejection is never silent.
    """
    # Resolve first so even a refused attempt is audited with real teams/players.
    mine, their_team, give, receive = _resolve_trade(
        session, league, engine, payload.their_team_id, payload.give_ids, payload.receive_ids
    )
    fp = trade_write.fingerprint(
        season=league.season, league_id=league.espn_league_id,
        my_team_id=mine.espn_team_id, their_team_id=their_team.espn_team_id,
        give_ids=payload.give_ids, receive_ids=payload.receive_ids,
    )

    def refuse(code: int, outcome: str, detail: str):
        _audit(session, user=user, league=league, mine=mine, their_team=their_team,
               give=give, receive=receive, fp=fp, outcome=outcome, ok=False,
               status_code=code, detail=detail)
        raise HTTPException(status_code=code, detail=detail)

    # 1. Kill switch -- install-wide, off by default, immediate.
    if not settings.trades_send_enabled:
        refuse(status.HTTP_403_FORBIDDEN, "disabled",
               "Trade sending is switched off for this installation.")
    # 2. Explicit confirmation.
    if not payload.confirm:
        refuse(status.HTTP_400_BAD_REQUEST, "unconfirmed",
               "Confirm the send first -- this posts a real proposal to ESPN.")
    # 3. Credentials present (never logged).
    if not (settings.espn_swid and settings.espn_s2):
        refuse(status.HTTP_409_CONFLICT, "no_credentials",
               "Connect ESPN (SWID + espn_s2) before sending a trade.")
    # 4. Roster revalidation, immediately before send.
    problem = _revalidate_rosters(session, league, mine, their_team, give, receive)
    if problem:
        refuse(status.HTTP_409_CONFLICT, "roster_changed",
               f"Rosters changed since you built this trade -- {problem}. Rebuild the preview.")
    # 5. Duplicate protection: an identical proposal already sent recently.
    dupe = session.query(TradeSendLog).filter(
        TradeSendLog.fingerprint == fp,
        TradeSendLog.outcome == "sent",
        TradeSendLog.ok.is_(True),
        TradeSendLog.created_at >= utcnow() - _DUPLICATE_WINDOW,
    ).first()
    if dupe is not None:
        refuse(status.HTTP_409_CONFLICT, "duplicate",
               "This exact proposal was already sent in the last 24 hours.")

    # 6. Roster overflow (my side): ESPN rejects an over-limit trade with
    #    TRAN_ROSTER_LIMIT_EXCEEDED unless a drop clears the room. Block it here
    #    rather than send it and eat the 409, and require the user to have
    #    confirmed exactly the drops the overflow needs. Encoding those drops into
    #    ESPN's transaction body is deferred until the uneven-trade format is
    #    captured, so an over-limit trade is not posted yet even once resolved.
    move = _roster_move(
        session, league, engine, mine, their_team, payload.give_ids, payload.receive_ids
    )
    if move.mine.drops_required > 0:
        need = move.mine.drops_required
        droppable = {c.espn_player_id for c in move.candidates}
        chosen = [d for d in dict.fromkeys(payload.drop_ids) if d in droppable]
        if len(chosen) != need:
            refuse(
                status.HTTP_409_CONFLICT, "roster_overflow",
                f"Roster move required: this trade leaves you at "
                f"{move.mine.resulting_size}/{move.mine.limit}. Select exactly "
                f"{need} player(s) to drop, then send again.",
            )
        # Overflow resolved by the user's choice -- but the drop cannot yet be
        # encoded into ESPN's body, so we do not POST an over-limit trade. Record
        # the intent and tell the user plainly instead of triggering a 409.
        _audit(session, user=user, league=league, mine=mine, their_team=their_team,
               give=give, receive=receive, fp=fp, outcome="pending_drop", ok=False,
               status_code=0, detail=f"drops confirmed: {chosen}")
        return {
            "ok": False,
            "status_code": 0,
            "summary": trade_write._summary(  # noqa: SLF001 - reuse the human summary
                mine.name, their_team.name, give, receive),
            "response": (
                "Drop selection recorded. Submitting an over-limit trade to ESPN "
                "is pending the uneven-trade format capture; even trades send now."
            ),
            "roster_move": _serialize_roster_move(move),
        }

    # All guards cleared -- send.
    result = trade_write.send_trade(
        season=league.season,
        league_id=league.espn_league_id,
        my_team_id=mine.espn_team_id,
        my_team_name=mine.name,
        their_team_id=their_team.espn_team_id,
        their_team_name=their_team.name,
        swid=settings.espn_swid,
        espn_s2=settings.espn_s2,
        give=give,
        receive=receive,
        # ESPN requires the *current* scoring period on a trade (1 pre-season);
        # a wrong value returns 409 TRAN_INVALID_SCORINGPERIOD_NOT_CURRENT.
        scoring_period_id=_resolve_week(None, settings),
    )
    _audit(session, user=user, league=league, mine=mine, their_team=their_team,
           give=give, receive=receive, fp=fp,
           outcome="sent" if result.ok else "rejected", ok=result.ok,
           status_code=result.status_code, detail=result.response)
    log.info(
        "User %s sent trade proposal to team %s: ok=%s status=%s",
        getattr(user, "username", "?"), their_team.espn_team_id, result.ok, result.status_code,
    )
    return {
        "ok": result.ok,
        "status_code": result.status_code,
        "summary": result.summary,
        "response": result.response,
    }


@router.get("/roster")
def roster(
    week: int | None = Query(None, ge=1, le=18),
    team_id: int | None = Query(
        None, description="ESPN team id. Omit for my own roster."
    ),
    session: Session = Depends(get_db),
    league: League = Depends(league_dep),
    engine: ValuationEngine = Depends(engine_dep),
    settings: Settings = Depends(settings_dep),
) -> dict:
    """A roster with this week's numbers -- the picker for the trade screen.

    Takes a team id because a trade needs both sides. Without it this returned
    only my own roster, so the other team's picker was filtered against players
    that could never be in it and always came back empty.
    """
    week = _resolve_week(week, settings)

    if team_id is None:
        roster_ids = season_service.my_roster_ids(session, league)
        team_name = next((t.name for t in league.teams if t.is_mine), "My team")
    else:
        team = next((t for t in league.teams if t.espn_team_id == team_id), None)
        if team is None:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=f"No team {team_id} in this league.",
            )
        roster_ids = season_service.team_roster_ids(league, team_id)
        team_name = team.name

    players = season_service.build_weekly_players(
        session, league, engine, week, espn_player_ids=roster_ids
    )
    return {
        "week": week,
        "team_id": team_id,
        "team_name": team_name,
        "players": [_serialize_player(p) for p in players],
        "teams": [
            {"espn_team_id": t.espn_team_id, "name": t.name, "is_mine": t.is_mine}
            for t in league.teams
        ],
    }


# ---------------------------------------------------------------------------
# Auto Mode -- autonomous team management, staged and dry-run first
# ---------------------------------------------------------------------------


class AutoModeSettings(BaseModel):
    auto_mode: bool | None = None
    auto_lineup: bool | None = None
    auto_waivers: bool | None = None
    auto_trades: bool | None = None
    auto_faab_max: int | None = Field(None, ge=0, le=1000)
    #: "alert" (default) or "drop" -- what to do when a healed player must leave
    #: IR but the bench is full. Dropping is irreversible, so it is opt-in.
    auto_ir_return: str | None = Field(None, pattern="^(alert|drop)$")


class LineupApplyRequest(BaseModel):
    confirm: bool = Field(
        False, description="Must be true -- this writes your starting lineup to ESPN."
    )
    week: int | None = Field(default=None, ge=1, le=18)


def require_auto_mode(user=Depends(require_user)):
    """Only accounts the owner has granted the Auto Mode capability get here."""
    if not getattr(user, "can_auto_mode", False):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Auto Mode is not enabled for your account.",
        )
    return user


def _auto_run(session, *, user, tier, statusname, summary):
    """Record one Auto Mode write attempt -- credential-free, like the trade audit."""
    session.add(AutoModeRun(
        user_id=getattr(user, "id", None),
        username=getattr(user, "username", "") or "",
        tier=tier, status=statusname, summary=redact(summary)[:600],
    ))
    session.commit()


def _sync_stamp(session, league) -> dict:
    """When our roster slots last came from ESPN -- shown on the screens that use them."""
    from ..services import importer

    age = importer.roster_age_seconds(league)
    return {"synced_at": league.imported_at, "age_seconds": None if age is None else round(age)}


@router.post("/sync")
def sync_from_espn(
    session: Session = Depends(get_db),
    league: League = Depends(league_dep),
    settings: Settings = Depends(settings_dep),
) -> dict:
    """Pull rosters and league settings from ESPN right now, ignoring the timer.

    The screens refresh themselves when our copy is old enough to be wrong, but a
    move you just made in the ESPN app should not need a wait -- this is that
    button. Teams and settings always; the player pool only when it is actually
    out of date.

    That second part was missing, and it made the button quietly dishonest. Slots
    live on teams, but injury tags live on the player pool -- so "Sync now" could
    report success while still believing a man ruled out that morning was fit to
    start. Bounded on purpose: pressing it repeatedly re-pulls the pool at most
    once per staleness window, so the button stays quick.
    """
    from ..services import importer

    ok = importer.maybe_refresh_rosters(session, league, settings, force=True)
    week = _resolve_week(None, settings)
    if not importer.pool_is_current(session, league, week):
        importer.refresh_player_pool(session, settings, week=week)
    league = importer.get_active_league(session, settings) or league
    return {
        "ok": ok,
        "note": (
            "" if ok else
            "Nothing to sync -- connect ESPN first (or ESPN did not answer; your "
            "stored roster is still in place)."
        ),
        **_sync_stamp(session, league),
    }


def _refresh_rosters(session, settings) -> bool:
    """Refresh team rosters from ESPN before a write (see importer.refresh_rosters)."""
    from ..services import importer

    return importer.refresh_rosters(session, settings)


@router.post("/lineup/apply")
def lineup_apply(
    payload: LineupApplyRequest,
    session: Session = Depends(get_db),
    league: League = Depends(league_dep),
    engine: ValuationEngine = Depends(engine_dep),
    settings: Settings = Depends(settings_dep),
    user=Depends(require_auto_mode),
) -> dict:
    """Auto Mode's first real ESPN write: set my optimal starting lineup.

    Setting your own lineup is the safest write -- it only touches your team and
    is fully reversible. It must clear, in order: the install-wide Auto Mode kill
    switch, the per-user capability (checked by the dependency), an explicit
    confirm, and present ESPN cookies. The computed moves and ESPN's raw
    (redacted) response are returned so a rejected envelope is visible and
    correctable, exactly as we did with the trade sender. Every attempt --
    allowed or refused -- is written to the Auto Mode activity log, credential-free.
    """
    def refuse(code: int, statusname: str, detail: str):
        _auto_run(session, user=user, tier="lineup", statusname=statusname, summary=detail)
        raise HTTPException(status_code=code, detail=detail)

    # 1. Install-wide Auto Mode kill switch, off by default.
    if not getattr(settings, "auto_mode_enabled", False):
        refuse(status.HTTP_403_FORBIDDEN, "disabled",
               "Auto Mode is switched off for this installation.")
    # 2. Explicit confirmation.
    if not payload.confirm:
        refuse(status.HTTP_400_BAD_REQUEST, "unconfirmed",
               "Confirm first -- this writes your starting lineup to ESPN.")
    # 3. Credentials present (never logged).
    if not (settings.espn_swid and settings.espn_s2):
        refuse(status.HTTP_409_CONFLICT, "no_credentials",
               "Connect ESPN (SWID + espn_s2) before setting a lineup.")

    # Refresh from ESPN so we diff against the real current lineup, not a stale
    # copy -- otherwise a move ESPN already made is re-sent and refused as
    # redundant (TRAN_ROSTER_SAME_SLOT).
    _refresh_rosters(session, settings)

    mine = season_service.my_team(session, league)
    if mine is None:
        refuse(status.HTTP_409_CONFLICT, "no_team",
               "Your team is not identified yet, so a lineup cannot be set.")
    my_ids = season_service.my_roster_ids(session, league)
    if not my_ids:
        refuse(status.HTTP_409_CONFLICT, "no_roster",
               "No roster found for your team. Import your league first.")

    from ..services import automode

    scoring_period_id = _resolve_week(payload.week, settings)
    # Scored for THIS week, so an OUT or bye player is actually benched.
    roster = automode.weekly_roster(session, league, engine, scoring_period_id, my_ids)
    current = automode.current_slots_by_id(mine)
    # Stash the hurt, leave IR alone, and never move someone we cannot move.
    from ..services import runtime_config

    ir = automode.ir_plan_for(
        roster, current, league,
        ir_return=automode.resolve_ir_return(runtime_config.user_config(session, user)),
    )
    moves, stash = automode.lineup_and_ir_moves(
        roster, engine.shape, current, ir,
        locked=automode.locked_player_ids(session, league, scoring_period_id, roster),
    )

    def send(batch):
        return lineup_write.set_lineup(
            season=league.season,
            league_id=league.espn_league_id,
            team_id=mine.espn_team_id,
            swid=settings.espn_swid,
            espn_s2=settings.espn_s2,
            scoring_period_id=scoring_period_id,
            moves=batch,
        )

    result = send(moves)
    # The stash is its own transaction: if this league refuses an OUT player in an
    # IR slot, the lineup above still stands.
    stash_result = send(stash) if (result.ok and stash) else None
    if stash_result is not None and stash_result.ok:
        moves = moves + stash
        result.moves = result.moves + stash_result.moves

    move_summary = (
        "already optimal -- no change" if not moves
        else "; ".join(f"{m.name} {m.from_slot}->{m.to_slot}" for m in moves)
    )
    if stash_result is not None and not stash_result.ok:
        move_summary += (
            f" (IR stash refused, HTTP {stash_result.status_code} -- "
            "lineup itself applied)"
        )
    if ir.blocked:
        _auto_run(session, user=user, tier="lineup", statusname="needs_attention",
                  summary=automode.ir_blocked_message(ir))
    if ir.from_ir:
        _auto_run(session, user=user, tier="lineup", statusname="needs_attention",
                  summary=automode.ir_return_message(ir))
    _auto_run(
        session, user=user, tier="lineup",
        statusname="applied" if result.ok else "rejected",
        summary=f"HTTP {result.status_code}: {move_summary}",
    )
    log.info(
        "User %s applied lineup to team %s: ok=%s status=%s moves=%s",
        getattr(user, "username", "?"), mine.espn_team_id, result.ok,
        result.status_code, len(moves),
    )
    if result.ok and moves:
        # Pull ESPN's new truth immediately. Without this the screen that reloads
        # next still shows the slots from before the write -- the app and ESPN
        # visibly disagreeing about a move the app just made.
        _refresh_rosters(session, settings)

    return {
        "ok": result.ok,
        "status_code": result.status_code,
        "moves": [
            {"espn_player_id": m.espn_player_id, "name": m.name,
             "from_slot": m.from_slot, "to_slot": m.to_slot}
            for m in result.moves
        ],
        "response": result.response,
        "ir": _serialize_ir(ir),
    }


# ---------------------------------------------------------------------------
# Waivers -- add/drop and FAAB claims (guarded like the trade sender)
# ---------------------------------------------------------------------------


class WaiverPreviewRequest(BaseModel):
    add_id: int = Field(..., description="ESPN player id to add / claim.")
    drop_id: int | None = Field(None, description="ESPN player id to drop, if any.")
    bid: int = Field(0, ge=0, le=1000, description="FAAB bid for a waiver claim.")


class WaiverApplyRequest(WaiverPreviewRequest):
    confirm: bool = Field(
        False, description="Must be true -- this submits a real add/drop or claim to ESPN."
    )
    week: int | None = Field(default=None, ge=1, le=18)


#: A successful, identical claim within this window is treated as a duplicate.
_WAIVER_DUPLICATE_WINDOW = timedelta(hours=24)


def _resolve_waiver(session, league, mine, add_id, drop_id):
    """Resolve the add (and optional drop) into WaiverPlayers + the add's availability.

    Fails closed on anything malformed so preview and apply reject identically.
    """
    ids = {add_id} | ({drop_id} if drop_id else set())
    rows = {
        p.espn_player_id: p
        for p in session.scalars(
            select(Player).where(
                Player.season == league.season,
                Player.source == league.source,
                Player.espn_player_id.in_(ids),
            )
        ).all()
    }
    add_row = rows.get(add_id)
    if add_row is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Player {add_id} is not in this league's pool. Refresh free agents.",
        )
    add = waiver_write.WaiverPlayer(add_id, add_row.name, add_row.position)

    drop = None
    if drop_id:
        drop_row = rows.get(drop_id)
        if drop_row is None:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=f"Drop player {drop_id} is not in this league's pool.",
            )
        drop = waiver_write.WaiverPlayer(drop_id, drop_row.name, drop_row.position)
    return add, drop, (add_row.availability or "")


def _revalidate_waiver(session, league, mine, add_id, drop_id):
    """Immediately before submit: the add must still be available, the drop mine."""
    mine_ids = season_service.team_roster_ids(league, mine.espn_team_id)
    if add_id in mine_ids:
        return "you already roster that player."
    if drop_id and drop_id not in mine_ids:
        return "the player you want to drop is no longer on your roster."
    # The add must not belong to another team (already rostered elsewhere).
    add_row = session.scalars(
        select(Player).where(
            Player.season == league.season,
            Player.source == league.source,
            Player.espn_player_id == add_id,
        )
    ).first()
    if add_row is not None and (add_row.availability or "").upper() not in {"FREEAGENT", "WAIVERS"}:
        return "that player is no longer a free agent."
    return None


# ---------------------------------------------------------------------------
# Getting a healed player off IR -- from inside the app
# ---------------------------------------------------------------------------


class IrReturnRequest(BaseModel):
    espn_player_id: int = Field(..., description="The player currently in an IR slot.")
    drop_id: int | None = Field(
        None, description="Who to drop to make room. Only needed when the roster is full."
    )
    confirm: bool = Field(False, description="Must be true to write anything to ESPN.")
    week: int | None = Field(default=None, ge=1, le=18)


def _ir_context(session, league, engine, week, player_id):
    """(mine, roster, the player's row, bench_free) for an IR return. Fails closed."""
    mine = season_service.my_team(session, league)
    if mine is None:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Your team is not identified yet.",
        )
    my_ids = season_service.my_roster_ids(session, league)
    from ..engine.roster_move import active_roster_limit
    from ..services import automode

    roster = automode.weekly_roster(session, league, engine, week, my_ids)
    current = automode.current_slots_by_id(mine)
    if (current.get(player_id) or "").upper() != "IR":
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="That player is not in an IR slot, so there is nothing to move.",
        )
    player = next((p for p in roster if p.espn_player_id == player_id), None)
    if player is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="That player is not on your roster.",
        )
    limit = active_roster_limit(
        getattr(league, "roster_slots", None), getattr(league, "bench_slots", 0)
    )
    # A player on IR does not occupy an active spot -- that is what has to change.
    active = sum(1 for slot in current.values() if (slot or "").upper() != "IR")
    return mine, roster, current, player, max(limit - active, 0)


def _drop_candidates(roster, current, exclude: set[int], limit: int = 6) -> list[dict]:
    """Bench players a drop could take, cheapest first. Named only -- never dropped here."""
    bench = [
        p for p in roster
        if (current.get(p.espn_player_id) or "BE").upper() == "BE"
        and p.espn_player_id not in exclude
    ]
    bench.sort(key=lambda p: (p.projected_points, p.name))
    return [
        {
            "espn_player_id": p.espn_player_id, "name": p.name, "position": p.position,
            "projected_points": round(p.projected_points, 1),
            "injury_status": p.injury_status,
        }
        for p in bench[:limit]
    ]


@router.post("/ir/return")
def ir_return(
    payload: IrReturnRequest,
    session: Session = Depends(get_db),
    league: League = Depends(league_dep),
    engine: ValuationEngine = Depends(engine_dep),
    settings: Settings = Depends(settings_dep),
    user=Depends(require_auto_mode),
) -> dict:
    """Move a healed player off IR and onto my bench, dropping someone if I say so.

    ESPN forces a healed player off IR and blocks every other roster move until he
    is off it, so this has to be doable from here rather than only in the ESPN app.
    Two shapes, both staged:

      Room on the bench -- one lineup move, IR to BE. Reversible, so it needs only
      the usual confirm.
      Roster full      -- nothing happens without an explicit `drop_id`. The drop
      is a separate, irreversible write, so it is named in the preview, confirmed
      by hand, and audited; only if ESPN accepts it do we send the bench move.

    With `confirm` false this writes nothing and returns the plan.
    """
    from ..services import automode

    def refuse(code: int, statusname: str, detail: str):
        _auto_run(session, user=user, tier="lineup", statusname=statusname, summary=detail)
        raise HTTPException(status_code=code, detail=detail)

    if not getattr(settings, "auto_mode_enabled", False):
        refuse(status.HTTP_403_FORBIDDEN, "disabled",
               "Auto Mode is switched off for this installation.")
    if not (settings.espn_swid and settings.espn_s2):
        refuse(status.HTTP_409_CONFLICT, "no_credentials",
               "Connect ESPN (SWID + espn_s2) before moving a player off IR.")

    # Diff against ESPN's real roster, not a stale copy.
    _refresh_rosters(session, settings)
    week = _resolve_week(payload.week, settings)
    mine, roster, current, player, bench_free = _ir_context(
        session, league, engine, week, payload.espn_player_id
    )
    still_hurt = automode.ir_eligible(player.injury_status)
    needs_drop = bench_free <= 0 and not payload.drop_id
    plan = {
        "player": {
            "espn_player_id": player.espn_player_id, "name": player.name,
            "position": player.position, "injury_status": player.injury_status,
        },
        "bench_free": bench_free,
        "still_ir_eligible": still_hurt,
        "needs_drop": needs_drop,
        "candidates": _drop_candidates(
            roster, current, exclude={player.espn_player_id}
        ) if bench_free <= 0 else [],
    }

    if not payload.confirm:
        plan["ok"] = False
        plan["preview"] = True
        return plan
    if needs_drop:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=(
                "Your roster is full, so ESPN will not take him back on the bench "
                "until you drop someone. Pick who to drop and confirm again."
            ),
        )

    dropped = None
    if payload.drop_id:
        if payload.drop_id not in season_service.team_roster_ids(league, mine.espn_team_id):
            refuse(status.HTTP_409_CONFLICT, "roster_changed",
                   "The player you want to drop is no longer on your roster.")
        _, drop_player, _ = _resolve_waiver(
            session, league, mine, payload.drop_id, None
        )
        drop_player = drop_player or waiver_write.WaiverPlayer(
            payload.drop_id,
            next((p.name for p in roster if p.espn_player_id == payload.drop_id), "Player"),
            next((p.position for p in roster if p.espn_player_id == payload.drop_id), ""),
        )
        drop_result = waiver_write.send_drop(
            season=league.season,
            league_id=league.espn_league_id,
            team_id=mine.espn_team_id,
            swid=settings.espn_swid,
            espn_s2=settings.espn_s2,
            scoring_period_id=week,
            drop=drop_player,
        )
        _waiver_audit(
            session, user=user, league=league, mine=mine, add=None, drop=drop_player,
            kind="DROP", bid=0,
            fp=waiver_write.fingerprint(
                season=league.season, league_id=league.espn_league_id,
                team_id=mine.espn_team_id, add_id=0, drop_id=payload.drop_id,
            ),
            outcome="submitted" if drop_result.ok else "rejected", ok=drop_result.ok,
            status_code=drop_result.status_code, detail=drop_result.response,
        )
        dropped = {
            "ok": drop_result.ok, "status_code": drop_result.status_code,
            "name": drop_player.name, "response": drop_result.response,
        }
        if not drop_result.ok:
            # The spot never opened, so the bench move would only fail too.
            plan.update({"ok": False, "dropped": dropped, "moved": None,
                         "detail": "ESPN did not accept the drop, so nothing was moved."})
            return plan
        _refresh_rosters(session, settings)

    move = lineup_write.LineupMove(player.espn_player_id, player.name, "IR", "BE")
    result = lineup_write.set_lineup(
        season=league.season,
        league_id=league.espn_league_id,
        team_id=mine.espn_team_id,
        swid=settings.espn_swid,
        espn_s2=settings.espn_s2,
        scoring_period_id=week,
        moves=[move],
    )
    _auto_run(
        session, user=user, tier="lineup",
        statusname="applied" if result.ok else "rejected",
        summary=(
            f"HTTP {result.status_code}: {player.name} IR->BE"
            + (f" (dropped {dropped['name']})" if dropped else "")
        ),
    )
    if result.ok:
        _refresh_rosters(session, settings)
    plan.update({
        "ok": result.ok,
        "dropped": dropped,
        "moved": {
            "ok": result.ok, "status_code": result.status_code,
            "name": player.name, "response": result.response,
        },
    })
    return plan


def _waiver_audit(session, *, user, league, mine, add, drop, kind, bid, fp,
                  outcome, ok, status_code, detail):
    """Record one waiver attempt -- what was tried and how it went, no credentials."""
    session.add(WaiverClaimLog(
        user_id=getattr(user, "id", None),
        username=getattr(user, "username", "") or "",
        espn_league_id=league.espn_league_id,
        season=league.season,
        my_team_id=getattr(mine, "espn_team_id", None),
        kind=kind,
        add_id=add.espn_player_id if add else None,
        drop_id=drop.espn_player_id if drop else None,
        bid=int(bid or 0),
        fingerprint=fp,
        outcome=outcome,
        ok=ok,
        status_code=status_code,
        detail=redact(detail)[:500],
    ))
    session.commit()


@router.post("/waiver/preview")
def waiver_preview(
    payload: WaiverPreviewRequest,
    session: Session = Depends(get_db),
    league: League = Depends(league_dep),
    settings: Settings = Depends(settings_dep),
    user=Depends(require_auto_mode),
) -> dict:
    """Show the exact add/drop (or claim) that a submit would make. Sends nothing."""
    mine = season_service.my_team(session, league)
    if mine is None:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Your team is not identified yet, so a waiver move cannot be built.",
        )
    add, drop, availability = _resolve_waiver(
        session, league, mine, payload.add_id, payload.drop_id
    )
    kind = waiver_write.transaction_type(availability)
    return {
        "write_enabled": waiver_write.WAIVER_WRITE_ENABLED,
        "kind": kind,
        "summary": waiver_write._summary(add, drop, kind, payload.bid),  # noqa: SLF001
        "add": {"espn_player_id": add.espn_player_id, "name": add.name, "position": add.position},
        "drop": (
            {"espn_player_id": drop.espn_player_id, "name": drop.name, "position": drop.position}
            if drop else None
        ),
        "bid": payload.bid if kind == "WAIVER" else 0,
    }


@router.post("/waiver/apply")
def waiver_apply(
    payload: WaiverApplyRequest,
    session: Session = Depends(get_db),
    league: League = Depends(league_dep),
    settings: Settings = Depends(settings_dep),
    user=Depends(require_auto_mode),
) -> dict:
    """Submit an add/drop or FAAB claim to ESPN. Partly irreversible.

    Clears, in order: the install-wide Auto Mode kill switch, the per-user
    capability (checked by the dependency), an explicit confirm, present ESPN
    cookies, a fresh revalidation, and a duplicate check. Every attempt is audited
    without credentials, and ESPN's raw (redacted) response is surfaced.
    """
    mine = season_service.my_team(session, league)
    if mine is None:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Your team is not identified yet, so a waiver move cannot be submitted.",
        )
    add, drop, availability = _resolve_waiver(
        session, league, mine, payload.add_id, payload.drop_id
    )
    kind = waiver_write.transaction_type(availability)
    fp = waiver_write.fingerprint(
        season=league.season, league_id=league.espn_league_id,
        team_id=mine.espn_team_id, add_id=payload.add_id, drop_id=payload.drop_id,
    )

    def refuse(code: int, outcome: str, detail: str):
        _waiver_audit(session, user=user, league=league, mine=mine, add=add, drop=drop,
                      kind=kind, bid=payload.bid, fp=fp, outcome=outcome, ok=False,
                      status_code=code, detail=detail)
        raise HTTPException(status_code=code, detail=detail)

    # 1. Install-wide Auto Mode kill switch, off by default.
    if not getattr(settings, "auto_mode_enabled", False):
        refuse(status.HTTP_403_FORBIDDEN, "disabled",
               "Auto Mode is switched off for this installation.")
    # 2. Explicit confirmation.
    if not payload.confirm:
        refuse(status.HTTP_400_BAD_REQUEST, "unconfirmed",
               "Confirm first -- this submits a real add/drop to ESPN.")
    # 3. Credentials present (never logged).
    if not (settings.espn_swid and settings.espn_s2):
        refuse(status.HTTP_409_CONFLICT, "no_credentials",
               "Connect ESPN (SWID + espn_s2) before a waiver move.")
    # Refresh from ESPN so revalidation sees the real rosters, not a stale copy.
    _refresh_rosters(session, settings)
    # 4. Revalidate against the latest known rosters.
    problem = _revalidate_waiver(session, league, mine, payload.add_id, payload.drop_id)
    if problem:
        refuse(status.HTTP_409_CONFLICT, "roster_changed",
               f"Rosters changed since you built this -- {problem} Rebuild it.")
    # 5. Duplicate protection.
    dupe = session.query(WaiverClaimLog).filter(
        WaiverClaimLog.fingerprint == fp,
        WaiverClaimLog.outcome == "submitted",
        WaiverClaimLog.ok.is_(True),
        WaiverClaimLog.created_at >= utcnow() - _WAIVER_DUPLICATE_WINDOW,
    ).first()
    if dupe is not None:
        refuse(status.HTTP_409_CONFLICT, "duplicate",
               "This exact add/drop was already submitted in the last 24 hours.")

    result = waiver_write.send_waiver(
        season=league.season,
        league_id=league.espn_league_id,
        team_id=mine.espn_team_id,
        swid=settings.espn_swid,
        espn_s2=settings.espn_s2,
        scoring_period_id=_resolve_week(payload.week, settings),
        add=add,
        drop=drop,
        availability=availability,
        bid=payload.bid,
    )
    _waiver_audit(session, user=user, league=league, mine=mine, add=add, drop=drop,
                  kind=kind, bid=payload.bid, fp=fp,
                  outcome="submitted" if result.ok else "rejected", ok=result.ok,
                  status_code=result.status_code, detail=result.response)
    log.info(
        "User %s submitted %s add=%s drop=%s: ok=%s status=%s",
        getattr(user, "username", "?"), kind, payload.add_id, payload.drop_id,
        result.ok, result.status_code,
    )
    if result.ok:
        # An accepted add/drop changes the roster we render everywhere; pull it now
        # so the next screen is not still showing the player we just dropped.
        _refresh_rosters(session, settings)

    return {
        "ok": result.ok,
        "status_code": result.status_code,
        "kind": result.kind,
        "summary": result.summary,
        "response": result.response,
    }


def _auto_gates(session, settings, user):
    """(install_on, capable, config) -- the three things Auto Mode needs."""
    from ..services import runtime_config

    return (
        bool(getattr(settings, "auto_mode_enabled", False)),
        bool(getattr(user, "can_auto_mode", False)),
        runtime_config.user_config(session, user),
    )


def _auto_plan_payload(plan) -> dict:
    return {
        "active": plan.active, "dry_run": plan.dry_run, "reason": plan.reason,
        "lineup": plan.lineup, "waivers": plan.waivers, "trades": plan.trades,
        "ir": plan.ir,
    }


@router.get("/automode")
def automode_status(
    session: Session = Depends(get_db),
    league: League = Depends(league_dep),
    engine: ValuationEngine = Depends(engine_dep),
    settings: Settings = Depends(settings_dep),
    user=Depends(require_user),
) -> dict:
    """This user's Auto Mode gates, its dry-run plan, and recent activity.

    Computes what Auto Mode *would* do (optimal lineup, a trade suggestion) and
    logs the cycle. Writes nothing to ESPN -- Auto Mode is dry-run until each
    write's payload is captured.
    """
    from ..models import AutoModeRun
    from ..services import automode

    install_on, capable, config = _auto_gates(session, settings, user)

    trade_headline = None
    if config is not None and getattr(config, "auto_trades", False):
        try:
            week = _resolve_week(None, settings)
            result = season_service.propose_trades(
                session, league, engine, week, horizon="season", include_longshots=False
            )
            if result.get("mutual"):
                trade_headline = getattr(result["mutual"][0], "headline", None)
        except Exception:      # noqa: BLE001 - a plan is best-effort, never a 500
            trade_headline = None

    plan = automode.build_plan(
        session, league, engine, user, config,
        install_on=install_on, week=_resolve_week(None, settings),
        trade_headline=trade_headline,
    )
    if plan.active:
        automode.log_cycle(session, user, plan)

    recent = session.query(AutoModeRun).filter(
        AutoModeRun.user_id == getattr(user, "id", None)
    ).order_by(AutoModeRun.id.desc()).limit(20).all()

    return {
        "gates": {
            "install_enabled": install_on,
            "capable": capable,
            "user_enabled": bool(getattr(config, "auto_mode", False)) if config else False,
        },
        "tiers": {
            "lineup": bool(getattr(config, "auto_lineup", False)) if config else False,
            "waivers": bool(getattr(config, "auto_waivers", False)) if config else False,
            "trades": bool(getattr(config, "auto_trades", False)) if config else False,
        },
        "faab_max": int(getattr(config, "auto_faab_max", 0) or 0) if config else 0,
        "ir_return": automode.resolve_ir_return(config),
        "espn_sync": _sync_stamp(session, league),
        "plan": _auto_plan_payload(plan),
        "activity": [
            {"at": r.created_at, "tier": r.tier, "status": r.status, "summary": r.summary}
            for r in recent
        ],
    }


@router.post("/automode/settings")
def automode_settings(
    payload: AutoModeSettings,
    session: Session = Depends(get_db),
    user=Depends(require_user),
) -> dict:
    """Set this user's Auto Mode opt-in and tiers. Requires the granted capability.

    Turning tiers on only takes effect when the owner has granted Auto Mode and
    the install switch is on -- but a user can pre-set their preferences either
    way. Never writes to ESPN.
    """
    if payload.auto_mode and not bool(getattr(user, "can_auto_mode", False)):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Auto Mode is not enabled for your account. Ask the league admin.",
        )
    from ..services import automode as automode_service
    from ..services import runtime_config

    config = runtime_config._get_or_create_config(session, user)  # noqa: SLF001
    for field_name in (
        "auto_mode", "auto_lineup", "auto_waivers", "auto_trades", "auto_faab_max",
        "auto_ir_return",
    ):
        value = getattr(payload, field_name)
        if value is not None:
            setattr(config, field_name, value)
    session.commit()
    return {
        "ok": True,
        "auto_mode": bool(getattr(config, "auto_mode", False)),
        "tiers": {
            "lineup": bool(getattr(config, "auto_lineup", False)),
            "waivers": bool(getattr(config, "auto_waivers", False)),
            "trades": bool(getattr(config, "auto_trades", False)),
        },
        "faab_max": int(getattr(config, "auto_faab_max", 0) or 0),
        "ir_return": automode_service.resolve_ir_return(config),
    }


@router.post("/automode/run")
def automode_run_now(
    session: Session = Depends(get_db),
    settings: Settings = Depends(settings_dep),
    user=Depends(require_auto_mode),
) -> dict:
    """Run *my* Auto Mode cycle now -- exactly what the scheduler does, on demand.

    The same autonomous cycle the Windows task fires, scoped to the calling user,
    so a permitted user can trigger and watch it without waiting for the schedule.
    Requires the granted capability (dependency); the cycle itself still enforces
    the install switch and the user's own opt-in, and writes nothing otherwise.
    """
    from ..services import automode_runner

    result = automode_runner.run_cycle(session, only_user_id=user.id)
    if not result.get("install_enabled"):
        return {"ran": False, "reason": "Auto Mode is switched off for this installation.",
                "actions": []}
    mine = next((r for r in result.get("ran", []) if r.get("user") == user.username), None)
    if mine is None:
        return {"ran": False,
                "reason": "Turn on your Auto Mode opt-in (and at least one tier) first.",
                "actions": []}
    return {"ran": True, "actions": mine.get("actions", [])}
