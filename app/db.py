from __future__ import annotations

import os
from datetime import date, datetime, timezone

from sqlalchemy import (JSON, BigInteger, Boolean, Date, DateTime, Float, ForeignKey, Integer, LargeBinary, String, Text,
                        UniqueConstraint, Index, create_engine, inspect, select, text)
from sqlalchemy.orm import DeclarativeBase, Mapped, Session, mapped_column, relationship, sessionmaker

from .config import settings


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


class Base(DeclarativeBase):
    pass


class Character(Base):
    __tablename__ = "characters"
    __table_args__ = (UniqueConstraint("region", "slug"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    region: Mapped[str] = mapped_column(String(4))
    slug: Mapped[str] = mapped_column(String(80))  # "nom-surnom" en minuscules
    name: Mapped[str] = mapped_column(String(40))
    surname: Mapped[str] = mapped_column(String(40), default="")
    player: Mapped[str] = mapped_column(String(40), default="")  # le pote derrière le perso
    battletag: Mapped[str | None] = mapped_column(String(64), nullable=True)

    account_id: Mapped[int | None] = mapped_column(ForeignKey("accounts.id"), index=True)

    preferred_role: Mapped[str | None] = mapped_column(String(12), nullable=True)

    class_name: Mapped[str] = mapped_column(String(40), default="")
    race: Mapped[str] = mapped_column(String(40), default="")
    faction: Mapped[str] = mapped_column(String(20), default="")
    guild: Mapped[str] = mapped_column(String(80), default="")
    ruleset: Mapped[str] = mapped_column(String(60), default="")
    level: Mapped[int] = mapped_column(Integer, default=0)
    ilvl: Mapped[float] = mapped_column(Float, default=0)
    achievement_points: Mapped[int] = mapped_column(Integer, default=0)
    deaths: Mapped[int | None] = mapped_column(Integer, nullable=True)
    avatar_url: Mapped[str] = mapped_column(Text, default="")
    last_login: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)

    # ok | pending (pas encore visible dans l'API) | error
    status: Mapped[str] = mapped_column(String(16), default="pending")
    status_message: Mapped[str] = mapped_column(Text, default="")
    # Dernier état complet (hauts faits, montures, métiers...) pour calculer les nouveautés.
    state: Mapped[dict] = mapped_column(JSON, default=dict)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    refreshed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)

    snapshots: Mapped[list[Snapshot]] = relationship(back_populates="character", cascade="all, delete-orphan",
                                                     order_by="Snapshot.taken_at")
    events: Mapped[list[Event]] = relationship(back_populates="character", cascade="all, delete-orphan")
    daily_history: Mapped[list[SnapshotDay]] = relationship(cascade="all, delete-orphan")

    @property
    def display_name(self) -> str:
        return f"{self.name} {self.surname}".strip()


class Snapshot(Base):
    """Une ligne par rafraîchissement où quelque chose a bougé : sert aux courbes de progression."""
    __tablename__ = "snapshots"
    __table_args__ = (Index("ix_snapshots_character_taken", "character_id", "taken_at"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    character_id: Mapped[int] = mapped_column(ForeignKey("characters.id", ondelete="CASCADE"), index=True)
    taken_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, index=True)
    level: Mapped[int] = mapped_column(Integer, default=0)
    experience: Mapped[int | None] = mapped_column(Integer, nullable=True)
    ilvl: Mapped[float] = mapped_column(Float, default=0)
    achievement_points: Mapped[int] = mapped_column(Integer, default=0)
    deaths: Mapped[int | None] = mapped_column(Integer, nullable=True)
    mounts: Mapped[int | None] = mapped_column(Integer, nullable=True)
    honorable_kills: Mapped[int | None] = mapped_column(Integer, nullable=True)

    character: Mapped[Character] = relationship(back_populates="snapshots")



class SnapshotDay(Base):
    """Exact daily endpoints and extrema, pointing to original snapshots."""
    __tablename__ = "snapshot_days"

    character_id: Mapped[int] = mapped_column(ForeignKey("characters.id", ondelete="CASCADE"), primary_key=True)
    day: Mapped[date] = mapped_column(Date, primary_key=True)
    first_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    last_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    first_id: Mapped[int] = mapped_column(Integer)
    last_id: Mapped[int] = mapped_column(Integer)
    level_min: Mapped[int | None] = mapped_column(Integer, nullable=True)
    level_max: Mapped[int | None] = mapped_column(Integer, nullable=True)
    level_min_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    level_max_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    ilvl_min: Mapped[float | None] = mapped_column(Float, nullable=True)
    ilvl_max: Mapped[float | None] = mapped_column(Float, nullable=True)
    ilvl_min_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    ilvl_max_id: Mapped[int | None] = mapped_column(Integer, nullable=True)


class Event(Base):
    __tablename__ = "events"
    __table_args__ = (
        Index("ix_events_character_at", "character_id", "at"),
        Index("ix_events_kind_at", "kind", "at"),
        Index("ix_events_notified_at", "notified", "at"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    character_id: Mapped[int] = mapped_column(ForeignKey("characters.id", ondelete="CASCADE"), index=True)
    at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, index=True)
    kind: Mapped[str] = mapped_column(String(32))
    icon: Mapped[str] = mapped_column(String(8), default="")
    text: Mapped[str] = mapped_column(Text)
    data: Mapped[dict] = mapped_column(JSON, default=dict)
    notified: Mapped[bool] = mapped_column(Boolean, default=False)

    character: Mapped[Character] = relationship(back_populates="events")


class Account(Base):
    """Compte Battle.net lié. Aucun secret ici : le jeton OAuth (lecture seule, 24 h) reste en mémoire du worker."""
    __tablename__ = "accounts"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    battle_id: Mapped[int] = mapped_column(BigInteger, unique=True)
    main_character_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    main_characters: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    battletag: Mapped[str] = mapped_column(String(64))
    linked_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    last_sync_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)

    @property
    def main_ids(self) -> set[int]:
        if self.main_characters is not None:
            return set(self.main_characters.values())
        return {self.main_character_id} if self.main_character_id is not None else set()


class SquadMission(Base):
    __tablename__ = "squad_missions"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    creator_id: Mapped[int] = mapped_column(ForeignKey("accounts.id"))
    title: Mapped[str] = mapped_column(String(80))
    kind: Mapped[str] = mapped_column(String(16))
    instance_key: Mapped[str | None] = mapped_column(String(40), nullable=True)
    proposed_lineup: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    notes: Mapped[str] = mapped_column(String(320), default="")
    starts_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    target_size: Mapped[int] = mapped_column(Integer)
    min_level: Mapped[int] = mapped_column(Integer)
    completed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class MissionSignup(Base):
    __tablename__ = "mission_signups"

    mission_id: Mapped[int] = mapped_column(ForeignKey("squad_missions.id", ondelete="CASCADE"), primary_key=True)
    account_id: Mapped[int] = mapped_column(ForeignKey("accounts.id", ondelete="CASCADE"), primary_key=True)
    character_id: Mapped[int] = mapped_column(ForeignKey("characters.id", ondelete="CASCADE"), index=True)
    role: Mapped[str] = mapped_column(String(12))
    character: Mapped[Character] = relationship()


class EveningAvailability(Base):
    __tablename__ = "evening_availability"

    day: Mapped[date] = mapped_column(Date, primary_key=True)
    account_id: Mapped[int] = mapped_column(ForeignKey("accounts.id", ondelete="CASCADE"), primary_key=True)
    status: Mapped[str] = mapped_column(String(12))
    character_ids: Mapped[list[int]] = mapped_column(JSON, default=list)
    role: Mapped[str] = mapped_column(String(12))


class MissionPreparation(Base):
    __tablename__ = "mission_preparation"

    mission_id: Mapped[int] = mapped_column(ForeignKey("squad_missions.id", ondelete="CASCADE"), primary_key=True)
    account_id: Mapped[int] = mapped_column(ForeignKey("accounts.id", ondelete="CASCADE"), primary_key=True)
    character_id: Mapped[int] = mapped_column(Integer, primary_key=True)
    checks: Mapped[list[str]] = mapped_column(JSON, default=list)


class MissionMemory(Base):
    __tablename__ = "mission_memories"
    __table_args__ = (UniqueConstraint("event_id"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    mission_id: Mapped[int] = mapped_column(ForeignKey("squad_missions.id", ondelete="CASCADE"), index=True)
    author_id: Mapped[int] = mapped_column(ForeignKey("accounts.id", ondelete="CASCADE"))
    author: Mapped[str] = mapped_column(String(80))
    at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    event_id: Mapped[int | None] = mapped_column(ForeignKey("events.id", ondelete="SET NULL"), nullable=True)
    note: Mapped[str] = mapped_column(String(500), default="")
    image: Mapped[bytes | None] = mapped_column(LargeBinary, nullable=True)


class PlayerPhoto(Base):
    """Photo de profil d'un joueur (pas d'un perso) : partagée par tous les persos dont le champ `player` correspond."""
    __tablename__ = "player_photos"

    key: Mapped[str] = mapped_column(String(40), primary_key=True)  # nom du joueur en minuscules
    image: Mapped[bytes] = mapped_column(LargeBinary)  # WebP 256×256, réencodé (sans métadonnées)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class KeyValue(Base):
    __tablename__ = "kv"

    key: Mapped[str] = mapped_column(String(64), primary_key=True)
    value: Mapped[dict] = mapped_column(JSON, default=dict)


if settings.database_url.startswith("sqlite"):
    os.makedirs("data", exist_ok=True)
    engine = create_engine(settings.database_url, connect_args={"check_same_thread": False})
else:
    engine = create_engine(settings.database_url, pool_pre_ping=True)

SessionLocal = sessionmaker(engine, expire_on_commit=False)


def init_db() -> None:
    Base.metadata.create_all(engine)
    with engine.begin() as connection:
        accounts = inspect(connection).get_columns("accounts")
        if not any(column["name"] == "main_character_id" for column in accounts):
            connection.execute(text("ALTER TABLE accounts ADD COLUMN main_character_id INTEGER"))
        if not any(column["name"] == "main_characters" for column in accounts):
            connection.execute(text("ALTER TABLE accounts ADD COLUMN main_characters JSON"))
        columns = inspect(connection).get_columns("characters")
        if not any(column["name"] == "preferred_role" for column in columns):
            connection.execute(text("ALTER TABLE characters ADD COLUMN preferred_role VARCHAR(12)"))
        if not any(column["name"] == "account_id" for column in columns):
            connection.execute(text("ALTER TABLE characters ADD COLUMN account_id INTEGER REFERENCES accounts(id)"))
        connection.execute(text("CREATE INDEX IF NOT EXISTS ix_characters_account_id ON characters (account_id)"))
        snapshots = inspect(connection).get_columns("snapshots")
        if not any(column["name"] == "experience" for column in snapshots):
            connection.execute(text("ALTER TABLE snapshots ADD COLUMN experience INTEGER"))
        missions = inspect(connection).get_columns("squad_missions")
        if not any(column["name"] == "instance_key" for column in missions):
            connection.execute(text("ALTER TABLE squad_missions ADD COLUMN instance_key VARCHAR(40)"))
        if not any(column["name"] == "proposed_lineup" for column in missions):
            connection.execute(text("ALTER TABLE squad_missions ADD COLUMN proposed_lineup JSON"))

    # Existing installations also need the composite indexes. PostgreSQL builds
    # these outside a transaction so character updates can continue during indexing.
    indexes = (
        ("ix_snapshots_character_taken", "snapshots", "character_id, taken_at"),
        ("ix_events_character_at", "events", "character_id, at"),
        ("ix_events_kind_at", "events", "kind, at"),
        ("ix_events_notified_at", "events", "notified, at"),
    )
    concurrently = "CONCURRENTLY " if engine.dialect.name == "postgresql" else ""
    with engine.connect().execution_options(isolation_level="AUTOCOMMIT") as connection:
        for name, table, columns in indexes:
            connection.execute(text(f"CREATE INDEX {concurrently}IF NOT EXISTS {name} ON {table} ({columns})"))


def kv_get(db: Session, key: str) -> dict | None:
    row = db.get(KeyValue, key)
    return row.value if row else None


def kv_set(db: Session, key: str, value: dict) -> None:
    row = db.get(KeyValue, key)
    if row:
        row.value = value
    else:
        db.add(KeyValue(key=key, value=value))


__all__ = ["Account", "Character", "Event", "KeyValue", "PlayerPhoto", "Snapshot", "SessionLocal", "init_db", "kv_get",
           "kv_set", "select", "utcnow"]
