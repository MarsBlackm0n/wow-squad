"""Agrégats partagés par le site (bloc « Cette semaine ») et le récap hebdo envoyé sur Telegram/Discord."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timedelta

from sqlalchemy import case, func
from sqlalchemy.orm import Session

from .db import Character, Event, select, utcnow
from .insights import encounter_kind_expression
from .notify import esc


@dataclass
class Gains:
    character: Character
    levels: int = 0
    achievements: int = 0
    deaths: int = 0
    mounts: int = 0
    ilvl: float = 0.0
    dungeon_bosses: int = 0
    raid_bosses: int = 0

    @property
    def active(self) -> bool:
        return bool(self.levels or self.achievements or self.deaths or self.mounts or self.ilvl or self.dungeon_bosses or self.raid_bosses)


@dataclass
class Award:
    key: str
    icon: str
    title: str
    winner: Character
    detail: str


@dataclass
class Week:
    since: datetime
    gains: list[Gains] = field(default_factory=list)
    awards: list[Award] = field(default_factory=list)

    @property
    def total_levels(self) -> int:
        return sum(g.levels for g in self.gains)

    @property
    def total_deaths(self) -> int:
        return sum(g.deaths for g in self.gains)

    @property
    def total_achievements(self) -> int:
        return sum(g.achievements for g in self.gains)


def compute_week(db: Session, since: datetime | None = None, *,
                 characters: list[Character] | None = None) -> Week:
    since = since or utcnow() - timedelta(days=7)
    chars = db.scalars(select(Character)).all() if characters is None else characters
    gains = {c.id: Gains(c) for c in chars}
    if gains:
        kinds = Event.kind
        before = func.coalesce(Event.data["from"].as_float(), 0)
        after = func.coalesce(Event.data["to"].as_float(), 0)
        gain = case((after > before, after - before), else_=0)
        count = func.coalesce(Event.data["count"].as_integer(), 1)
        boss_count = func.coalesce(Event.data["count"].as_integer(), 0)
        category = encounter_kind_expression()
        expressions = {
            "levels": case((kinds.in_(("level", "level_milestone")), gain), else_=0),
            "achievements": case((kinds == "achievement", count), else_=0),
            "deaths": case((kinds == "deaths", count), else_=0),
            "mounts": case((kinds == "mount", 1), else_=0),
            "ilvl": case((kinds == "ilvl", after - before), else_=0),
            "dungeon_bosses": case(((kinds == "encounter") & (category == "donjon"), boss_count), else_=0),
            "raid_bosses": case(((kinds == "encounter") & (category == "raid"), boss_count), else_=0),
        }
        rows = db.execute(select(Event.character_id, *(
            func.coalesce(func.sum(value), 0).label(key) for key, value in expressions.items()
        )).where(Event.at >= since, Event.character_id.in_(gains),
                 Event.kind.in_(("level", "level_milestone", "achievement", "deaths", "mount", "ilvl", "encounter")))
                          .group_by(Event.character_id))
        for row in rows:
            for key in expressions:
                value = getattr(row, key)
                setattr(gains[row.character_id], key, float(value) if key == "ilvl" else int(value))

    week = Week(since=since, gains=sorted(gains.values(), key=lambda g: (g.levels, g.achievements), reverse=True))
    week.awards = _awards(week.gains)
    return week


def _awards(gains: list[Gains]) -> list[Award]:
    def best(attr: str) -> Gains | None:
        top = max(gains, key=lambda g: getattr(g, attr), default=None)
        return top if top and getattr(top, attr) > 0 else None

    awards = []
    if g := best("levels"):
        awards.append(Award("rocket", "🚀", "La fusée", g.character, f"+{g.levels} niveaux"))
    if g := best("achievements"):
        awards.append(Award("hunter", "🏆", "Chasseur de hauts faits", g.character, f"{g.achievements} hauts faits"))
    if g := best("mounts"):
        awards.append(Award("collector", "🐎", "L'écurie", g.character, f"{g.mounts} montures"))
    if g := best("deaths"):
        awards.append(Award("graveyard", "💀", "Abonné au cimetière", g.character, f"{g.deaths} morts"))
    if g := best("dungeon_bosses"):
        awards.append(Award("dungeon", "🏆", "As des donjons", g.character, f"{g.dungeon_bosses} boss de donjon"))
    if g := best("raid_bosses"):
        awards.append(Award("raid", "🏆", "Fléau des raids", g.character, f"{g.raid_bosses} boss de raid"))
    return awards


def leaderboard(db: Session) -> list[Character]:
    chars = db.scalars(select(Character)).all()
    return sorted(chars, key=lambda c: (c.status != "pending", c.level, c.ilvl, c.achievement_points), reverse=True)


def recap_message(db: Session, squad_name: str, public_url: str = "") -> str:
    week = compute_week(db)
    lines = [f"📜 <b>Récap de la semaine — {esc(squad_name)}</b>", ""]
    active = [g for g in week.gains if g.active]
    if not active:
        lines.append("Semaine calme : personne n'a bougé. Ce soir, on se connecte ? 👀")
    else:
        lines.append(f"À vous tous : <b>+{week.total_levels}</b> niveaux, <b>{week.total_achievements}</b> hauts faits, "
                     f"<b>{week.total_deaths}</b> morts.")
        lines.append("")
        for a in week.awards:
            lines.append(f"{a.icon} <b>{esc(a.title)}</b> : {esc(a.winner.display_name)} ({esc(a.detail)})")
        lines.append("")
        lines.append("<b>Classement</b>")
        for i, c in enumerate([c for c in leaderboard(db) if c.status != "pending"][:10], 1):
            medal = {1: "🥇", 2: "🥈", 3: "🥉"}.get(i, f"{i}.")
            lines.append(f"{medal} {esc(c.display_name)} · niv. {c.level}" + (f" · {c.ilvl:g} ilvl" if c.ilvl else ""))
    if public_url:
        lines += ["", f'<a href="{esc(public_url)}">Voir le QG</a>']
    return "\n".join(lines)


def event_message(event: Event) -> str:
    return f"{event.icon} {esc(event.text)}"
