"""Phase 1 + Phase 2 -- import a league and its player pool into SQLite.

Imports are idempotent upserts keyed on (league_id, season) and
(season, espn_player_id), so re-running is safe and cheap.  Everything the
valuation engine needs is persisted, which means the app keeps working if ESPN
goes down between your import and your draft.
"""

from __future__ import annotations

import logging
import time
from datetime import datetime, timezone

from sqlalchemy import select
from sqlalchemy.orm import Session

from ..config import Settings, get_settings
from ..models import (
    HistoricalDraftPick,
    League,
    LeagueTeam,
    Player,
    PlayerProjection,
    PlayerActuals,
    PlayerWeeklyProjection,
    ProTeamGame,
    ProjectionSource,
    ScoringRule,
    utcnow,
)
from .provider import DataProvider, build_provider

log = logging.getLogger(__name__)

#: Ships with ESPN.  Add a row here plus an adapter to blend another source.
DEFAULT_PROJECTION_SOURCES = [
    {"key": "espn", "label": "ESPN season projections", "weight": 1.0},
    {"key": "demo", "label": "Synthetic demo projections", "weight": 1.0},
]


class ImportError_(RuntimeError):
    """Raised when an import cannot complete."""


def ensure_projection_sources(session: Session) -> None:
    existing = {row.key for row in session.scalars(select(ProjectionSource)).all()}
    for source in DEFAULT_PROJECTION_SOURCES:
        if source["key"] not in existing:
            session.add(ProjectionSource(**source, enabled=True))
    session.flush()


def get_active_league(session: Session, settings: Settings | None = None) -> League | None:
    """The league these settings point at, or None.

    Strict on purpose. This used to fall back to "whatever was imported most
    recently" when nothing matched, which was harmless with one user and a
    disclosure with two: a signed-in account that had configured no league of
    its own was handed somebody else's, with their roster and their waivers.

    No configured league now means no league, and the caller says so.
    """
    settings = settings or get_settings()

    if settings.demo_mode:
        # Demo mode is explicitly "show me anything"; that is its whole job.
        return session.scalars(
            select(League).order_by(League.imported_at.desc())
        ).first()

    if settings.espn_league_id is None:
        return None

    return session.scalars(
        select(League)
        .where(
            League.espn_league_id == settings.espn_league_id,
            League.season == settings.espn_season,
        )
        .order_by(League.imported_at.desc())
    ).first()


def data_age_seconds(session: Session, league: League) -> float | None:
    """How long since the player pool was last imported, or None if empty."""
    latest = session.scalars(
        select(Player.updated_at)
        .where(Player.season == league.season, Player.source == league.source)
        .order_by(Player.updated_at.desc())
        .limit(1)
    ).first()
    if latest is None:
        return None
    # SQLite returns naive datetimes even for timezone=True columns, while
    # utcnow() is timezone-aware -- subtracting the two raises. Assume UTC for a
    # naive value so the comparison is always valid.
    if latest.tzinfo is None:
        latest = latest.replace(tzinfo=timezone.utc)
    return (utcnow() - latest).total_seconds()


def has_weekly_projections(session: Session, league: League, week: int) -> bool:
    """Whether we hold any real per-week projections for this scoring period.

    The signal that a pool import is due for a *reason other than age*: when the
    week rolls over, last week's pool is minutes old but carries nothing for the
    new week, so every number on the Week screen silently becomes a season
    average. Cheap enough to check on a page load.
    """
    row = session.scalars(
        select(PlayerWeeklyProjection.id)
        .join(Player, Player.id == PlayerWeeklyProjection.player_id)
        .where(
            Player.season == league.season,
            Player.source == league.source,
            PlayerWeeklyProjection.week == int(week),
        )
        .limit(1)
    ).first()
    return row is not None


#: How old the player pool may be before a lineup should not be set from it.
#: Injury tags live here: a pool older than this can still say a man is fit who
#: was ruled out hours ago, and a lineup written from that is worse than none.
POOL_STALE_AFTER = 90 * 60


def pool_is_stale(session: Session, league: League) -> bool:
    """Whether the pool is too old to decide a lineup from.

    Age only, deliberately. A pool with no projections for this week is worth
    refreshing, but it is not dangerous: the week numbers fall back to season
    averages and say so. An OLD pool is dangerous, because injury tags do not
    announce that they are out of date -- they just keep saying a man is fit.
    ESPN does not always have next week's projections up the moment the last
    game ends, and Auto Mode must not stand down for three days waiting.
    """
    age = data_age_seconds(session, league)
    return age is None or age >= POOL_STALE_AFTER


def pool_is_current(session: Session, league: League, week: int) -> bool:
    """Whether the player pool is fresh enough, and holds THIS week's numbers.

    Two ways to be out of date, and both matter to a lineup. Age: injury tags
    are only as current as the last import. Week: a pool imported last Tuesday
    is young but carries nothing for the new scoring period, so every weekly
    projection silently becomes a season average.
    """
    age = data_age_seconds(session, league)
    if age is None or age >= POOL_STALE_AFTER:
        return False
    return has_weekly_projections(session, league, int(week))


def refresh_player_pool(
    session: Session, settings: Settings, *, week: int | None = None
) -> bool:
    """Re-import the player pool -- injury tags, this week's projections, results.

    `refresh_rosters` deliberately does NOT do this: it re-pulls teams only, so
    it is cheap enough to run on a page load. But teams carry slots, not injury
    tags, so anything that *decides* a lineup rather than displaying one needs
    this instead. Fails soft: a stale pool is still a pool, and the caller is
    expected to check `pool_is_current` and decide for itself.
    """
    from .board import clear_cache

    try:
        league = get_active_league(session, settings)
        if league is None:
            return False
        provider = build_provider(settings)
        import_players(session, league, provider, settings, week=week)
        # The schedule rides along: one request for the season, and without it
        # the cycle cannot tell which players have already kicked off.
        if not has_schedule(session, league.season, int(week or 1)):
            import_pro_schedule(session, league, provider, settings)
        session.commit()
        clear_cache()
        return True
    except Exception:      # noqa: BLE001 - freshness is best-effort; callers check
        session.rollback()
        log.warning("Player-pool refresh failed; the stored pool may be stale.")
        return False


def roster_age_seconds(league: League) -> float | None:
    """How long since we last pulled team rosters (and league settings) from ESPN.

    `imported_at` is stamped by every import, including the cheap teams-only
    refresh, so it is exactly "when did our roster slots last come from ESPN".
    """
    stamp = getattr(league, "imported_at", None)
    if stamp is None:
        return None
    if stamp.tzinfo is None:      # SQLite hands back naive datetimes; assume UTC.
        stamp = stamp.replace(tzinfo=timezone.utc)
    return (utcnow() - stamp).total_seconds()


#: Rosters are stale the moment anyone touches the ESPN app, and a slot move there
#: does not age the player pool -- so roster freshness gets its own, much shorter
#: clock than `data_age_seconds`. Short enough that a move made on ESPN shows up on
#: the next screen you open; long enough that browsing does not hammer ESPN.
ROSTER_STALE_AFTER = 90.0
#: Never re-pull more often than this per league, however many requests arrive.
ROSTER_REFRESH_MIN_INTERVAL = 60.0
_last_roster_refresh: dict[int, float] = {}


def maybe_refresh_rosters(
    session: Session, league: League, settings: Settings, *, force: bool = False
) -> bool:
    """Re-pull rosters from ESPN when ours are old enough to be wrong.

    This is what keeps the app honest about moves made *outside* it: start/sit in
    the ESPN app, an IR stash, a waiver that processed overnight. Without it our
    stored slots only refreshed as a side effect of the 90-minute player-pool
    sweep, so the app could show a lineup ESPN had already changed.

    Best-effort by design: any failure leaves the stored roster in place and the
    screen still renders.
    """
    try:
        if not (settings.espn_swid and settings.espn_s2):
            return False      # Demo or not connected -- nothing to pull.
        now = time.monotonic()
        if not force:
            if now - _last_roster_refresh.get(league.id, 0.0) < ROSTER_REFRESH_MIN_INTERVAL:
                return False
            age = roster_age_seconds(league)
            if age is not None and age < ROSTER_STALE_AFTER:
                return False
        _last_roster_refresh[league.id] = now
        return refresh_rosters(session, settings)
    except Exception:      # noqa: BLE001 - freshness must never break a screen
        log.warning("Skipping roster refresh (non-fatal).")
        return False


def refresh_rosters(session: Session, settings: Settings) -> bool:
    """Re-pull team rosters (with lineup slots) from ESPN before a write.

    A write we made -- or one the user made on ESPN directly -- leaves our stored
    roster slots stale, so a lineup diff computed against them proposes moves ESPN
    has already applied (refused as redundant), and a waiver diff can target a
    player already gone. Refreshing the teams (not the whole player pool, so it is
    cheap) means every write is computed against ESPN's real current roster.

    Also re-identifies which team is mine from these settings' SWID, so the same
    call serves the autonomous cycle: refreshing with one user's cookies points
    `is_mine` at that user's team. Fails soft -- a refresh error rolls back and
    returns False so the caller can fall back to the stored roster.
    """
    from .board import clear_cache

    try:
        import_league(
            session, build_provider(settings), settings,
            include_players=False, include_history=False,
        )
        clear_cache()
        return True
    except Exception:      # noqa: BLE001 - a stale-but-present roster still writes
        session.rollback()
        log.warning("Roster refresh before an ESPN write failed; using stored roster.")
        return False


# ---------------------------------------------------------------------------
# League import
# ---------------------------------------------------------------------------


def import_league(
    session: Session,
    provider: DataProvider | None = None,
    settings: Settings | None = None,
    include_players: bool = True,
    include_history: bool = True,
) -> League:
    settings = settings or get_settings()
    provider = provider or build_provider(settings)

    ensure_projection_sources(session)

    data = provider.league_settings()
    league = _upsert_league(session, data)
    session.flush()

    _upsert_teams(session, league, provider.teams(), settings)
    _upsert_scoring_rules(session, league, data.get("scoring_rules", []))

    if include_history:
        _upsert_draft_history(session, league, provider)

    if include_players:
        import_players(session, league, provider, settings)
        # One request for the whole season: opponents and kickoff times, which
        # is what tells the app who has already locked.
        import_pro_schedule(session, league, provider, settings)

    session.commit()
    log.info(
        "Imported league %s (%s) from %s",
        league.name,
        league.season,
        data.get("source", "unknown"),
    )
    return league


def _upsert_league(session: Session, data: dict) -> League:
    league = session.scalars(
        select(League).where(
            League.espn_league_id == data["espn_league_id"],
            League.season == data["season"],
        )
    ).first()
    if league is None:
        league = League(
            espn_league_id=data["espn_league_id"],
            season=data["season"],
        )
        session.add(league)

    league.name = data.get("name") or ""
    league.team_count = int(data.get("team_count") or 10)
    league.scoring_type = data.get("scoring_type") or ""
    league.is_ppr = bool(data.get("is_ppr"))
    league.ppr_value = float(data.get("ppr_value") or 0.0)
    league.roster_slots = data.get("roster_slots") or {}
    league.bench_slots = int(data.get("bench_slots") or 0)
    league.ir_slots = int(data.get("ir_slots") or 0)
    league.draft_type = (data.get("draft_type") or "SNAKE").upper()
    league.draft_order = data.get("draft_order") or []
    league.draft_completed = bool(data.get("draft_completed"))
    league.keeper_count = int(data.get("keeper_count") or 0)
    league.waiver_type = data.get("waiver_type") or ""
    league.uses_faab = bool(data.get("uses_faab"))
    league.acquisition_budget = int(data.get("acquisition_budget") or 0)
    league.waiver_process_days = data.get("waiver_process_days") or []
    league.regular_season_weeks = int(data.get("regular_season_weeks") or 14)
    league.playoff_team_count = int(data.get("playoff_team_count") or 6)
    league.playoff_matchup_length = int(data.get("playoff_matchup_length") or 1)
    league.playoff_seed_tie_rule = data.get("playoff_seed_tie_rule") or ""
    league.trade_deadline = int(data.get("trade_deadline") or 0)
    league.veto_votes_required = int(data.get("veto_votes_required") or 0)
    league.source = data.get("source") or "espn"
    league.imported_at = utcnow()

    raw = dict(data.get("raw_settings") or {})
    raw["all_slot_counts"] = data.get("all_slot_counts") or {}
    raw["draft_date"] = data.get("draft_date")
    raw["draft_time_per_selection"] = data.get("draft_time_per_selection")
    raw["waiver_hours"] = data.get("waiver_hours")
    raw["acquisition_limit"] = data.get("acquisition_limit")
    league.raw_settings = raw
    return league


def _upsert_teams(
    session: Session, league: League, teams: list[dict], settings: Settings
) -> None:
    existing = {team.espn_team_id: team for team in league.teams}
    seen: set[int] = set()

    for data in teams:
        team_id = int(data["espn_team_id"])
        seen.add(team_id)
        team = existing.get(team_id)
        if team is None:
            team = LeagueTeam(league_id=league.id, espn_team_id=team_id)
            session.add(team)
            league.teams.append(team)

        team.name = data.get("name") or f"Team {team_id}"
        team.abbrev = data.get("abbrev") or ""
        team.owners = data.get("owners") or []
        team.logo_url = data.get("logo_url") or ""
        team.division_name = data.get("division_name") or ""
        team.draft_slot = data.get("draft_slot")
        team.wins = int(data.get("wins") or 0)
        team.losses = int(data.get("losses") or 0)
        team.ties = int(data.get("ties") or 0)
        team.roster = data.get("roster") or []
        team.is_mine = _is_my_team(data, settings)

    for team_id, team in existing.items():
        if team_id not in seen:
            session.delete(team)

    _refresh_injury_tags(session, league, teams)

    # If config didn't identify a team, fall back to the configured draft slot.
    if not any(t.is_mine for t in league.teams) and settings.my_draft_slot:
        for team in league.teams:
            if team.draft_slot == settings.my_draft_slot:
                team.is_mine = True
                break


def import_pro_schedule(session: Session, league: League, provider=None, settings=None) -> int:
    """The NFL season: who plays whom, when, and whether the game locks lineups.

    One request for the whole year, so this is cheap enough to re-run whenever
    anything looks missing. Times are stored in UTC; ESPN sends milliseconds.

    Fails soft and returns 0. A missing schedule costs the app its lock
    awareness and its opponent labels, which is a worse app -- not a broken
    one -- and it must never take an import or a cycle down with it.
    """
    settings = settings or get_settings()
    provider = provider or build_provider(settings)
    fetch = getattr(provider, "pro_team_schedule", None)
    if fetch is None:      # the demo provider has no schedule to give
        return 0

    try:
        records = fetch()
    except Exception:      # noqa: BLE001 - see the docstring
        log.warning("Could not read the NFL schedule from ESPN; lock times unavailable.")
        return 0

    existing = {
        (row.season, row.week, row.pro_team_id): row
        for row in session.scalars(
            select(ProTeamGame).where(ProTeamGame.season == league.season)
        ).all()
    }
    now = utcnow()
    written = 0
    for record in records:
        key = (int(record["season"]), int(record["week"]), int(record["pro_team_id"]))
        row = existing.get(key)
        if row is None:
            row = ProTeamGame(season=key[0], week=key[1], pro_team_id=key[2])
            session.add(row)
            existing[key] = row
        kickoff_ms = record.get("kickoff_ms")
        row.pro_team = record.get("pro_team") or ""
        row.opponent_pro_team_id = int(record.get("opponent_pro_team_id") or 0)
        row.opponent = record.get("opponent") or ""
        row.at_home = bool(record.get("at_home", True))
        row.kickoff_at = (
            datetime.fromtimestamp(int(kickoff_ms) / 1000, tz=timezone.utc)
            if kickoff_ms else None
        )
        row.valid_for_locking = bool(record.get("valid_for_locking", True))
        row.start_time_tbd = bool(record.get("start_time_tbd", False))
        row.espn_game_id = int(record.get("espn_game_id") or 0)
        row.updated_at = now
        written += 1

    session.commit()
    log.info("Imported %s pro-team game rows for %s.", written, league.season)
    return written


def games_for_week(session: Session, season: int, week: int) -> dict[int, ProTeamGame]:
    """This week's game for every NFL team, keyed by ESPN's proTeamId."""
    rows = session.scalars(
        select(ProTeamGame).where(
            ProTeamGame.season == int(season), ProTeamGame.week == int(week)
        )
    ).all()
    return {row.pro_team_id: row for row in rows}


def has_schedule(session: Session, season: int, week: int) -> bool:
    """Whether we hold this week's schedule at all."""
    row = session.scalars(
        select(ProTeamGame.id).where(
            ProTeamGame.season == int(season), ProTeamGame.week == int(week)
        ).limit(1)
    ).first()
    return row is not None


def _refresh_injury_tags(session: Session, league: League, teams: list[dict]) -> None:
    """Carry the injury tags on ESPN's roster payload through to the player pool.

    Reported from real use: Tee Higgins was ruled inactive on a Sunday morning
    and the app still had him startable. The tags were not missing from ESPN --
    every roster entry it hands us carries `injuryStatus`, and we were reading
    it, storing it on the team blob, and then deciding lineups from the player
    pool's much older copy. The pool is only re-imported on its own slow clock.

    So the cheap teams-only refresh -- which runs on page loads and before every
    write -- now updates the tags too. It costs nothing: the data is already in
    the response we just parsed.

    `updated_at` is deliberately NOT touched. It is how pool staleness is
    measured, and a roster refresh does not bring new projections; stamping it
    here would make a stale pool look fresh and stop the real import happening.
    """
    tags: dict[int, str] = {}
    for data in teams:
        for entry in data.get("roster") or []:
            pid = entry.get("espn_player_id")
            status = (entry.get("injury_status") or "").strip()
            if pid is not None and status:
                tags[int(pid)] = status.upper()
    if not tags:
        return

    players = session.scalars(
        select(Player).where(
            Player.season == league.season,
            Player.source == league.source,
            Player.espn_player_id.in_(tags.keys()),
        )
    ).all()
    for player in players:
        status = tags[player.espn_player_id]
        if (player.injury_status or "").upper() == status:
            continue
        player.injury_status = status
        player.injured = status not in {"ACTIVE", "NORMAL"}


def _is_my_team(data: dict, settings: Settings) -> bool:
    """Which of these teams is yours.

    Explicit configuration wins, then the SWID cookie: ESPN's member ids are
    the same brace-wrapped GUID as SWID, so the team you own identifies itself
    with no setup at all. Falling back to the cookie matters because without it
    a fresh import leaves every season screen empty and the reason is invisible.
    """
    if settings.my_team_id is not None:
        return int(data["espn_team_id"]) == settings.my_team_id

    if settings.my_team_name:
        target = settings.my_team_name.strip().lower()
        if (data.get("name") or "").strip().lower() == target:
            return True
        if any(target == (owner or "").strip().lower() for owner in data.get("owners") or []):
            return True

    if settings.espn_swid:
        swid = settings.espn_swid.strip().upper()
        if swid in {str(owner_id).strip().upper() for owner_id in data.get("owner_ids") or []}:
            return True

    return False


def _upsert_scoring_rules(session: Session, league: League, rules: list[dict]) -> None:
    existing = {rule.stat_id: rule for rule in league.scoring_rules}
    seen: set[int] = set()
    for data in rules:
        stat_id = int(data["stat_id"])
        seen.add(stat_id)
        rule = existing.get(stat_id)
        if rule is None:
            rule = ScoringRule(league_id=league.id, stat_id=stat_id)
            session.add(rule)
            league.scoring_rules.append(rule)
        rule.abbrev = data.get("abbrev") or ""
        rule.label = data.get("label") or ""
        rule.points = float(data.get("points") or 0.0)
        rule.points_overrides = data.get("points_overrides") or {}

    for stat_id, rule in existing.items():
        if stat_id not in seen:
            session.delete(rule)


def _upsert_draft_history(session: Session, league: League, provider: DataProvider) -> None:
    """This season's draft (if it happened) plus recent prior seasons."""
    by_season: dict[int, list[dict]] = {}

    current = provider.draft_results()
    if current:
        by_season[league.season] = current
    try:
        by_season.update(provider.previous_draft_results())
    except Exception as exc:  # pragma: no cover - best effort
        log.info("Skipping draft history: %s", exc)

    if not by_season:
        return

    for season, picks in by_season.items():
        session.query(HistoricalDraftPick).filter(
            HistoricalDraftPick.league_id == league.id,
            HistoricalDraftPick.season == season,
        ).delete(synchronize_session=False)
        for pick in picks:
            session.add(
                HistoricalDraftPick(
                    league_id=league.id,
                    season=season,
                    overall_pick=int(pick.get("overall_pick") or 0),
                    round_num=int(pick.get("round_num") or 0),
                    round_pick=int(pick.get("round_pick") or 0),
                    espn_team_id=pick.get("espn_team_id"),
                    team_name=pick.get("team_name") or "",
                    espn_player_id=pick.get("espn_player_id"),
                    player_name=pick.get("player_name") or "",
                    bid_amount=int(pick.get("bid_amount") or 0),
                    keeper=bool(pick.get("keeper")),
                )
            )


# ---------------------------------------------------------------------------
# Player import
# ---------------------------------------------------------------------------


def import_players(
    session: Session,
    league: League,
    provider: DataProvider | None = None,
    settings: Settings | None = None,
    week: int | None = None,
) -> int:
    """Refresh the player pool and its projections. Returns players imported.

    `week` is what makes the in-season screens work. ESPN only puts a scoring
    period's projected splits in the payload when you ask for that period, so a
    pool imported without one carries the season total and nothing else -- and
    every weekly number falls back to "season total spread evenly", which is the
    same figure every week. Reported from real use as "14 of 15 players have no
    published week-2 projection" in the middle of week 2. Defaults to the
    provider's current week.
    """
    settings = settings or get_settings()
    provider = provider or build_provider(settings)
    source_key = getattr(provider, "source", "espn")

    ensure_projection_sources(session)

    if week is None:
        try:
            week = max(int(provider.current_week), 1)
        except Exception:      # noqa: BLE001 - a bad week must not block the import
            week = None
    records = provider.player_pool(
        limit=settings.player_pool_size, ppr=league.is_ppr, week=week
    )
    _merge_recent_weeks(records, provider, settings, league, week)
    if not records:
        raise ImportError_("The provider returned an empty player pool.")

    existing = {
        player.espn_player_id: player
        for player in session.scalars(
            select(Player).where(Player.season == league.season)
        ).all()
    }
    projections = {
        (proj.player_id, proj.source_key): proj
        for proj in session.scalars(select(PlayerProjection)).all()
    }
    weekly = {
        (row.player_id, row.source_key, row.week): row
        for row in session.scalars(select(PlayerWeeklyProjection)).all()
    }
    actuals = {
        row.player_id: row for row in session.scalars(select(PlayerActuals)).all()
    }

    now = datetime.now(timezone.utc)
    imported = 0

    for record in records:
        player = existing.get(record.espn_player_id)
        if player is None:
            player = Player(
                season=league.season,
                espn_player_id=record.espn_player_id,
                name=record.name,
                position=record.position,
                source=source_key,
            )
            session.add(player)
            existing[record.espn_player_id] = player

        player.name = record.name
        player.position = record.position
        player.pro_team = record.pro_team
        player.eligible_slots = record.eligible_slots
        player.bye_week = record.bye_week
        player.projected_games = record.projected_games
        player.injury_status = record.injury_status
        player.injured = record.injured
        player.percent_owned = record.percent_owned
        player.percent_started = record.percent_started
        player.adp = record.adp
        player.espn_rank = record.espn_rank
        player.espn_position_rank = record.espn_position_rank
        player.espn_projected_points = record.espn_projected_points
        player.rookie = record.rookie
        player.availability = record.availability or player.availability
        player.on_team_id = record.on_team_id
        player.source = source_key
        player.updated_at = now

        if player.id is None:
            session.flush()  # need the surrogate key for the projection row

        projection = projections.get((player.id, source_key))
        if projection is None:
            projection = PlayerProjection(player_id=player.id, source_key=source_key)
            session.add(projection)
            projections[(player.id, source_key)] = projection
        projection.raw_stats = record.raw_stats
        projection.source_points = record.espn_projected_points
        projection.projected_games = record.projected_games
        projection.updated_at = now

        _store_weekly(session, weekly, player, source_key, record, now)
        _store_actuals(session, actuals, player, record, now)

        imported += 1

    _assign_position_adp(session, league.season)
    session.commit()
    log.info("Imported %s players for season %s", imported, league.season)
    return imported


def _merge_recent_weeks(records, provider, settings, league, week) -> None:
    """Pull the previous couple of weeks so "lately" is more than one game.

    ESPN returns weekly splits only for the scoring period you ask for, so a
    single import gives exactly one week of results -- and "his last three games"
    collapses to "his last game". That was live: a receiver whose last three read
    17.9, 17.5 and 14.8 was reported as "14.8 lately", and the median that is
    supposed to stop one outlier defining a player never had three numbers to
    take a median of.

    Each extra week is one more request, so this fetches only as many as the
    recent window actually uses, and a failure is survivable: fewer weeks means
    a shorter window, not a broken import.
    """
    from ..engine.form import RECENT_GAMES

    if not week or week <= 1 or not records:
        return
    by_id = {r.espn_player_id: r for r in records}
    # Reach back further than the window is wide. Calendar weeks are not games:
    # the current week has not been played, and a bye eats another. Asking for
    # exactly three weeks gave the 49ers two games and the Bengals -- on their
    # bye -- one, and "lately" then meant a single afternoon again. Two weeks of
    # slack covers a bye plus the week in progress.
    for past in range(week - 1, max(week - (RECENT_GAMES + 2), 0), -1):
        try:
            earlier = provider.player_pool(
                limit=settings.player_pool_size, ppr=league.is_ppr, week=past
            )
        except Exception:      # noqa: BLE001 - a short window beats no import
            log.warning("Could not load week %s for recent form.", past)
            continue
        for record in earlier:
            target = by_id.get(record.espn_player_id)
            if target is None:
                continue
            target.weekly_actual_points.update(record.weekly_actual_points or {})
            target.weekly_actual_stats.update(record.weekly_actual_stats or {})
            # The projection for that week is worth keeping too: it is what the
            # Week screen shows when you look back at a week already played.
            target.weekly_points.update(record.weekly_points or {})
            target.weekly_stats.update(record.weekly_stats or {})


def _store_actuals(session: Session, actuals: dict, player: Player, record, now: datetime) -> None:
    """Upsert what this player has actually done, season and lately.

    The recent window is aggregated here rather than stored week by week: the
    rating only ever asks how he has looked lately, and one row per player keeps
    the read cheap on a hot path.
    """
    from ..engine.form import RECENT_GAMES

    weekly_points = record.weekly_actual_points or {}
    weekly_stats = record.weekly_actual_stats or {}
    played = sorted(weekly_points)

    recent_weeks = played[-RECENT_GAMES:]
    recent_stats: dict[str, float] = {}
    for week in recent_weeks:
        for stat, value in (weekly_stats.get(week) or {}).items():
            recent_stats[stat] = recent_stats.get(stat, 0.0) + float(value or 0)

    row = actuals.get(player.id)
    if row is None:
        # The caller usually preloads every row, but not always -- look before
        # inserting rather than trusting the cache and hitting the unique index.
        row = session.scalars(
            select(PlayerActuals).where(PlayerActuals.player_id == player.id)
        ).first()
    if row is None:
        if not (record.games_played or weekly_points):
            # Nothing has happened yet. No row rather than a row full of zeroes:
            # "we have no evidence" is exactly what a missing row means to the
            # rating, and a preseason pool would otherwise carry 600 empty ones.
            return
        row = PlayerActuals(player_id=player.id)
        session.add(row)
    actuals[player.id] = row

    row.games_played = float(record.games_played or len(played))
    row.raw_stats = record.actual_stats or {}
    row.source_points = float(record.actual_points or 0.0)
    row.recent_games = float(len(recent_weeks))
    row.recent_raw_stats = recent_stats
    row.recent_source_points = round(
        sum(float(weekly_points.get(week) or 0.0) for week in recent_weeks), 2
    )
    row.recent_weeks = [
        {
            "week": week,
            "points": float(weekly_points.get(week) or 0.0),
            "stats": weekly_stats.get(week) or {},
        }
        for week in recent_weeks
    ]
    row.last_week = played[-1] if played else 0
    row.updated_at = now


def _store_weekly(
    session: Session,
    weekly: dict,
    player: Player,
    source_key: str,
    record,
    now: datetime,
) -> None:
    """Upsert this player's per-week projections."""
    for week, stats in (record.weekly_stats or {}).items():
        key = (player.id, source_key, int(week))
        row = weekly.get(key)
        if row is None:
            row = PlayerWeeklyProjection(
                player_id=player.id, source_key=source_key, week=int(week)
            )
            session.add(row)
            weekly[key] = row
        row.raw_stats = stats
        row.source_points = (record.weekly_points or {}).get(week)
        row.updated_at = now


def import_free_agents(
    session: Session,
    league: League,
    provider: DataProvider | None = None,
    settings: Settings | None = None,
    week: int | None = None,
    limit: int = 300,
) -> int:
    """Refresh the waiver wire.

    Free agents move constantly in-season, so this is a separate, cheaper call
    than a full player import.
    """
    settings = settings or get_settings()
    provider = provider or build_provider(settings)
    source_key = getattr(provider, "source", "espn")
    week = week or provider.current_week

    records = provider.player_pool(
        limit=limit, ppr=league.is_ppr, week=week, free_agents_only=True
    )
    if not records:
        return 0

    existing = {
        p.espn_player_id: p
        for p in session.scalars(select(Player).where(Player.season == league.season)).all()
    }
    projections = {
        (proj.player_id, proj.source_key): proj
        for proj in session.scalars(select(PlayerProjection)).all()
    }
    weekly = {
        (row.player_id, row.source_key, row.week): row
        for row in session.scalars(select(PlayerWeeklyProjection)).all()
    }

    now = datetime.now(timezone.utc)
    for record in records:
        player = existing.get(record.espn_player_id)
        if player is None:
            player = Player(
                season=league.season,
                espn_player_id=record.espn_player_id,
                name=record.name,
                position=record.position,
                source=source_key,
            )
            session.add(player)
            existing[record.espn_player_id] = player
            session.flush()

        player.name = record.name
        player.position = record.position
        player.pro_team = record.pro_team
        player.eligible_slots = record.eligible_slots
        player.bye_week = record.bye_week
        player.injury_status = record.injury_status
        player.injured = record.injured
        player.percent_owned = record.percent_owned
        player.percent_started = record.percent_started
        player.availability = record.availability or "FREEAGENT"
        player.source = source_key
        player.on_team_id = record.on_team_id
        player.updated_at = now

        if record.raw_stats:
            projection = projections.get((player.id, source_key))
            if projection is None:
                projection = PlayerProjection(player_id=player.id, source_key=source_key)
                session.add(projection)
                projections[(player.id, source_key)] = projection
            projection.raw_stats = record.raw_stats
            projection.source_points = record.espn_projected_points
            projection.updated_at = now

        _store_weekly(session, weekly, player, source_key, record, now)

    session.commit()
    log.info("Refreshed %s free agents for week %s", len(records), week)
    return len(records)


def _assign_position_adp(session: Session, season: int) -> None:
    """Rank ADP within each position (WR14, RB7, ...)."""
    players = session.scalars(select(Player).where(Player.season == season)).all()
    by_position: dict[str, list[Player]] = {}
    for player in players:
        by_position.setdefault(player.position, []).append(player)
    for group in by_position.values():
        ranked = sorted(group, key=lambda p: (p.adp is None, p.adp or 9999, p.name))
        for idx, player in enumerate(ranked, start=1):
            player.position_adp = float(idx)
