"""Routes du site : QG de la squad, fiche perso, ajout/suppression, connexion Battle.net."""

from __future__ import annotations

import hmac
import logging
import os
import secrets
from datetime import date, datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

from sqlalchemy import delete, func
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import defer
from sqlalchemy.orm.attributes import set_committed_value

from fastapi import APIRouter, File, Form, HTTPException, Request, UploadFile
from fastapi.responses import HTMLResponse, RedirectResponse, Response
from fastapi.templating import Jinja2Templates
from starlette.concurrency import run_in_threadpool

from . import expedition, guilds, insights, photos, squad, worldmap
from .history import cached_charts, chart_history, recent_history
from .instances import DUNGEON_CATALOG, INSTANCE_CATALOG, RAID_CATALOG
from .blizzard import BlizzardCredentialsError, BlizzardError, character_slug, split_slug
from .collector import apply_account_characters
from .config import settings
from .db import Account, Character, EveningAvailability, Event, MissionMemory, MissionPreparation, MissionSignup, PlayerPhoto, SessionLocal, Snapshot, SquadMission, kv_get, kv_set, select, utcnow
from .stats import compute_week, leaderboard
from .ui import Series, class_color, class_key, faction_key, frdate, line_chart, progression_points, progression_replay, make_formatters, number, ruleset_label, squad_chart_color, sum_progression, xp_progress

log = logging.getLogger(__name__)
router = APIRouter()

templates = Jinja2Templates(directory=str(Path(__file__).parent / "templates"))
localtime, time_tag = make_formatters(settings.timezone)
templates.env.filters.update(localtime=localtime, time_tag=time_tag, number=number, class_color=class_color,
                             class_key=class_key, faction_key=faction_key, ruleset_label=ruleset_label,
                             frdate=lambda d: frdate(d, settings.timezone))
templates.env.globals.update(settings=settings, max_level=insights.MAX_LEVEL, photo_url=photos.url_for)


# --- Sessions, CSRF, messages -------------------------------------------------------------------

def csrf_token(request: Request) -> str:
    token = request.session.get("csrf")
    if not token:
        token = request.session["csrf"] = secrets.token_urlsafe(24)
    return token


def check_csrf(request: Request, token: str) -> None:
    expected = request.session.get("csrf")
    if not expected or not hmac.compare_digest(token.encode(), expected.encode()):
        raise HTTPException(400, "Formulaire expiré, recharge la page.")


def flash(request: Request, message: str, kind: str = "success") -> None:
    request.session.setdefault("flash", []).append({"message": message, "kind": kind})


def render(request: Request, template: str, status_code: int = 200, **context) -> HTMLResponse:
    context.update(request=request, csrf=csrf_token(request), flashes=request.session.pop("flash", []),
                   logged_in=bool(request.session.get("auth")), qg_access=is_authenticated(request),
                   account_connected=bool(request.session.get("account_id")), admin=is_admin(request),
                   account_reconnect_required=getattr(request.state, "account_reconnect_required", False))
    return templates.TemplateResponse(request, template, context, status_code=status_code)


def is_authenticated(request: Request) -> bool:
    return not settings.site_password or bool(request.session.get("auth"))


def is_admin(request: Request) -> bool:
    cached = getattr(request.state, "is_admin", None)
    if cached is not None:
        return cached
    expected = os.environ.get("ADMIN_BATTLE_ID", "").strip()
    account_id = request.session.get("account_id")
    if not expected.isascii() or not expected.isdecimal() or account_id is None:
        return False
    account = getattr(request.state, "current_account", None)
    if account is None or account.id != account_id:
        with SessionLocal() as db:
            account = db.get(Account, account_id)
    result = account is not None and str(account.battle_id) == expected
    request.state.is_admin = result
    return result


def require_admin(request: Request) -> None:
    if not is_admin(request):
        raise HTTPException(403, "Cette action est réservée à l’administration de la squad.")


def can_manage_character(request: Request, char: Character) -> bool:
    if char.account_id is not None:
        return char.account_id == request.session.get("account_id")
    return is_admin(request) and not char.battletag


def require_character_access(request: Request, char: Character | None) -> Character:
    if char is None:
        raise HTTPException(404, "Ce perso n'existe pas (ou plus).")
    if not can_manage_character(request, char):
        raise HTTPException(403, "Connecte le compte Battle.net associé pour modifier ce perso.")
    return char


def back(path: str = "/") -> RedirectResponse:
    return RedirectResponse(path, status_code=303)


# --- Accès protégé par mot de passe partagé ------------------------------------------------------

@router.get("/connexion", response_class=HTMLResponse)
async def login_form(request: Request, suite: str = "/"):
    if is_authenticated(request):
        return back(suite if suite.startswith("/") and not suite.startswith(("//", "/\\")) else "/")
    return render(request, "login.html", suite=suite)


@router.post("/connexion")
async def login(request: Request, password: str = Form(""), csrf: str = Form(""), suite: str = Form("/")):
    check_csrf(request, csrf)
    if settings.site_password and hmac.compare_digest(password, settings.site_password):
        request.session["auth"] = True
        return back(suite if suite.startswith("/") and not suite.startswith(("//", "/\\")) else "/")
    return render(request, "login.html", status_code=401, suite=suite,
                  error="Mot de passe incorrect. Demande-le à la personne qui a créé le QG.")


@router.post("/deconnexion")
async def logout(request: Request, csrf: str = Form("")):
    check_csrf(request, csrf)
    request.session.clear()
    return back("/connexion")


def selected_factions(request: Request) -> set[str]:
    known = {"alliance", "horde"}
    value = request.query_params.get("factions")
    if value is not None and (value == "none" or set(value.split(",")) <= known):
        request.session["factions"] = sorted(set(value.split(",")) & known)
    return set(request.session.get("factions", ["alliance", "horde"])) & known


def faction_characters(chars, factions: set[str]):
    return [c for c in chars if faction_key(c.faction) in factions
            or (len(factions) == 2 and faction_key(c.faction) == "neutral")]


def faction_controls(factions: set[str]) -> dict:
    return {
        "factions": factions,
        "faction_options": [
            {"key": key, "label": label, "active": key in factions,
             "value": ",".join(sorted(factions ^ {key})) or "none"}
            for key, label in (("alliance", "Alliance"), ("horde", "Horde"))
        ],
    }


def automatic_account_sync(request: Request, *, queue_sync: bool = True) -> Response | None:
    """Renew the account-list authorization on visits, with a retry cooldown."""
    if request.method != "GET" or request.url.path not in {"/", "/compte"}:
        return None
    worker = request.app.state.worker
    account_id = request.session.get("account_id")
    if not account_id or not settings.battlenet_login_enabled or not worker.bz:
        return None
    with SessionLocal() as db:
        account = db.get(Account, account_id)
    request.state.current_account = account
    if account is None:
        return None
    if worker.user_token(account.battle_id):
        if queue_sync:
            worker.trigger_account_sync(account.id)
        else:
            request.state.sync_account_id = account.id
        return None
    # Expired OAuth must not add an external round trip to every page visit.
    # Existing data stays usable; a visible link lets the player renew access.
    request.state.account_reconnect_required = True
    return None


# --- Pages ---------------------------------------------------------------------------------------

@router.get("/", response_class=HTMLResponse)
async def home(request: Request, priorite: str = "group", suggestion: str = "", zone: str = "", repere: str = "", journal_before: int = 0):
    return await run_in_threadpool(_home, request, priorite, suggestion, zone, repere, journal_before)


def _home(request: Request, priorite: str = "group", suggestion: str = "", zone: str = "", repere: str = "", journal_before: int = 0):
    factions = selected_factions(request)
    tz = settings.timezone
    today = utcnow().astimezone(ZoneInfo(tz)).date()
    priority = priorite if priorite in expedition.PREFERENCES else "group"
    with SessionLocal() as db:
        all_chars = leaderboard(db)
        chars = faction_characters(all_chars, factions)
        char_ids = {c.id for c in chars}
        week = compute_week(db, characters=chars)
        page_events = insights.load_events(db, days=30, character_ids=char_ids, limit=301,
                                           before_id=max(0, journal_before))
        journal_has_more = len(page_events) > 300
        events = page_events[:300]
        record_events = insights.load_events(db, days=30, character_ids=char_ids,
                                            kinds=("level", "level_milestone", "deaths", "encounter"))
        headline_events = insights.load_events(db, days=3, character_ids=char_ids,
                                              kinds=("level_milestone", "mount", "achievement", "guild"))
        race_charts, race_rows, race_comparison, race_total, race_total_level, race_replay, equipment_chart, equipment_series = _race_chart(db, chars)
        firsts = insights.firsts(db, character_ids=char_ids)
        accounts = db.scalars(select(Account).order_by(Account.battletag)).all()
        goal_cfg, groups = squad.get_goal(db), squad.get_groups(db)
        pace_by_char = insights.paces(db, chars, goal_cfg.target, tz)
        targets = squad.community_targets(db, character_ids=char_ids if len(factions) < 2 else None)
        missions, completed_missions = squad.mission_rosters(db, pace_by_char, utcnow().astimezone(ZoneInfo(tz)).date())
        account_id = request.session.get("account_id")
        mission_chars = [c for c in all_chars if account_id is not None and c.account_id == account_id]
        owners_by_character = {c.id: c.account_id for c in all_chars}
        availability = [
            row for row in db.scalars(select(EveningAvailability).where(EveningAvailability.day == today))
            if row.status == "no" or any(owners_by_character.get(cid) == row.account_id for cid in row.character_ids)
        ]
        my_availability = next((row for row in availability if row.account_id == account_id), None)
        availability = [
            row for row in availability if len(factions) == 2 or any(
                cid in char_ids and owners_by_character.get(cid) == row.account_id for cid in row.character_ids)
            or (row.account_id == account_id)
        ]
        availability_names = {a.id: a.battletag.split("#")[0] for a in accounts}
        suggested_instance = INSTANCE_CATALOG.get(suggestion)
    worker = request.app.state.worker
    by_pace = sorted((c for c in chars if c.id in pace_by_char), key=lambda c: -pace_by_char[c.id].per_day)
    weekly_extra = sum(max(0, pace_by_char[gain.character.id].weekly_estimate - gain.levels)
                       for gain in week.gains if gain.character.id in pace_by_char
                       and pace_by_char[gain.character.id].weekly_estimate is not None)
    current_account = next((account for account in accounts if account.id == account_id), None)
    main_character_ids = {cid for account in accounts for cid in account.main_ids}
    return render(request, "index.html", chars=chars, has_characters=bool(all_chars),
                  faction_total=len(all_chars), **faction_controls(factions),
                  player_groups=_squad_players(chars, accounts),
                  show_main_prompt=bool(current_account and any(not choice["main_id"] for choice in main_choices(current_account, mission_chars))), guild_directory=guilds.tracked_guilds(chars),
                  main_character_ids=main_character_ids, week=week, weekly_extra=weekly_extra, race_charts=race_charts, race_rows=race_rows,
                  race_comparison=race_comparison, race_total=race_total, race_total_level=race_total_level, race_replay=race_replay, equipment_chart=equipment_chart, equipment_series=equipment_series,
                  replay_ids={point["id"] for frame in race_replay for point in frame["points"]},
                  days=insights.chronicle(events, tz, days=30),
                  journal_before=journal_before, journal_has_more=journal_has_more,
                  journal_next=events[-1].id if events else None, ideas=insights.group_ideas(chars),
                  goal=insights.squad_goal([c for c in chars if c.id in main_character_ids],
                                           goal_cfg.target, goal_cfg.deadline, pace_by_char),
                  goal_cfg=goal_cfg, groups=groups, plans=insights.group_plans(groups, chars),
                  paces=pace_by_char, by_pace=by_pace, firsts=firsts, records=insights.records(record_events, tz),
                  seen=insights.recently_seen(chars), headlines=insights.headlines(headline_events),
                  accounts=[a for a in accounts if len(factions) == 2 or any(c.account_id == a.id for c in chars)],
                  targets=targets, missions=missions, completed_missions=completed_missions, mission_chars=mission_chars,
                  mission_kinds=squad.MISSION_KINDS, mission_roles=squad.MISSION_ROLES, account_id=account_id,
                  availability=availability, availability_names=availability_names, my_availability=my_availability,
                  availability_labels=expedition.AVAILABILITY, priority_labels=expedition.PREFERENCES,
                  suggestions=expedition.evening_suggestions(availability, chars, priority),
                  priority=priority, suggested_instance=suggested_instance,
                  dungeon_catalog=DUNGEON_CATALOG, raid_catalog=RAID_CATALOG, instance_catalog=INSTANCE_CATALOG,
                  last_cycle=worker.last_cycle,
                  blizzard_ready=settings.blizzard_enabled, add_form=request.session.pop("add_form", None) or {},
                  **_map_context([roster.mission for roster in missions], zone, repere))


@router.get("/administration", response_class=HTMLResponse)
async def admin_page(request: Request):
    return await run_in_threadpool(_admin_page, request)


def _admin_page(request: Request):
    require_admin(request)
    with SessionLocal() as db:
        admin_missions = db.scalars(select(SquadMission)
                                   .order_by(SquadMission.completed_at.is_not(None), SquadMission.id.desc())).all()
        chars = leaderboard(db)
        accounts = db.scalars(select(Account)).all()
        return render(request, "admin.html", chars=chars, player_groups=_squad_players(chars, accounts),
                      sync_accounts=accounts,
                      sync_ready_ids={a.id for a in accounts if request.app.state.worker.user_token(a.battle_id)},
                      groups=squad.get_groups(db),
                      admin_missions=admin_missions, mission_kinds=squad.MISSION_KINDS,
                      goal_cfg=squad.get_goal(db), targets=squad.community_targets(db),
                      metrics=squad.COMMUNITY_METRICS, add_form=request.session.pop("add_form", None) or {})


@router.post("/administration/comptes/synchroniser")
async def admin_sync_accounts(request: Request, csrf: str = Form("")):
    require_admin(request)
    check_csrf(request, csrf)
    request.app.state.worker.trigger_cycle()
    flash(request, "Actualisation lancée pour les comptes dont l’autorisation Battle.net est encore valide. Les autres seront reconnectés à leur prochaine visite du QG.")
    return back("/administration#admin-sync")


def main_choices(account: Account, chars) -> list[dict]:
    return [
        {"faction": side, "label": label, "characters": members,
         "main_id": next((c.id for c in members if c.id in account.main_ids), None)}
        for side, label in (("alliance", "Alliance"), ("horde", "Horde"))
        if (members := [c for c in chars if c.account_id == account.id and faction_key(c.faction) == side])
    ]


def assign_main(db, account: Account, personnage: int, faction: str) -> None:
    chars = db.scalars(select(Character).where(Character.account_id == account.id)).all()
    char = next((c for c in chars if c.id == personnage), None)
    side = faction or (faction_key(char.faction) if char else "")
    if not side and not personnage:
        previous = [c for c in chars if c.id in account.main_ids]
        if len(previous) == 1:
            side = faction_key(previous[0].faction)
    if side not in ("alliance", "horde"):
        raise HTTPException(400, "Choisis une faction connue pour ce personnage.")
    if personnage and (char is None or faction_key(char.faction) != side):
        raise HTTPException(400, "Choisis un personnage de ce compte et de cette faction.")
    selected = {faction_key(c.faction): c.id for c in chars
                if c.id in account.main_ids and faction_key(c.faction) in ("alliance", "horde")}
    selected.pop(side, None)
    if char:
        selected[side] = char.id
    account.main_characters = selected
    # Keep compatibility with records created before per-faction selections.
    if char:
        account.main_character_id = char.id
    elif account.main_character_id not in selected.values():
        account.main_character_id = next(iter(selected.values()), None)


@router.post("/administration/comptes/{account_id}/personnage-principal")
async def admin_main_character(request: Request, account_id: int, personnage: int = Form(0),
                               faction: str = Form(""), csrf: str = Form("")):
    require_admin(request)
    check_csrf(request, csrf)
    with SessionLocal() as db:
        account = db.get(Account, account_id, with_for_update=True)
        if account is None:
            raise HTTPException(404, "Compte introuvable.")
        assign_main(db, account, personnage, faction)
        db.commit()
    flash(request, "Personnage principal de la faction mis à jour.")
    return back(f"/administration#admin-player-account-{account_id}")


@router.post("/administration/defis")
async def add_target(request: Request, titre: str = Form(""), indicateur: str = Form(""),
                     cible: int = Form(0), csrf: str = Form("")):
    require_admin(request)
    check_csrf(request, csrf)
    titre = titre.strip()
    if not 1 <= len(titre) <= 80 or indicateur not in squad.COMMUNITY_METRICS or not 1 <= cible <= 100000:
        raise HTTPException(400, "Vérifie le nom, l’indicateur et la cible du défi.")
    with SessionLocal() as db:
        if squad.add_community_target(db, titre, indicateur, cible):
            db.commit()
            flash(request, "Défi publié dans « Ce soir ».")
        else:
            flash(request, "Retire un défi avant d’en ajouter un autre.", "error")
    return back("/administration")


@router.post("/administration/defis/{target_id}/supprimer")
async def remove_target(request: Request, target_id: str, csrf: str = Form("")):
    require_admin(request)
    check_csrf(request, csrf)
    with SessionLocal() as db:
        squad.remove_community_target(db, target_id)
        db.commit()
    return back("/administration")


@router.get("/compte", response_class=HTMLResponse)
async def account_page(request: Request):
    return await run_in_threadpool(_account_page, request)


def _account_page(request: Request):
    with SessionLocal() as db:
        account_id = request.session.get("account_id")
        account = getattr(request.state, "current_account", None)
        if account is None or account.id != account_id:
            account = db.get(Account, account_id) if account_id is not None else None
        request.state.current_account = account
        # The roster needs only the account summary, not achievements, quests,
        # recipes and all the other collections in the full profile JSON.
        roster = db.execute(select(Character, Character.state["account_summary"].label("summary"))
                            .options(defer(Character.state, raiseload=True))
                            .where(Character.account_id == account.id)
                            .order_by(Character.level.desc(), Character.name, Character.surname)).all() if account else []
        chars = []
        for char, summary in roster:
            set_committed_value(char, "state", {"account_summary": summary or {}})
            chars.append(char)
    if not account:
        request.session.pop("account_id", None)
    return render(request, "account.html", account=account, chars=chars,
                  main_ids=account.main_ids if account else set(),
                  main_choices=main_choices(account, chars) if account else [])


@router.post("/compte/personnage-principal")
async def set_main_character(request: Request, personnage: int = Form(0), csrf: str = Form(""),
                             action: str = Form("save"), faction: str = Form("")):
    check_csrf(request, csrf)
    if action not in ("save", "remove"):
        raise HTTPException(400, "Action inconnue.")
    with SessionLocal() as db:
        account_id = mission_account(db, request)
        account = db.get(Account, account_id, with_for_update=True)
        assign_main(db, account, 0 if action == "remove" else personnage, faction)
        db.commit()
    flash(request, "Personnage principal de la faction enregistré." if personnage else "Principal de la faction retiré.")
    return back("/compte#personnage-principal")


@router.post("/compte/personnages/{char_id}/role")
async def set_character_role(request: Request, char_id: int, role: str = Form(...), csrf: str = Form("")):
    check_csrf(request, csrf)
    if role not in ("tank", "heal", "damage"):
        raise HTTPException(400, "Rôle invalide.")
    with SessionLocal() as db:
        account_id = mission_account(db, request)
        char = db.get(Character, char_id, with_for_update=True)
        if char is None or char.account_id != account_id:
            raise HTTPException(403, "Choisis un personnage de ton compte.")
        char.preferred_role = role
        db.commit()
    flash(request, "Rôle enregistré.")
    return back(f"/compte#personnage-{char_id}")


def _squad_players(chars, accounts):
    by_id = {account.id: account for account in accounts}
    groups = {}
    for char in chars:
        account = by_id.get(char.account_id)
        player = char.player.strip()
        if account:
            key = f"account-{account.id}"
            name = account.battletag.split("#")[0]
        else:
            key = f"manual-{player.casefold()}"
            name = player or "Joueur non renseigné"
        group = groups.setdefault(key, {"key": key, "name": name, "account": account, "main": None, "mains": [], "characters": []})
        if account and char.id in account.main_ids:
            group["mains"].append(char)
            group["main"] = group["main"] or char
        else:
            group["characters"].append(char)
    for group in groups.values():
        group["main_choices"] = main_choices(group["account"], group["mains"] + group["characters"]) if group["account"] else []
        group["characters"].sort(key=lambda char: (-char.level, char.display_name.casefold()))
    return sorted(groups.values(), key=lambda group: (group["name"].casefold(), group["key"]))


def _race_chart(db, chars: list[Character]):
    revision = db.scalar(select(func.max(Snapshot.id)))
    key = (db.get_bind(), settings.timezone, revision, tuple(
        (c.id, c.display_name, c.status, c.level, c.ilvl, c.refreshed_at) for c in chars))
    return cached_charts(key, lambda: _build_race_chart(db, chars))


def _build_race_chart(db, chars: list[Character]):
    now = utcnow()
    ids = [c.id for c in chars if c.status != "pending"]
    samples = chart_history(db, ids, now)
    recent = recent_history(db, ids, now)
    charts = []
    series = []
    histories = []
    equipment_series = []
    for index, c in enumerate(sorted(chars, key=lambda char: char.id)):
        if c.status == "pending":
            continue
        snaps = samples.get(c.id, [])
        points, launch_anchor = progression_points(snaps, "level")
        comparison_color = squad_chart_color(index)
        equipment_points, _ = progression_points(snaps, "ilvl")
        if equipment_points:
            equipment_series.append(Series(c.display_name, comparison_color, equipment_points, character_id=c.id))
        if not points:
            continue
        observed = points[1:] if launch_anchor else points
        first, last = observed[0][1], observed[-1][1]
        gain = f"{last - first:+d}" if len(observed) > 1 else "—"
        desc = f"Évolution du niveau de {c.display_name}. Dernier niveau relevé : {last}."
        if launch_anchor:
            desc += " Le zéro au lancement sert de repère."
        chart = line_chart([Series(c.display_name, class_color(c.class_name), points)],
                           f"Niveau de {c.display_name}", desc, f"race-{c.id}",
                           y_label="Niveau", y_min=0, step=False, tz_name=settings.timezone)
        series.append(Series(c.display_name, comparison_color, points, character_id=c.id))
        histories.append((c.id, c.display_name, comparison_color, recent.get(c.id, [])))
        charts.append({"color": comparison_color, "id": c.id, "name": c.display_name, "last": last, "first": first,
                       "gain": gain, "launch": launch_anchor, "svg": chart})
    charts.sort(key=lambda item: -item["last"])
    rows = [(item["name"], item["first"], item["last"], item["gain"]) for item in charts]
    now = utcnow()
    replay = progression_replay(histories, now, settings.timezone)
    equipment_chart = line_chart(equipment_series, "Historique de l’équipement",
                                 "Niveau moyen des objets équipés au fil des relevés.", "equipment-history",
                                 y_label="Équipement", y_min=0, step=False, tz_name=settings.timezone)
    if not series:
        return charts, rows, None, None, 0, replay, equipment_chart, equipment_series
    comparison = line_chart(series, "Comparer les personnages", "Une courbe de niveau par personnage.",
                            "race-comparison", y_label="Niveau", y_min=0, step=False, tz_name=settings.timezone)
    cumulative = sum_progression(series)
    total = line_chart([Series("Total de la squad", "#f8cf65", cumulative)], "Niveaux cumulés",
                       "Somme des niveaux des personnages suivis à chaque date.", "race-total",
                       y_label="Total des niveaux", y_min=0, step=False, tz_name=settings.timezone)
    return charts, rows, comparison, total, int(cumulative[-1][1]), replay, equipment_chart, equipment_series



@router.get("/perso/{char_id}", response_class=HTMLResponse)
async def character_page(request: Request, char_id: int):
    return await run_in_threadpool(_character_page, request, char_id)


def _character_page(request: Request, char_id: int):
    with SessionLocal() as db:
        char = db.get(Character, char_id)
        if not char:
            raise HTTPException(404, "Ce perso n'existe pas (ou plus).")
        samples = chart_history(db, [char.id]).get(char.id, [])
        snaps = list(reversed(db.scalars(select(Snapshot).where(Snapshot.character_id == char.id)
                                        .order_by(Snapshot.taken_at.desc(), Snapshot.id.desc()).limit(30)).all()))
        events = db.scalars(select(Event).where(Event.character_id == char.id)
                            .order_by(Event.at.desc()).limit(60)).all()
    color = class_color(char.class_name)
    level_chart = ilvl_chart = None
    level_points, level_has_launch = progression_points(samples, "level")
    if len(level_points) > 1:
        level_chart = line_chart([Series(char.display_name, color, level_points)],
                                 f"Niveau de {char.display_name}",
                                 "Niveaux observés par Wow Squad." + (" Zéro au lancement comme repère." if level_has_launch else ""),
                                 "level", y_label="Niveau", y_min=0, step=False, tz_name=settings.timezone)
    ilvl_points, ilvl_has_launch = progression_points(samples, "ilvl")
    if len(ilvl_points) > 1:
        ilvl_chart = line_chart([Series(char.display_name, color, ilvl_points)],
                                f"Niveau moyen de l’équipement de {char.display_name}",
                                "Niveaux moyens de l’équipement relevés. Le zéro au lancement sert de repère.",
                                "ilvl", y_label="Équipement", y_min=0, step=False, tz_name=settings.timezone)
    state = char.state or {}
    with SessionLocal() as db:
        goal_cfg = squad.get_goal(db)
        pace = insights.paces(db, [char], goal_cfg.target, settings.timezone).get(char.id)
    return render(request, "character.html", char=char, pace=pace, goal_cfg=goal_cfg, snaps=snaps, events=events, level_chart=level_chart,
                  ilvl_chart=ilvl_chart, professions=state.get("professions") or {},
                  mounts=state.get("mounts"), achievements=state.get("achievements"),
                  honorable_kills=state.get("honorable_kills"), can_manage=can_manage_character(request, char),
                  activity=insights.activity_totals(events), activity_state=state,
                  xp=xp_progress(char.level, state.get("experience")), level_has_launch=level_has_launch, ilvl_has_launch=ilvl_has_launch,
                  boss_totals={key: sum(row["count"] for row in state[key].values()) if state.get(key) is not None else None
                               for key in ("dungeon_encounters", "raid_encounters")})


@router.get("/perso/{char_id}/guilde", response_class=HTMLResponse)
async def guild_page(request: Request, char_id: int):
    factions = selected_factions(request)
    char, slug, tracked, movements, accounts, main_character_ids = await run_in_threadpool(_guild_data, char_id)
    bz = request.app.state.worker.bz
    guild = await guilds.fetch_guild(bz, slug) if bz and slug and bz.region == char.region else guilds.guild_details(None, None, None, None)
    return await run_in_threadpool(render, request, "guild.html", char=char, guild=guild, tracked=faction_characters(tracked, factions), movements=movements,
                  guild_visible=bool(faction_characters([char], factions)),
                  **faction_controls(factions), main_character_ids=main_character_ids,
                  player_groups=_squad_players(faction_characters(tracked, factions), accounts),
                  tracked_by_slug={member.slug: member for member in tracked})



def _guild_data(char_id: int):
    with SessionLocal() as db:
        char = db.get(Character, char_id)
        if not char or not char.guild:
            raise HTTPException(404, "Aucune guilde connue pour ce personnage.")
        slug = guilds.guild_slug(char)
        candidates = db.scalars(select(Character).where(Character.region == char.region, Character.guild != "")).all()
        tracked = [member for member in candidates if guilds.guild_slug(member) == slug]
        movements = guilds.roster_movements(db, char.region, slug)
        account_ids = {member.account_id for member in tracked if member.account_id is not None}
        accounts = db.scalars(select(Account).where(Account.id.in_(account_ids))).all()
        main_character_ids = {cid for account in accounts for cid in account.main_ids}
    return char, slug, tracked, movements, accounts, main_character_ids


# --- Actions -------------------------------------------------------------------------------------

@router.post("/persos")
async def add_character(request: Request, prenom: str = Form(""), nom: str = Form(""), joueur: str = Form(""),
                        csrf: str = Form("")):
    require_admin(request)
    check_csrf(request, csrf)
    name, surname = prenom.strip(), nom.strip()
    if name and not surname and " " in name:  # « Mars Blackmon » collé dans le premier champ
        name, surname = split_slug(name)
    errors = {}
    if not name:
        errors["prenom"] = "Indique le prénom du perso."
    if not surname:
        errors["nom"] = "Indique le nom du perso : sur Forever, chaque perso a un prénom et un nom."
    if errors:
        request.session["add_form"] = {"errors": errors, "prenom": prenom[:40], "nom": nom[:40], "joueur": joueur[:40]}
        return back("/administration")
    slug = character_slug(name, surname)
    with SessionLocal() as db:
        existing = db.scalars(select(Character).where(Character.region == settings.region,
                                                      Character.slug == slug)).first()
        if existing:
            flash(request, f"{existing.display_name} fait déjà partie de la squad.", "info")
            return back(f"/perso/{existing.id}")
        char = Character(region=settings.region, slug=slug, name=name[:1].upper() + name[1:], surname=surname,
                         player=joueur.strip()[:40], state={})
        removed = dict((kv_get(db, "removed_characters") or {}).get("items", {}))
        if removed.pop(f"{settings.region}:{slug}", None):
            kv_set(db, "removed_characters", {"items": removed})
        db.add(char)
        db.commit()
        char_id = char.id
    await request.app.state.worker.refresh_one(char_id)
    flash(request, f"{name} {surname} a rejoint la squad.")
    return back(f"/perso/{char_id}")


@router.post("/perso/{char_id}/rafraichir")
async def refresh_character_route(request: Request, char_id: int, csrf: str = Form("")):
    check_csrf(request, csrf)
    await request.app.state.worker.refresh_one(char_id)
    flash(request, "Données mises à jour.")
    return back(f"/perso/{char_id}")


@router.post("/perso/{char_id}/joueur")
async def set_player(request: Request, char_id: int, joueur: str = Form(""), csrf: str = Form("")):
    check_csrf(request, csrf)
    with SessionLocal() as db:
        char = require_character_access(request, db.get(Character, char_id))
        char.player = joueur.strip()[:40]
        db.commit()
    flash(request, "Joueur mis à jour.")
    return back(f"/perso/{char_id}")


@router.post("/perso/{char_id}/supprimer")
async def delete_character(request: Request, char_id: int, csrf: str = Form("")):
    require_admin(request)
    check_csrf(request, csrf)
    with SessionLocal() as db:
        char = db.get(Character, char_id)
        if char is None:
            raise HTTPException(404, "Personnage introuvable.")
        name = char.display_name
        if char.account_id is not None:
            account = db.get(Account, char.account_id, with_for_update=True)
            if account and char.id in account.main_ids:
                account.main_characters = {
                    side: cid for side, cid in (account.main_characters or {}).items() if cid != char.id
                }
                if account.main_character_id == char.id:
                    account.main_character_id = next(iter(account.main_characters.values()), None)
            today = utcnow().astimezone(ZoneInfo(settings.timezone)).date()
            availability = db.get(EveningAvailability, (today, char.account_id))
            if availability and char_id in availability.character_ids:
                remaining = [cid for cid in availability.character_ids if cid != char_id]
                if remaining:
                    availability.character_ids = remaining
                else:
                    db.delete(availability)
        for signup in db.scalars(select(MissionSignup).where(MissionSignup.character_id == char.id)):
            db.delete(signup)
        removed = dict((kv_get(db, "removed_characters") or {}).get("items", {}))
        removed[f"{char.region}:{char.slug}"] = True
        kv_set(db, "removed_characters", {"items": removed})
        db.delete(char)
        db.commit()
        flash(request, f"{name} a quitté la squad (historique supprimé).")
    return back("/administration")

# --- Réglages de la squad : objectif et groupes ---------------------------------------------------

@router.post("/reglages/objectif")
async def set_goal(request: Request, niveau: str = Form(""), echeance: str = Form(""), csrf: str = Form("")):
    require_admin(request)
    check_csrf(request, csrf)
    try:
        target = int(niveau)
        deadline = date.fromisoformat(echeance) if echeance else None
    except ValueError:
        flash(request, "Objectif invalide : indique un niveau entre 2 et 60 et une date valide.", "error")
        return back("/administration")
    with SessionLocal() as db:
        squad.set_goal(db, target, deadline)
        db.commit()
    flash(request, f"Objectif enregistré : niveau {max(2, min(target, insights.MAX_LEVEL))}"
                   + (f" pour le {deadline.strftime('%d/%m/%Y')}." if deadline else "."))
    return back("/administration")


@router.post("/groupes")
async def save_group(request: Request, csrf: str = Form(""), nom: str = Form(""), groupe: str = Form("")):
    require_admin(request)
    check_csrf(request, csrf)
    form = await request.form()
    members = [int(v) for v in form.getlist("membres") if str(v).isdigit()]
    if not nom.strip() or len(members) < 2:
        flash(request, "Un groupe a besoin d'un nom et d'au moins deux persos.", "error")
        return back("/administration")
    with SessionLocal() as db:
        squad.save_group(db, nom, members, groupe or None)
        db.commit()
    flash(request, f"Groupe « {nom.strip()[:40]} » enregistré. Il apparaît en tête de « Ce soir ».")
    return back("/administration")


@router.post("/groupes/{group_id}/supprimer")
async def delete_group(request: Request, group_id: str, csrf: str = Form("")):
    require_admin(request)
    check_csrf(request, csrf)
    with SessionLocal() as db:
        squad.delete_group(db, group_id)
        db.commit()
    flash(request, "Groupe supprimé.")
    return back("/administration")


# --- Objectifs et inscriptions ------------------------------------------------------------------

def mission_account(db, request: Request) -> int:
    account_id = request.session.get("account_id")
    if account_id is None or db.get(Account, account_id) is None:
        raise HTTPException(403, "Connecte ton compte Battle.net pour participer aux objectifs.")
    return account_id


@router.post("/disponibilite")
async def save_availability(request: Request, statut: str = Form(""), role: str = Form("flex"),
                            persos: list[int] = Form([]), csrf: str = Form(""), action: str = Form("")):
    check_csrf(request, csrf)
    today = utcnow().astimezone(ZoneInfo(settings.timezone)).date()
    with SessionLocal() as db:
        account_id = mission_account(db, request)
        if action == "withdraw":
            row = db.get(EveningAvailability, (today, account_id))
            if row is not None:
                db.delete(row)
                db.commit()
            return back("/#ce-soir")
        if statut not in expedition.AVAILABILITY or role not in squad.MISSION_ROLES:
            raise HTTPException(400, "Disponibilité invalide.")
        ids = list(dict.fromkeys(persos)) if statut != "no" else []
        if action == "switch" and statut == "yes":
            ids = list(db.scalars(select(Character.id).where(Character.account_id == account_id)))
        if statut != "no" and not ids:
            flash(request, "Choisis au moins un personnage pour ce soir.", "error")
            return back("/#ce-soir")
        if ids and set(db.scalars(select(Character.id).where(Character.id.in_(ids), Character.account_id == account_id))) != set(ids):
            raise HTTPException(403, "Choisis les personnages de ton compte.")
        row = db.get(EveningAvailability, (today, account_id))
        if row is None:
            row = EveningAvailability(day=today, account_id=account_id)
            db.add(row)
        row.status, row.role, row.character_ids = statut, role, ids
        db.commit()
    return back("/#ce-soir")


def _map_context(missions, zone: str = "", repere: str = "") -> dict:
    points = worldmap.points()
    zones = sorted({point["zone"] for point in points})
    selected = next((point for point in points if point["key"] == repere), None)
    active_zone = selected["zone"] if selected else zone if zone in zones else worldmap.ZONES["deadmines"]
    mob_counts = {name: sum(point["kind"] == "mob" and point["zone"] == name for point in points) for name in zones}
    objectives = {}
    for mission in missions:
        if mission.instance_key:
            objectives.setdefault(mission.instance_key, []).append(mission)
    return dict(points=points, zones=zones, active_zone=active_zone, selected=selected, kinds=worldmap.KINDS,
                backgrounds=worldmap.map_backgrounds(), mob_counts=mob_counts, map_objectives=objectives)


@router.get("/carte", response_class=HTMLResponse)
async def world_map(request: Request, zone: str = "", repere: str = ""):
    return await run_in_threadpool(_world_map, request, zone, repere)


def _world_map(request: Request, zone: str = "", repere: str = ""):
    with SessionLocal() as db:
        missions = db.scalars(select(SquadMission).where(SquadMission.completed_at.is_(None))).all()
    return render(request, "world_map.html", **_map_context(missions, zone, repere))


@router.get("/objectifs/{mission_id}/preparation")
async def preparation_page(request: Request, mission_id: int):
    return await run_in_threadpool(_preparation_page, request, mission_id)


def _preparation_page(request: Request, mission_id: int):
    account_id = request.session.get("account_id")
    with SessionLocal() as db:
        mission = db.get(SquadMission, mission_id)
        if mission is None:
            raise HTTPException(404, "Sortie introuvable.")
        signups = expedition.mission_signups(db, mission_id)
        checks = expedition.preparation_checks(mission)
        saved = {(r.account_id, r.character_id): r.checks for r in db.scalars(select(MissionPreparation)
                 .where(MissionPreparation.mission_id == mission_id))}
        people = [{"signup": row, "checks": [key for key in saved.get((row.account_id, row.character_id), []) if key in dict(checks)],
                   "quest": expedition.quest_status(row.character, mission.instance_key)} for row in signups]
        own = next((person for person in people if person["signup"].account_id == account_id), None)
        return render(request, "preparation.html", mission=mission, people=people, own=own, checks=checks,
                      roles=squad.MISSION_ROLES, instance=INSTANCE_CATALOG.get(mission.instance_key), map_zone=worldmap.ZONES.get(mission.instance_key))


@router.post("/objectifs/{mission_id}/preparation")
async def save_preparation(request: Request, mission_id: int, checks: list[str] = Form([]), csrf: str = Form("")):
    check_csrf(request, csrf)
    with SessionLocal() as db:
        account_id = mission_account(db, request)
        mission = db.get(SquadMission, mission_id, with_for_update=True)
        signup = db.get(MissionSignup, (mission_id, account_id))
        if not mission or mission.completed_at or not signup:
            raise HTTPException(403, "Inscris-toi à une sortie ouverte pour confirmer ta préparation.")
        allowed = dict(expedition.preparation_checks(mission))
        if not set(checks) <= allowed.keys():
            raise HTTPException(400, "Étape de préparation invalide.")
        key = (mission_id, account_id, signup.character_id)
        row = db.get(MissionPreparation, key)
        if row is None:
            row = MissionPreparation(mission_id=mission_id, account_id=account_id, character_id=signup.character_id)
            db.add(row)
        row.checks = list(dict.fromkeys(checks))
        db.commit()
    return back(f"/objectifs/{mission_id}/preparation")


@router.get("/objectifs/{mission_id}/recit")
async def mission_story(request: Request, mission_id: int):
    return await run_in_threadpool(_mission_story, request, mission_id)


def _mission_story(request: Request, mission_id: int):
    account_id = request.session.get("account_id")
    with SessionLocal() as db:
        mission = db.get(SquadMission, mission_id)
        if not mission or not mission.completed_at:
            raise HTTPException(404, "Cette sortie n’est pas encore dans le journal.")
        signups = expedition.mission_signups(db, mission_id)
        can_contribute = account_id == mission.creator_id or any(row.account_id == account_id for row in signups)
        memories = db.execute(select(MissionMemory.id, MissionMemory.author, MissionMemory.author_id, MissionMemory.at,
                                     MissionMemory.note, MissionMemory.image.is_not(None).label("has_image"),
                                     Event.text.label("event_text"), Event.at.label("event_at"), MissionMemory.event_id)
                              .outerjoin(Event, Event.id == MissionMemory.event_id)
                              .where(MissionMemory.mission_id == mission_id)
                              .order_by(MissionMemory.at)).all()
        candidates = []
        if can_contribute:
            linked = set(db.scalars(select(MissionMemory.event_id).where(MissionMemory.event_id.is_not(None))))
            candidates = [e for e in expedition.story_candidates(db, mission, signups) if e.id not in linked]
        return render(request, "mission_story.html", mission=mission, signups=signups, memories=memories,
                      candidates=candidates, can_contribute=can_contribute, account_id=account_id)


@router.post("/objectifs/{mission_id}/recit")
async def add_memory(request: Request, mission_id: int, note: str = Form(""), event_id: int = Form(0),
                     capture: UploadFile | None = File(None), csrf: str = Form("")):
    check_csrf(request, csrf)
    account_id = request.session.get("account_id")
    note = note.strip()
    with SessionLocal() as db:
        mission = db.get(SquadMission, mission_id)
        if not mission or not mission.completed_at:
            raise HTTPException(404, "Sortie terminée introuvable.")
        if account_id is None or (account_id != mission.creator_id and db.get(MissionSignup, (mission_id, account_id)) is None):
            raise HTTPException(403, "Seuls l’organisateur et les inscrits peuvent compléter ce récit.")
    try:
        image = photos.process(await capture.read(photos.MAX_UPLOAD_BYTES + 1), screenshot=True) if capture and capture.filename else None
    except ValueError as exc:
        flash(request, str(exc), "error")
        return back(f"/objectifs/{mission_id}/recit")
    if len(note) > 500 or not (note or event_id or image):
        flash(request, "Ajoute une note, une capture ou un événement.", "error")
        return back(f"/objectifs/{mission_id}/recit")
    with SessionLocal() as db:
        account_id = mission_account(db, request)
        mission = db.get(SquadMission, mission_id, with_for_update=True)
        signups = expedition.mission_signups(db, mission_id)
        signup = next((row for row in signups if row.account_id == account_id), None)
        if not mission or not mission.completed_at or (account_id != mission.creator_id and signup is None):
            raise HTTPException(403, "Ce récit ne peut pas être modifié par ce compte.")
        if event_id and event_id not in {e.id for e in expedition.story_candidates(db, mission, signups)}:
            raise HTTPException(400, "Cet événement ne fait pas partie des relevés proposés pour la sortie.")
        if len(db.scalars(select(MissionMemory.id).where(MissionMemory.mission_id == mission_id).limit(50)).all()) >= 50:
            flash(request, "Ce récit contient déjà 50 souvenirs.", "error")
            return back(f"/objectifs/{mission_id}/recit")
        author = signup.character.display_name if signup else db.get(Account, account_id).battletag.split("#")[0]
        db.add(MissionMemory(mission_id=mission_id, author_id=account_id, author=author[:80],
                             note=note, image=image, event_id=event_id or None))
        try:
            db.commit()
        except IntegrityError:
            db.rollback()
            flash(request, "Cet événement est déjà rattaché à une sortie.", "error")
    return back(f"/objectifs/{mission_id}/recit")


@router.post("/objectifs/{mission_id}/recit/{memory_id}/retirer")
async def remove_memory(request: Request, mission_id: int, memory_id: int, csrf: str = Form("")):
    check_csrf(request, csrf)
    with SessionLocal() as db:
        account_id = mission_account(db, request)
        memory = db.get(MissionMemory, memory_id)
        mission = db.get(SquadMission, mission_id)
        if not memory or not mission or memory.mission_id != mission_id:
            raise HTTPException(404, "Souvenir introuvable.")
        if account_id not in (memory.author_id, mission.creator_id):
            raise HTTPException(403, "Ce souvenir appartient à une autre personne.")
        db.delete(memory)
        db.commit()
    return back(f"/objectifs/{mission_id}/recit")


@router.get("/objectifs/{mission_id}/recit/{memory_id}/capture")
async def memory_image(mission_id: int, memory_id: int):
    return await run_in_threadpool(_memory_image, mission_id, memory_id)


def _memory_image(mission_id: int, memory_id: int):
    with SessionLocal() as db:
        memory = db.get(MissionMemory, memory_id)
        if not memory or memory.mission_id != mission_id or not memory.image:
            raise HTTPException(404, "Capture introuvable.")
        return Response(memory.image, media_type="image/webp", headers={"Cache-Control": "private, max-age=300"})


@router.post("/objectifs")
async def create_mission(request: Request, titre: str = Form(""), type_objectif: str = Form(""),
                         date_prevue: str = Form(""), effectif: int = Form(5), niveau: int = Form(1),
                         notes: str = Form(""), csrf: str = Form(""), objectif: int = Form(0),
                         instance_key: str = Form(""), suggestion_side: str = Form(""),
                         suggestion_mode: str = Form(""), suggestion_priority: str = Form("group")):
    check_csrf(request, csrf)
    try:
        starts_at = datetime.fromisoformat(date_prevue) if date_prevue else None
        if starts_at is not None:
            if starts_at.tzinfo is not None:
                raise ValueError
            starts_at = starts_at.replace(tzinfo=ZoneInfo(settings.timezone)).astimezone(utcnow().tzinfo)
    except (ValueError, OverflowError):
        flash(request, "Choisis une date et une heure valides.", "error")
        return back("/#ce-soir")
    instance = INSTANCE_CATALOG.get(instance_key)
    if suggestion_side:
        if objectif or not instance or instance.kind != "dungeon" or suggestion_priority not in expedition.PREFERENCES:
            flash(request, "Cette proposition n’est plus disponible.", "error")
            return back("/#ce-soir")
        if starts_at is not None and starts_at <= utcnow():
            flash(request, "Choisis une heure de départ à venir pour cette sortie.", "error")
            return back("/#ce-soir")
        effectif, niveau = instance.size, instance.level
    if instance_key and instance is None:
        raise HTTPException(400, "Cette instance n’est pas dans le catalogue.")
    if instance:
        titre = titre.strip() or instance.name
        type_objectif = instance.kind
    if (not titre.strip() or len(titre.strip()) > 80 or len(notes.strip()) > 320 or
            type_objectif not in squad.MISSION_KINDS or not 2 <= effectif <= 40 or not 1 <= niveau <= insights.MAX_LEVEL):
        flash(request, "Vérifie le titre, le type, le niveau et l’effectif de l’objectif.", "error")
        return back("/#ce-soir")
    with SessionLocal() as db:
        account_id = mission_account(db, request)
        if objectif:
            mission = db.get(SquadMission, objectif, with_for_update=True)
            if mission is None or mission.completed_at is not None:
                raise HTTPException(404, "Cet objectif n’est plus ouvert.")
            if mission.creator_id != account_id:
                raise HTTPException(403, "Seul le créateur peut modifier cet objectif.")
        else:
            mission = SquadMission(creator_id=account_id)
            if suggestion_side:
                db.get(Account, account_id, with_for_update=True)
                existing = db.scalar(select(SquadMission.id).where(
                    SquadMission.creator_id == account_id, SquadMission.instance_key == instance_key,
                    SquadMission.starts_at == starts_at, SquadMission.completed_at.is_(None)))
                if existing is not None:
                    return back(f"/#mission-title-{existing}")
                today = utcnow().astimezone(ZoneInfo(settings.timezone)).date()
                rows = db.scalars(select(EveningAvailability).where(EveningAvailability.day == today)).all()
                ideas = expedition.evening_suggestions(rows, leaderboard(db), suggestion_priority)
                idea = next((i for i in ideas if i["instance"].key == instance_key
                             and i["side"] == suggestion_side and i["mode"] == suggestion_mode), None)
                if idea is None:
                    flash(request, "Les disponibilités ont changé. Choisis une suggestion à jour.", "error")
                    return back("/#ce-soir")
                mission.proposed_lineup = {
                    str(slot.character.account_id): {"character_id": slot.character.id, "role": slot.role}
                    for slot in idea["team"] if slot
                }
            db.add(mission)
        if objectif and mission.instance_key != instance_key:
            mission.proposed_lineup = None
        mission.instance_key = instance.key if instance else None
        mission.title, mission.kind, mission.notes = titre.strip(), type_objectif, notes.strip()
        mission.starts_at, mission.target_size, mission.min_level = starts_at, effectif, niveau
        db.commit()
    flash(request, "Objectif mis à jour." if objectif else "Objectif publié dans « Ce soir ».")
    return back(f"/#mission-title-{mission.id}" if suggestion_side else "/#ce-soir")


@router.post("/objectifs/{mission_id}/participation")
async def mission_participation(request: Request, mission_id: int, personnage: int = Form(0),
                                role: str = Form("flex"), action: str = Form("inscrire"), csrf: str = Form("")):
    check_csrf(request, csrf)
    with SessionLocal() as db:
        account_id = mission_account(db, request)
        mission = db.get(SquadMission, mission_id, with_for_update=True)
        if mission is None or mission.completed_at is not None:
            raise HTTPException(404, "Cet objectif n’est plus ouvert.")
        signup = db.get(MissionSignup, (mission_id, account_id))
        if action == "retirer":
            if signup:
                db.delete(signup)
        elif action == "inscrire" and role in squad.MISSION_ROLES:
            char = db.get(Character, personnage)
            if char is None or char.account_id != account_id:
                raise HTTPException(403, "Choisis un personnage de ton compte.")
            if signup:
                signup.character_id, signup.role = char.id, role
            else:
                db.add(MissionSignup(mission_id=mission_id, account_id=account_id, character_id=char.id, role=role))
        else:
            raise HTTPException(400, "Participation invalide.")
        db.commit()
    flash(request, "Participation retirée." if action == "retirer" else "Participation enregistrée.")
    return back("/#ce-soir")


@router.post("/objectifs/{mission_id}/supprimer")
async def delete_mission(request: Request, mission_id: int, csrf: str = Form("")):
    require_admin(request)
    check_csrf(request, csrf)
    with SessionLocal() as db:
        mission = db.get(SquadMission, mission_id, with_for_update=True)
        if mission is None:
            raise HTTPException(404, "Objectif introuvable.")
        for model in (MissionMemory, MissionPreparation, MissionSignup):
            db.execute(delete(model).where(model.mission_id == mission_id))
        db.delete(mission)
        db.commit()
    flash(request, "Objectif supprimé.")
    return back("/administration#admin-objectifs")


@router.post("/objectifs/{mission_id}/terminer")
async def complete_mission(request: Request, mission_id: int, csrf: str = Form("")):
    check_csrf(request, csrf)
    with SessionLocal() as db:
        account_id = mission_account(db, request)
        mission = db.get(SquadMission, mission_id, with_for_update=True)
        if mission is None:
            raise HTTPException(404, "Objectif introuvable.")
        if mission.creator_id != account_id:
            raise HTTPException(403, "Seul le créateur peut terminer cet objectif.")
        if mission.completed_at is None:
            mission.completed_at = utcnow()
            db.commit()
    flash(request, "Objectif marqué comme terminé.")
    return back("/#ce-soir")


# --- Photos de profil (par joueur, partagées par tous ses persos) --------------------------------

@router.post("/perso/{char_id}/photo")
async def upload_photo(request: Request, char_id: int, photo: UploadFile | None = File(None), csrf: str = Form(""),
                       zoom: float = Form(1.0), pos_x: float = Form(50), pos_y: float = Form(50)):
    check_csrf(request, csrf)
    with SessionLocal() as db:
        char = require_character_access(request, db.get(Character, char_id))
        key = photos.character_key(char)
        if not key:
            flash(request, "Indique d'abord le joueur derrière ce perso : la photo appartient au joueur.", "error")
            return back(f"/perso/{char_id}#photo")
        try:
            if photo is None or not photo.filename:
                raise ValueError("Choisis une image avant d'envoyer.")
            image = photos.process(await photo.read(photos.MAX_UPLOAD_BYTES + 1), zoom, pos_x / 100, pos_y / 100)
        except ValueError as exc:
            flash(request, str(exc), "error")
            return back(f"/perso/{char_id}#photo")
        row = db.get(PlayerPhoto, key)
        if row:
            row.image, row.updated_at = image, utcnow()
        else:
            db.add(PlayerPhoto(key=key, image=image))
        db.commit()
        photos.refresh(db)
        flash(request, "Photo enregistrée sur les persos du même joueur.")
    return back(f"/perso/{char_id}")


@router.post("/perso/{char_id}/photo/supprimer")
async def delete_photo(request: Request, char_id: int, csrf: str = Form("")):
    check_csrf(request, csrf)
    with SessionLocal() as db:
        char = require_character_access(request, db.get(Character, char_id))
        row = db.get(PlayerPhoto, photos.character_key(char))
        if row:
            db.delete(row)
            db.commit()
            photos.refresh(db)
            flash(request, "Photo retirée.")
    return back(f"/perso/{char_id}")


@router.get("/photo/account/{account_id}")
async def account_photo(account_id: int) -> Response:
    return await run_in_threadpool(_account_photo, account_id)


def _account_photo(account_id: int) -> Response:
    return photo_response(f"account/{account_id}")


@router.get("/photo/{key}")
async def player_photo(key: str) -> Response:
    return await run_in_threadpool(_player_photo, key)


def _player_photo(key: str) -> Response:
    return photo_response(photos.player_key(key))


def photo_response(key: str) -> Response:
    with SessionLocal() as db:
        row = db.get(PlayerPhoto, key)
    if not row:
        raise HTTPException(404, "Pas de photo pour ce joueur.")
    # L'URL change à chaque nouvelle photo (?v=...) : on peut la mettre en cache longtemps.
    return Response(row.image, media_type="image/webp",
                    headers={"Cache-Control": "private, max-age=31536000, immutable"})


@router.post("/recap/envoyer")
async def send_recap(request: Request, csrf: str = Form("")):
    require_admin(request)
    check_csrf(request, csrf)
    await request.app.state.worker.send_recap_now()
    flash(request, "Récap envoyé sur le canal configuré." if request.app.state.worker.notifier.enabled
           else "Aucun canal configuré : le récap a été affiché dans les logs du serveur.", "info")
    return back("/administration")


# --- Connexion Battle.net (ajoute automatiquement ses persos Forever) ----------------------------

@router.get("/auth/battlenet")
async def battlenet_login(request: Request, suite: str = "", automatique: int = 0):
    worker = request.app.state.worker
    if not automatique:
        request.session.pop("oauth_auto_return", None)
        request.session.pop("oauth_auto_battle_id", None)
    return_to = "/compte" if is_authenticated(request) else "/connexion"
    if not settings.battlenet_login_enabled or not worker.bz:
        flash(request, "La connexion Battle.net n'est pas configurée (PUBLIC_URL et identifiants API).", "error")
        return back(return_to)
    state = secrets.token_urlsafe(16)
    request.session["oauth_state"] = state
    request.session["oauth_map_destination"] = suite if suite.startswith(("/?repere=", "/carte?repere=")) else ""
    return RedirectResponse(worker.bz.authorize_url(settings.oauth_redirect_uri, state), status_code=302)


@router.get("/auth/callback")
async def battlenet_callback(request: Request, code: str = "", state: str = "", error: str = ""):
    worker = request.app.state.worker
    direct_login = not is_authenticated(request)
    automatic_return = request.session.pop("oauth_auto_return", "")
    expected_battle_id = request.session.pop("oauth_auto_battle_id", None)
    return_to = automatic_return or ("/connexion" if direct_login else "/compte")
    expected_state = request.session.pop("oauth_state", "")
    map_destination = request.session.pop("oauth_map_destination", "")
    if error or not code or not expected_state or not hmac.compare_digest(
        state.encode("utf-8"), expected_state.encode("utf-8")
    ) or not settings.battlenet_login_enabled or not worker.bz:
        flash(request, "Connexion Battle.net annulée ou expirée.", "error")
        return back(return_to)
    try:
        token = await worker.bz.exchange_code(code, settings.oauth_redirect_uri)
        info = await worker.bz.userinfo(token["access_token"])
    except BlizzardError as exc:
        log.warning("OAuth Battle.net : %s", exc)
        message = (str(exc) if isinstance(exc, BlizzardCredentialsError)
                   else f"Battle.net a refusé la connexion ({exc}).")
        flash(request, message, "error")
        return back(return_to)

    if expected_battle_id is not None and int(info["id"]) != expected_battle_id:
        flash(request, "Le navigateur est connecté à un autre compte Battle.net. Reconnecte ton compte depuis Mes personnages pour détecter tes nouveaux persos.", "error")
        return back(return_to)

    try:
        entries = await worker.bz.account_characters(token["access_token"])
    except BlizzardError as exc:
        log.warning("Liste des persos du compte : %s", exc)
        entries = None

    with SessionLocal() as db:
        account = db.scalars(select(Account).where(Account.battle_id == int(info["id"]))).first()
        if not account:
            account = Account(battle_id=int(info["id"]), battletag=info.get("battletag", "Inconnu"))
            db.add(account)
        account.battletag = info.get("battletag", account.battletag)
        db.flush()
        added = -1
        if entries is not None:
            added = apply_account_characters(db, worker.bz.region, account, entries, add_missing=True,
                                             reimport_removed=not direct_login and not automatic_return)
        db.commit()
        photos.refresh(db)
    worker.remember_user_token(account.battle_id, token["access_token"], int(token.get("expires_in", 86400)))
    factions = request.session.get("factions")
    request.session.clear()
    request.session.update(auth=True, account_id=account.id, auto_oauth_at=utcnow().timestamp())
    if factions is not None:
        request.session["factions"] = factions
    if added >= 0:
        worker.trigger_cycle()
    if automatic_return:
        if added > 0:
            flash(request, f"{added} nouveau(x) personnage(s) détecté(s) automatiquement.")
        elif entries is None:
            flash(request, "Battle.net est reconnecté. La détection des nouveaux personnages sera retentée automatiquement.", "info")
        return back(automatic_return)
    if added > 0:
        flash(request, f"Compte lié : {added} perso(s) Forever ajouté(s). Leur progression et les nouveaux personnages seront détectés automatiquement.")
    elif added == 0:
        flash(request, "Compte lié. Aucun nouveau perso : ils sont déjà suivis, ou pas encore niveau 10.", "info")
    else:
        flash(request, "Compte lié, mais Battle.net ne renvoie pas encore tes persos Forever. Relance la synchronisation dans Mes personnages.", "error")
    return back(map_destination or "/compte")


@router.get("/healthz")
async def healthz() -> Response:
    return Response("ok", media_type="text/plain")
