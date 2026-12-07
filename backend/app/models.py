"""Persistence layer.

Everything imported from ESPN lands here so the app keeps working (and stays
fast) when ESPN is slow, rate-limiting, or simply unreachable mid-draft.
"""

from __future__ import annotations

from datetime import datetime, timezone

from sqlalchemy import (
    Boolean,
    DateTime,
    Float,
    ForeignKey,
    Integer,
    JSON,
    String,
    UniqueConstraint,
)
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, relationship


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


class Base(DeclarativeBase):
    pass


# ---------------------------------------------------------------------------
# Phase 1 -- league import
# ---------------------------------------------------------------------------


class AppConfig(Base):
    """Runtime configuration set through the UI, overlaid on the environment.

    Exists so the app can be pointed at a league without editing a file --
    which matters when you're running it somewhere you only have a browser
    (a Codespace, a phone). Values here take precedence over `.env`.

    ESPN cookies stored here are exactly as sensitive as the ones in `.env`:
    they live in your local SQLite file and are never returned by the API.
    """

    __tablename__ = "app_config"

    key: Mapped[str] = mapped_column(String(60), primary_key=True)
    value: Mapped[str] = mapped_column(String(2000), default="")
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow, onupdate=utcnow
    )


class League(Base):
    """One row per (league_id, season). Everything else hangs off this."""

    __tablename__ = "leagues"
    __table_args__ = (UniqueConstraint("espn_league_id", "season", name="uq_league_season"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    espn_league_id: Mapped[int] = mapped_column(Integer, index=True)
    season: Mapped[int] = mapped_column(Integer, index=True)

    name: Mapped[str] = mapped_column(String(200), default="")
    team_count: Mapped[int] = mapped_column(Integer, default=10)

    # Scoring
    scoring_type: Mapped[str] = mapped_column(String(50), default="")
    is_ppr: Mapped[bool] = mapped_column(Boolean, default=False)
    ppr_value: Mapped[float] = mapped_column(Float, default=0.0)

    # Roster
    roster_slots: Mapped[dict] = mapped_column(JSON, default=dict)  # {"QB": 1, "RB": 2, ...}
    bench_slots: Mapped[int] = mapped_column(Integer, default=6)
    ir_slots: Mapped[int] = mapped_column(Integer, default=1)

    # Draft
    draft_type: Mapped[str] = mapped_column(String(50), default="SNAKE")
    draft_order: Mapped[list] = mapped_column(JSON, default=list)  # [team_id, ...] by slot
    draft_completed: Mapped[bool] = mapped_column(Boolean, default=False)
    keeper_count: Mapped[int] = mapped_column(Integer, default=0)

    # Waivers / acquisitions
    waiver_type: Mapped[str] = mapped_column(String(50), default="")
    uses_faab: Mapped[bool] = mapped_column(Boolean, default=False)
    acquisition_budget: Mapped[int] = mapped_column(Integer, default=0)
    waiver_process_days: Mapped[list] = mapped_column(JSON, default=list)

    # Playoffs / schedule
    regular_season_weeks: Mapped[int] = mapped_column(Integer, default=14)
    playoff_team_count: Mapped[int] = mapped_column(Integer, default=6)
    playoff_matchup_length: Mapped[int] = mapped_column(Integer, default=1)
    playoff_seed_tie_rule: Mapped[str] = mapped_column(String(60), default="")

    trade_deadline: Mapped[int] = mapped_column(Integer, default=0)
    veto_votes_required: Mapped[int] = mapped_column(Integer, default=0)

    # Provenance
    source: Mapped[str] = mapped_column(String(20), default="espn")  # espn | demo
    imported_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    raw_settings: Mapped[dict] = mapped_column(JSON, default=dict)

    teams: Mapped[list["LeagueTeam"]] = relationship(
        back_populates="league", cascade="all, delete-orphan", order_by="LeagueTeam.espn_team_id"
    )
    scoring_rules: Mapped[list["ScoringRule"]] = relationship(
        back_populates="league", cascade="all, delete-orphan", order_by="ScoringRule.stat_id"
    )
    draft_picks: Mapped[list["HistoricalDraftPick"]] = relationship(
        back_populates="league",
        cascade="all, delete-orphan",
        order_by="HistoricalDraftPick.overall_pick",
    )


class LeagueTeam(Base):
    __tablename__ = "league_teams"
    __table_args__ = (UniqueConstraint("league_id", "espn_team_id", name="uq_team_per_league"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    league_id: Mapped[int] = mapped_column(ForeignKey("leagues.id", ondelete="CASCADE"), index=True)

    espn_team_id: Mapped[int] = mapped_column(Integer)
    name: Mapped[str] = mapped_column(String(200), default="")
    abbrev: Mapped[str] = mapped_column(String(20), default="")
    owners: Mapped[list] = mapped_column(JSON, default=list)  # ["First Last", ...]
    logo_url: Mapped[str] = mapped_column(String(500), default="")
    division_name: Mapped[str] = mapped_column(String(100), default="")

    draft_slot: Mapped[int | None] = mapped_column(Integer, nullable=True)
    is_mine: Mapped[bool] = mapped_column(Boolean, default=False)

    wins: Mapped[int] = mapped_column(Integer, default=0)
    losses: Mapped[int] = mapped_column(Integer, default=0)
    ties: Mapped[int] = mapped_column(Integer, default=0)

    # Current roster as [{"espn_player_id": .., "name": .., "position": .., "slot": ..}]
    roster: Mapped[list] = mapped_column(JSON, default=list)

    league: Mapped[League] = relationship(back_populates="teams")


class ScoringRule(Base):
    """One ESPN scoring item -- the exact rules our projections are scored with."""

    __tablename__ = "scoring_rules"
    __table_args__ = (UniqueConstraint("league_id", "stat_id", name="uq_scoring_stat"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    league_id: Mapped[int] = mapped_column(ForeignKey("leagues.id", ondelete="CASCADE"), index=True)

    stat_id: Mapped[int] = mapped_column(Integer)
    abbrev: Mapped[str] = mapped_column(String(30), default="")
    label: Mapped[str] = mapped_column(String(120), default="")
    points: Mapped[float] = mapped_column(Float, default=0.0)
    # ESPN per-position point overrides, keyed by position/slot id as a string.
    points_overrides: Mapped[dict] = mapped_column(JSON, default=dict)

    league: Mapped[League] = relationship(back_populates="scoring_rules")


class HistoricalDraftPick(Base):
    """A pick from a completed ESPN draft (this season's, or a previous one)."""

    __tablename__ = "historical_draft_picks"

    id: Mapped[int] = mapped_column(primary_key=True)
    league_id: Mapped[int] = mapped_column(ForeignKey("leagues.id", ondelete="CASCADE"), index=True)
    season: Mapped[int] = mapped_column(Integer, index=True)

    overall_pick: Mapped[int] = mapped_column(Integer)
    round_num: Mapped[int] = mapped_column(Integer)
    round_pick: Mapped[int] = mapped_column(Integer)
    espn_team_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    team_name: Mapped[str] = mapped_column(String(200), default="")
    espn_player_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    player_name: Mapped[str] = mapped_column(String(200), default="")
    bid_amount: Mapped[int] = mapped_column(Integer, default=0)
    keeper: Mapped[bool] = mapped_column(Boolean, default=False)

    league: Mapped[League] = relationship(back_populates="draft_picks")


# ---------------------------------------------------------------------------
# Phase 2 -- player database
# ---------------------------------------------------------------------------


class Player(Base):
    """Season-scoped player record. Projection numbers live in PlayerProjection."""

    __tablename__ = "players"
    __table_args__ = (UniqueConstraint("season", "espn_player_id", name="uq_player_season"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    season: Mapped[int] = mapped_column(Integer, index=True)
    espn_player_id: Mapped[int] = mapped_column(Integer, index=True)

    #: Which provider supplied this player -- "espn" or "demo".
    #:
    #: The pool is keyed by (season, espn_player_id) and NOT by league, which is
    #: deliberate: two real leagues in the same season share one set of players
    #: and each scores the same raw stats under its own rules. Synthetic demo
    #: players landed in that same table, so a single demo import put 330 fake
    #: players into every real league's rankings -- inflating the top of each
    #: position, moving replacement level, and offering free agents who do not
    #: exist. Rankings are built per source so that cannot happen.
    source: Mapped[str] = mapped_column(String(20), default="espn", index=True)

    name: Mapped[str] = mapped_column(String(200), index=True)
    position: Mapped[str] = mapped_column(String(10), index=True)  # QB/RB/WR/TE/K/DST
    pro_team: Mapped[str] = mapped_column(String(10), default="FA")
    eligible_slots: Mapped[list] = mapped_column(JSON, default=list)

    bye_week: Mapped[int | None] = mapped_column(Integer, nullable=True)
    projected_games: Mapped[float] = mapped_column(Float, default=17.0)

    injury_status: Mapped[str] = mapped_column(String(40), default="ACTIVE")
    injured: Mapped[bool] = mapped_column(Boolean, default=False)

    percent_owned: Mapped[float] = mapped_column(Float, default=0.0)
    percent_started: Mapped[float] = mapped_column(Float, default=0.0)

    # Market
    adp: Mapped[float | None] = mapped_column(Float, nullable=True)
    position_adp: Mapped[float | None] = mapped_column(Float, nullable=True)
    espn_rank: Mapped[int | None] = mapped_column(Integer, nullable=True)
    espn_position_rank: Mapped[int | None] = mapped_column(Integer, nullable=True)
    # ESPN's own applied projection, already scored under this league's rules.
    espn_projected_points: Mapped[float] = mapped_column(Float, default=0.0)

    rookie: Mapped[bool] = mapped_column(Boolean, default=False)

    #: ESPN roster status: FREEAGENT / WAIVERS / ONTEAM. Drives the waiver wire.
    availability: Mapped[str] = mapped_column(String(20), default="", index=True)
    on_team_id: Mapped[int | None] = mapped_column(Integer, nullable=True)

    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)

    projections: Mapped[list["PlayerProjection"]] = relationship(
        back_populates="player", cascade="all, delete-orphan"
    )
    actuals: Mapped["PlayerActuals | None"] = relationship(
        back_populates="player", cascade="all, delete-orphan", uselist=False,
    )
    weekly_projections: Mapped[list["PlayerWeeklyProjection"]] = relationship(
        back_populates="player", cascade="all, delete-orphan"
    )


class ProjectionSource(Base):
    """Registry of projection providers.

    Phase 2 ships with `espn`; adding FantasyPros/Sleeper/a CSV import later is
    a matter of inserting a row here and writing an adapter that emits
    PlayerProjection rows.  Weights let you blend several sources.
    """

    __tablename__ = "projection_sources"

    id: Mapped[int] = mapped_column(primary_key=True)
    key: Mapped[str] = mapped_column(String(50), unique=True)
    label: Mapped[str] = mapped_column(String(120), default="")
    weight: Mapped[float] = mapped_column(Float, default=1.0)
    enabled: Mapped[bool] = mapped_column(Boolean, default=True)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class PlayerWeeklyProjection(Base):
    """Per-week raw stat projection.

    Weekly numbers are what every in-season decision runs on -- a season total
    can't tell you who to start when one of them is on bye. ESPN ships these in
    the same payload as the season projection (they're just a different stat
    split), so this costs no extra requests.

    Stored raw, like the season projection, so it can be re-scored under any
    league's rules.
    """

    __tablename__ = "player_weekly_projections"
    __table_args__ = (
        UniqueConstraint("player_id", "source_key", "week", name="uq_weekly_projection"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    player_id: Mapped[int] = mapped_column(ForeignKey("players.id", ondelete="CASCADE"), index=True)
    source_key: Mapped[str] = mapped_column(String(50), index=True)
    week: Mapped[int] = mapped_column(Integer, index=True)

    raw_stats: Mapped[dict] = mapped_column(JSON, default=dict)
    source_points: Mapped[float | None] = mapped_column(Float, nullable=True)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)

    player: Mapped["Player"] = relationship(back_populates="weekly_projections")


class PlayerActuals(Base):
    """What a player has actually done this season. Results, not projections.

    Everything else about a player in this schema is somebody's forecast. This
    is the record: the season stat line, how many games it took, and the same
    for his most recent games so that recent form can be told apart from
    September. Stored raw, like the projections, so it can be re-scored under any
    league's rules rather than frozen at one league's scoring.

    The recent window is aggregated at import time rather than kept week by week:
    the blend only ever asks "how has he looked lately", and one row per player
    keeps the read on the hot path cheap.
    """

    __tablename__ = "player_actuals"

    id: Mapped[int] = mapped_column(primary_key=True)
    player_id: Mapped[int] = mapped_column(
        ForeignKey("players.id", ondelete="CASCADE"), unique=True, index=True
    )
    #: Games with a stat line this season -- the size of the evidence.
    games_played: Mapped[float] = mapped_column(Float, default=0.0)
    #: Season-to-date stat line, and ESPN's own applied total as a fallback.
    raw_stats: Mapped[dict] = mapped_column(JSON, default=dict)
    source_points: Mapped[float] = mapped_column(Float, default=0.0)
    #: The most recent games (see engine.form.RECENT_GAMES), aggregated.
    recent_games: Mapped[float] = mapped_column(Float, default=0.0)
    recent_raw_stats: Mapped[dict] = mapped_column(JSON, default=dict)
    recent_source_points: Mapped[float] = mapped_column(Float, default=0.0)
    #: Each recent game on its own: [{"week": 6, "points": 29.0, "stats": {...}}].
    #: Kept separate from the aggregate because one outlier must not be allowed
    #: to define "lately" -- the rating takes the median of these, not the mean.
    recent_weeks: Mapped[list] = mapped_column(JSON, default=list)
    #: The latest week he has a line for, so staleness is visible.
    last_week: Mapped[int] = mapped_column(Integer, default=0)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)

    player: Mapped["Player"] = relationship(back_populates="actuals")


class PlayerProjection(Base):
    """Raw season stat line from one source, for one player.

    We store the *raw stat totals* (passing yards, receptions, ...) rather than
    a pre-computed point total so the same projection can be re-scored under
    any league's rules.  That is what makes the rankings league-specific.
    """

    __tablename__ = "player_projections"
    __table_args__ = (UniqueConstraint("player_id", "source_key", name="uq_projection_source"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    player_id: Mapped[int] = mapped_column(ForeignKey("players.id", ondelete="CASCADE"), index=True)
    source_key: Mapped[str] = mapped_column(String(50), index=True)

    # {stat_id (as str): value}
    raw_stats: Mapped[dict] = mapped_column(JSON, default=dict)
    # Source's own point total, if it published one (used as a fallback).
    source_points: Mapped[float | None] = mapped_column(Float, nullable=True)
    projected_games: Mapped[float | None] = mapped_column(Float, nullable=True)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)

    player: Mapped[Player] = relationship(back_populates="projections")


# ---------------------------------------------------------------------------
# Phase 5 -- live draft state
# ---------------------------------------------------------------------------


class DraftSession(Base):
    """A live (or mock) draft we are tracking."""

    __tablename__ = "draft_sessions"

    id: Mapped[int] = mapped_column(primary_key=True)
    league_id: Mapped[int] = mapped_column(ForeignKey("leagues.id", ondelete="CASCADE"), index=True)

    name: Mapped[str] = mapped_column(String(120), default="Live Draft")
    is_active: Mapped[bool] = mapped_column(Boolean, default=True)

    my_draft_slot: Mapped[int] = mapped_column(Integer, default=1)
    team_count: Mapped[int] = mapped_column(Integer, default=10)
    rounds: Mapped[int] = mapped_column(Integer, default=16)
    draft_type: Mapped[str] = mapped_column(String(20), default="SNAKE")

    espn_sync_enabled: Mapped[bool] = mapped_column(Boolean, default=False)
    last_synced_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )

    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow, onupdate=utcnow
    )

    picks: Mapped[list["DraftPick"]] = relationship(
        back_populates="session", cascade="all, delete-orphan", order_by="DraftPick.overall_pick"
    )


class DraftPick(Base):
    __tablename__ = "draft_picks"
    __table_args__ = (UniqueConstraint("session_id", "overall_pick", name="uq_pick_per_session"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    session_id: Mapped[int] = mapped_column(
        ForeignKey("draft_sessions.id", ondelete="CASCADE"), index=True
    )

    overall_pick: Mapped[int] = mapped_column(Integer)
    round_num: Mapped[int] = mapped_column(Integer)
    round_pick: Mapped[int] = mapped_column(Integer)
    draft_slot: Mapped[int] = mapped_column(Integer)  # which slot made the pick

    espn_player_id: Mapped[int] = mapped_column(Integer, index=True)
    player_name: Mapped[str] = mapped_column(String(200), default="")
    position: Mapped[str] = mapped_column(String(10), default="")
    pro_team: Mapped[str] = mapped_column(String(10), default="")

    is_mine: Mapped[bool] = mapped_column(Boolean, default=False)
    source: Mapped[str] = mapped_column(String(20), default="manual")  # manual | espn
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)

    session: Mapped[DraftSession] = relationship(back_populates="picks")


# ---------------------------------------------------------------------------
# Accounts
# ---------------------------------------------------------------------------


class User(Base):
    """Someone who can log in.

    Invite-only: there is no public registration path anywhere in the app.
    Accounts are created by the owner, which is the whole access model for now.
    """

    __tablename__ = "users"

    id: Mapped[int] = mapped_column(primary_key=True)
    username: Mapped[str] = mapped_column(String(120), unique=True, index=True)
    display_name: Mapped[str] = mapped_column(String(160), default="")
    #: scrypt, salted per user. Stored as "scrypt$<salt_hex>$<hash_hex>".
    password_hash: Mapped[str] = mapped_column(String(400), default="")
    role: Mapped[str] = mapped_column(String(20), default="owner")  # owner|partner|client
    enabled: Mapped[bool] = mapped_column(Boolean, default=True)
    #: Owner-granted capability to send trade proposals to ESPN (a real write to
    #: someone's league). Off by default and never self-serve -- only the owner
    #: grants it, per account, in the admin screen. NULL reads as False.
    can_send_trades: Mapped[bool | None] = mapped_column(Boolean, nullable=True, default=False)
    #: Owner-granted capability to use Auto Mode (autonomous team management). Off
    #: by default, granted per account by the owner. NULL reads as False. Auto
    #: Mode also requires the install-wide switch and the user's own opt-in.
    can_auto_mode: Mapped[bool | None] = mapped_column(Boolean, nullable=True, default=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    last_login_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )


class AuthSession(Base):
    """A logged-in browser.

    Server-side rather than a self-contained token so access can be revoked
    the moment an account is switched off, instead of waiting for expiry.
    """

    __tablename__ = "auth_sessions"

    id: Mapped[int] = mapped_column(primary_key=True)
    token_hash: Mapped[str] = mapped_column(String(128), unique=True, index=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), index=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    user_agent: Mapped[str] = mapped_column(String(300), default="")


class BetaRequest(Base):
    """Someone asking for access from the landing page."""

    __tablename__ = "beta_requests"

    id: Mapped[int] = mapped_column(primary_key=True)
    email: Mapped[str] = mapped_column(String(250), index=True)
    name: Mapped[str] = mapped_column(String(160), default="")
    note: Mapped[str] = mapped_column(String(1000), default="")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    handled: Mapped[bool] = mapped_column(Boolean, default=False)


class TradeSendLog(Base):
    """One attempt to send a trade proposal to ESPN -- the audit trail.

    Deliberately records *what was attempted and how it went*, never *how it was
    authenticated*: no SWID, no espn_s2, no cookies, no tokens. The `fingerprint`
    identifies an identical proposal so a duplicate send can be refused, and the
    outcome/status make every attempt (allowed, blocked, duplicate, rejected)
    reconstructable after the fact.
    """

    __tablename__ = "trade_send_log"

    id: Mapped[int] = mapped_column(primary_key=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow, index=True
    )
    user_id: Mapped[int | None] = mapped_column(
        ForeignKey("users.id", ondelete="SET NULL"), nullable=True, index=True
    )
    username: Mapped[str] = mapped_column(String(120), default="")
    espn_league_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    season: Mapped[int | None] = mapped_column(Integer, nullable=True)
    my_team_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    their_team_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    give_ids: Mapped[list] = mapped_column(JSON, default=list)
    receive_ids: Mapped[list] = mapped_column(JSON, default=list)
    #: Stable hash of (season, league, teams, sorted player ids) -- for dup checks.
    fingerprint: Mapped[str] = mapped_column(String(64), default="", index=True)
    #: sent | duplicate | blocked | disabled | rejected | error
    outcome: Mapped[str] = mapped_column(String(20), default="")
    ok: Mapped[bool] = mapped_column(Boolean, default=False)
    status_code: Mapped[int] = mapped_column(Integer, default=0)
    #: Short, already-redacted note. Never contains credentials.
    detail: Mapped[str] = mapped_column(String(500), default="")


class WaiverClaimLog(Base):
    """One attempt to add/drop or place a waiver claim on ESPN -- the audit trail.

    Same shape and rules as the trade log: records *what was attempted and how it
    went*, never *how it was authenticated* (no SWID, no espn_s2, no cookies). The
    `fingerprint` identifies an identical claim so a duplicate can be refused.
    """

    __tablename__ = "waiver_claim_log"

    id: Mapped[int] = mapped_column(primary_key=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow, index=True
    )
    user_id: Mapped[int | None] = mapped_column(
        ForeignKey("users.id", ondelete="SET NULL"), nullable=True, index=True
    )
    username: Mapped[str] = mapped_column(String(120), default="")
    espn_league_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    season: Mapped[int | None] = mapped_column(Integer, nullable=True)
    my_team_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    #: FREEAGENT | WAIVER
    kind: Mapped[str] = mapped_column(String(16), default="")
    add_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    drop_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    bid: Mapped[int] = mapped_column(Integer, default=0)
    #: Stable hash of (season, league, team, add, drop) -- for dup checks.
    fingerprint: Mapped[str] = mapped_column(String(64), default="", index=True)
    #: submitted | duplicate | blocked | disabled | rejected | error
    outcome: Mapped[str] = mapped_column(String(20), default="")
    ok: Mapped[bool] = mapped_column(Boolean, default=False)
    status_code: Mapped[int] = mapped_column(Integer, default=0)
    #: Short, already-redacted note. Never contains credentials.
    detail: Mapped[str] = mapped_column(String(500), default="")


class AutoModeRun(Base):
    """One Auto Mode planning cycle or action -- the activity log.

    Records what Auto Mode decided and whether it executed, planned, or was held.
    Like the trade log it carries no credentials -- only the decision and outcome
    so the user can see exactly what their team's autopilot did (or would do).
    """

    __tablename__ = "auto_mode_run"

    id: Mapped[int] = mapped_column(primary_key=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow, index=True
    )
    user_id: Mapped[int | None] = mapped_column(
        ForeignKey("users.id", ondelete="SET NULL"), nullable=True, index=True
    )
    username: Mapped[str] = mapped_column(String(120), default="")
    #: lineup | waivers | trades | cycle
    tier: Mapped[str] = mapped_column(String(20), default="")
    #: planned | would_execute | held_pending_capture | executed | error | skipped
    status: Mapped[str] = mapped_column(String(24), default="")
    #: Human-readable summary of the decision, already redacted.
    summary: Mapped[str] = mapped_column(String(600), default="")


class UserEspnConfig(Base):
    """One user's ESPN connection.

    Separate from the global `AppConfig` so two people can point at two
    different leagues from the same install. Cookies are stored encrypted --
    they are live session credentials for someone's ESPN account, not API keys.
    """

    __tablename__ = "user_espn_config"

    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[int] = mapped_column(
        ForeignKey("users.id", ondelete="CASCADE"), unique=True, index=True
    )

    espn_league_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    espn_season: Mapped[int | None] = mapped_column(Integer, nullable=True)
    #: Fernet ciphertext, never the raw cookie.
    espn_swid_encrypted: Mapped[str] = mapped_column(String(600), default="")
    espn_s2_encrypted: Mapped[str] = mapped_column(String(2000), default="")

    my_team_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    faab_remaining: Mapped[int | None] = mapped_column(Integer, nullable=True)
    #: True only when ESPN's own owner ids matched the connecting account's
    #: SWID to this team. A public/self-asserted selection is *not* verified and
    #: must never be treated as proof that this user manages the team.
    verified: Mapped[bool] = mapped_column(Boolean, default=False)
    #: Per-user opt-in to build the board from Sleeper's projections (re-scored
    #: under the league's rules) instead of the default source. Superseded by
    #: `projection_mode`; kept so an existing row's value is not lost and the
    #: two stay consistent (mode "sleeper" <-> this True).
    use_sleeper_projections: Mapped[bool] = mapped_column(Boolean, default=False)
    #: Which projection source this user's board is built from. One of
    #: "espn" (the native ESPN/demo source, the default and byte-identical to
    #: before this option existed), "sleeper", "fantasypros", or "consensus"
    #: (an equal-weight blend of whatever sources have data for each player).
    #: NULL on rows that predate the column and reads as "espn".
    projection_mode: Mapped[str | None] = mapped_column(String(20), nullable=True)
    #: This user's own FantasyPros API key, Fernet ciphertext -- never the raw
    #: key. FantasyPros keys are issued per person under their own agreement, so
    #: each user brings their own; it is never shared or returned by the API.
    fantasypros_api_key_encrypted: Mapped[str | None] = mapped_column(String(600), nullable=True)
    #: Auto Mode -- the user's own opt-in and which tiers they've turned on. All
    #: default off; effective only when the install switch is on AND the owner
    #: has granted `can_auto_mode`. Even fully on, Auto Mode currently runs in
    #: dry-run (it plans and logs; the ESPN writes are staged pending capture).
    auto_mode: Mapped[bool | None] = mapped_column(Boolean, nullable=True, default=False)
    auto_lineup: Mapped[bool | None] = mapped_column(Boolean, nullable=True, default=False)
    auto_waivers: Mapped[bool | None] = mapped_column(Boolean, nullable=True, default=False)
    auto_trades: Mapped[bool | None] = mapped_column(Boolean, nullable=True, default=False)
    #: Cap on FAAB Auto Mode may spend on a single waiver claim (0 = no spend).
    auto_faab_max: Mapped[int | None] = mapped_column(Integer, nullable=True, default=0)
    #: What Auto Mode does when a healed player must leave IR but the bench is
    #: full: "alert" (default -- tell the user, change nothing) or "drop" (clear
    #: the lowest-value bench player automatically). Dropping is irreversible,
    #: so the safe option is the default and the user opts into the other.
    auto_ir_return: Mapped[str | None] = mapped_column(String(16), nullable=True, default="alert")
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow, onupdate=utcnow
    )


class EspnPairingCode(Base):
    """A short-lived code that lets the browser extension reach one account.

    The extension runs on `espn.com`, not on Fantasy War Room, so it has no
    session cookie for this app and cannot get one without asking for a
    password it has no business seeing. Instead the signed-in user generates a
    code here, types it into the extension once, and the extension trades it
    for the right to store credentials against that account.

    Only the hash is kept: a stolen database gives an attacker no usable code.
    Codes are single-use and expire in minutes, which bounds the damage from
    one being read over somebody's shoulder.
    """

    __tablename__ = "espn_pairing_codes"

    id: Mapped[int] = mapped_column(primary_key=True)
    #: sha256 of the code. The code itself is shown once and never stored.
    code_hash: Mapped[str] = mapped_column(String(128), unique=True, index=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), index=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    used_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    #: Free-text note about what redeemed it ("extension 0.1.0"). Never a secret.
    redeemed_by: Mapped[str] = mapped_column(String(120), default="")


class ProTeamGame(Base):
    """One NFL team's game in one week: who, and exactly when it kicks off.

    The app had no idea when anything was played. That is why Auto Mode could
    only find out a move was impossible by having ESPN refuse it, why a defense
    could be recommended with no notion of who it was facing, and why "he was
    ruled inactive an hour before kickoff" was a story about clock times nobody
    here could read.

    ESPN serves the whole season in one request (`view=proTeamSchedules_wl`),
    including its own `validForLocking` flag -- so this is not inference, it is
    ESPN's answer to "does this game lock lineups".

    One row per TEAM per week rather than one per game: every question asked of
    it starts from a player, and a player has a team.
    """

    __tablename__ = "pro_team_games"
    __table_args__ = (
        UniqueConstraint("season", "week", "pro_team_id", name="uq_pro_team_game"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    season: Mapped[int] = mapped_column(Integer, index=True)
    week: Mapped[int] = mapped_column(Integer, index=True)
    #: ESPN's proTeamId, the same id the player pool carries.
    pro_team_id: Mapped[int] = mapped_column(Integer, index=True)
    pro_team: Mapped[str] = mapped_column(String(10), default="")
    opponent_pro_team_id: Mapped[int] = mapped_column(Integer, default=0)
    opponent: Mapped[str] = mapped_column(String(10), default="")
    at_home: Mapped[bool] = mapped_column(Boolean, default=True)

    #: Kickoff, stored in UTC. None when ESPN has not scheduled it yet.
    kickoff_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    #: ESPN's own flag. A game it does not consider valid for locking must not
    #: be used to decide that somebody can no longer be moved.
    valid_for_locking: Mapped[bool] = mapped_column(Boolean, default=True)
    #: ESPN has the game but not the time yet -- so it cannot lock anything.
    start_time_tbd: Mapped[bool] = mapped_column(Boolean, default=False)
    espn_game_id: Mapped[int] = mapped_column(Integer, default=0)

    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
