"""Bounded chart reads backed by exact, durable daily snapshot summaries."""

from collections import OrderedDict, defaultdict
from datetime import timedelta
from threading import RLock
from time import monotonic

from sqlalchemy import BigInteger, case, cast, extract, func, or_, union_all
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert

from .db import SessionLocal, Snapshot, SnapshotDay, kv_get, kv_set, select, utcnow
from .ui import FOREVER_LAUNCH, _aware

ROLLUP_KEY = "snapshot_daily_rollup_v1"
MAX_CHART_POINTS = 240
_chart_cache = OrderedDict()
_cache_lock = RLock()


def update_daily_history(db, snapshots):
    rows = {}
    for snap in snapshots:
        at = _aware(snap.taken_at)
        if at < FOREVER_LAUNCH:
            continue
        key = (snap.character_id, at.date())
        row = rows.setdefault(key, {
            "character_id": snap.character_id, "day": at.date(),
            "first_at": at, "last_at": at, "first_id": snap.id, "last_id": snap.id,
            "level_min": None, "level_max": None, "level_min_id": None, "level_max_id": None,
            "ilvl_min": None, "ilvl_max": None, "ilvl_min_id": None, "ilvl_max_id": None,
        })
        if (at, snap.id) < (row["first_at"], row["first_id"]):
            row.update(first_at=at, first_id=snap.id)
        if (at, snap.id) > (row["last_at"], row["last_id"]):
            row.update(last_at=at, last_id=snap.id)
        for field in ("level", "ilvl"):
            value = getattr(snap, field)
            if value is None or value <= 0:
                continue
            if row[field + "_min"] is None or value < row[field + "_min"]:
                row[field + "_min"], row[field + "_min_id"] = value, snap.id
            if row[field + "_max"] is None or value > row[field + "_max"]:
                row[field + "_max"], row[field + "_max_id"] = value, snap.id
    insert = pg_insert if db.get_bind().dialect.name == "postgresql" else sqlite_insert
    # Small batches stay within SQLite's bound-parameter limit.
    values = list(rows.values())
    for offset in range(0, len(values), 40):
        statement = insert(SnapshotDay).values(values[offset:offset + 40])
        incoming = statement.excluded
        first = or_(incoming.first_at < SnapshotDay.first_at,
                    (incoming.first_at == SnapshotDay.first_at) & (incoming.first_id < SnapshotDay.first_id))
        last = or_(incoming.last_at > SnapshotDay.last_at,
                   (incoming.last_at == SnapshotDay.last_at) & (incoming.last_id > SnapshotDay.last_id))
        updates = {
            "first_at": case((first, incoming.first_at), else_=SnapshotDay.first_at),
            "first_id": case((first, incoming.first_id), else_=SnapshotDay.first_id),
            "last_at": case((last, incoming.last_at), else_=SnapshotDay.last_at),
            "last_id": case((last, incoming.last_id), else_=SnapshotDay.last_id),
        }
        for field in ("level", "ilvl"):
            for extreme, operator in (("min", "lt"), ("max", "gt")):
                name = field + "_" + extreme
                old, new = getattr(SnapshotDay, name), getattr(incoming, name)
                comparison = new < old if operator == "lt" else new > old
                replace = new.is_not(None) & or_(old.is_(None), comparison)
                updates[name] = case((replace, new), else_=old)
                updates[name + "_id"] = case((replace, getattr(incoming, name + "_id")),
                                             else_=getattr(SnapshotDay, name + "_id"))
        db.execute(statement.on_conflict_do_update(
            index_elements=["character_id", "day"], set_=updates))


def backfill_daily_history():
    """Resumable background rebuild. Existing raw snapshots remain intact."""
    with SessionLocal() as db:
        progress = kv_get(db, ROLLUP_KEY) or {}
        if progress.get("complete"):
            return
        cursor = progress.get("last_id", 0)
        while True:
            batch = db.execute(select(
                Snapshot.id, Snapshot.character_id, Snapshot.taken_at, Snapshot.level, Snapshot.ilvl
            ).where(Snapshot.id > cursor).order_by(Snapshot.id).limit(5000)).all()
            if not batch:
                kv_set(db, ROLLUP_KEY, {"last_id": cursor, "complete": True})
                db.commit()
                return
            update_daily_history(db, batch)
            cursor = batch[-1].id
            kv_set(db, ROLLUP_KEY, {"last_id": cursor, "complete": False})
            db.commit()


def chart_history(db, character_ids, now=None):
    """Return original observations, with at most 240 samples per character."""
    ids = list(character_ids)
    if not ids:
        return {}
    now = now or utcnow()
    periods = MAX_CHART_POINTS // 6
    span = max(1.0, (now - FOREVER_LAUNCH).total_seconds() / (periods - 1))
    ready = (kv_get(db, ROLLUP_KEY) or {}).get("complete", False)
    if ready:
        source = SnapshotDay
        bucket = cast(func.floor((extract("epoch", source.first_at) - FOREVER_LAUNCH.timestamp()) / span), BigInteger)
        bounds = select(
            source.character_id, bucket.label("bucket"),
            func.min(source.first_at).label("first_at"), func.max(source.last_at).label("last_at"),
            func.min(source.level_min).label("level_min"), func.max(source.level_max).label("level_max"),
            func.min(source.ilvl_min).label("ilvl_min"), func.max(source.ilvl_max).label("ilvl_max"),
        ).where(source.character_id.in_(ids)).group_by(source.character_id, bucket).cte("history_bounds")
        candidates = [
            func.min(case((source.first_at == bounds.c.first_at, source.first_id))).label("first_id"),
            func.max(case((source.last_at == bounds.c.last_at, source.last_id))).label("last_id"),
        ]
        for field in ("level_min", "level_max", "ilvl_min", "ilvl_max"):
            candidates.append(func.min(case((getattr(source, field) == getattr(bounds.c, field),
                                              getattr(source, field + "_id")))).label(field + "_id"))
    else:
        source = Snapshot
        bucket = cast(func.floor((extract("epoch", source.taken_at) - FOREVER_LAUNCH.timestamp()) / span), BigInteger)
        bounds = select(
            source.character_id, bucket.label("bucket"),
            func.min(source.taken_at).label("first_at"), func.max(source.taken_at).label("last_at"),
            func.min(case((source.level > 0, source.level))).label("level_min"),
            func.max(case((source.level > 0, source.level))).label("level_max"),
            func.min(case((source.ilvl > 0, source.ilvl))).label("ilvl_min"),
            func.max(case((source.ilvl > 0, source.ilvl))).label("ilvl_max"),
        ).where(source.character_id.in_(ids), source.taken_at >= FOREVER_LAUNCH,
                source.taken_at <= now).group_by(source.character_id, bucket).cte("history_bounds")
        candidates = [
            func.min(case((source.taken_at == bounds.c.first_at, source.id))).label("first_id"),
            func.max(case((source.taken_at == bounds.c.last_at, source.id))).label("last_id"),
        ]
        for field, column in (("level_min", source.level), ("level_max", source.level),
                              ("ilvl_min", source.ilvl), ("ilvl_max", source.ilvl)):
            candidates.append(func.min(case((column == getattr(bounds.c, field), source.id))).label(field + "_id"))
    picked = select(*candidates).select_from(source).join(bounds, (source.character_id == bounds.c.character_id)
                                    & (bucket == bounds.c.bucket)).group_by(
                                        source.character_id, bucket).cte("history_picked")
    chosen = union_all(*(select(column) for column in picked.c))
    rows = db.execute(select(Snapshot.id, Snapshot.character_id, Snapshot.taken_at,
                             Snapshot.level, Snapshot.ilvl).where(Snapshot.id.in_(chosen))
                      .order_by(Snapshot.character_id, Snapshot.taken_at, Snapshot.id)).all()
    result = defaultdict(list)
    for row in rows:
        result[row.character_id].append(row)
    return result


def recent_history(db, character_ids, now=None):
    now = now or utcnow()
    ids = list(character_ids)
    if not ids:
        return {}
    rows = db.execute(select(Snapshot.character_id, Snapshot.taken_at, Snapshot.level, Snapshot.ilvl)
                      .where(Snapshot.character_id.in_(ids), Snapshot.taken_at >= now - timedelta(days=21),
                             Snapshot.taken_at <= now, Snapshot.level > 0, Snapshot.ilvl > 0)
                      .order_by(Snapshot.character_id, Snapshot.taken_at, Snapshot.id)).all()
    result = defaultdict(list)
    for row in rows:
        result[row.character_id].append(row)
    return result


def cached_charts(key, build):
    """Cache only shared graph values, never sessions, CSRF tokens or ORM objects."""
    with _cache_lock:
        cached = _chart_cache.get(key)
        if cached and cached[0] > monotonic():
            _chart_cache.move_to_end(key)
            return cached[1]
        value = build()
        _chart_cache[key] = (monotonic() + 300, value)
        _chart_cache.move_to_end(key)
        while len(_chart_cache) > 8:
            _chart_cache.popitem(last=False)
        return value
