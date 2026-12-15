import asyncio
import os
import time
from datetime import timedelta

os.environ.setdefault("DATABASE_URL", "sqlite:///:memory:")

import pytest
from sqlalchemy import create_engine, event, func, insert
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app import history, insights, web
from app.collector import _maybe_snapshot
from app.db import Account, Base, Character, Event, Snapshot, SnapshotDay, kv_get, kv_set, select
from app.stats import compute_week
from app.ui import FOREVER_LAUNCH, Series, line_chart, progression_replay
from app import squad

NOW = FOREVER_LAUNCH + timedelta(days=60)


@pytest.fixture
def database(monkeypatch):
    engine = create_engine("sqlite:///:memory:", poolclass=StaticPool,
                           connect_args={"check_same_thread": False})
    Base.metadata.create_all(engine)
    sessions = sessionmaker(bind=engine, expire_on_commit=False)
    monkeypatch.setattr(history, "SessionLocal", sessions)
    monkeypatch.setattr(history, "utcnow", lambda: NOW)
    monkeypatch.setattr(insights, "utcnow", lambda: NOW)
    monkeypatch.setattr(web, "utcnow", lambda: NOW)
    with sessions() as db:
        db.add(Account(id=1, battle_id=1, battletag="Test"))
        db.add_all([Character(id=i, region="eu", slug=f"hero-{i}", name=f"Hero{i}",
                              faction="Alliance" if i == 1 else "Horde",
                              level=20 + i, ilvl=12 + i, status="ok", account_id=1)
                    for i in (1, 2)])
        db.commit()
    yield engine, sessions
    engine.dispose()


def add_history(sessions, count=4000):
    with sessions() as db:
        for cid in (1, 2):
            db.execute(insert(Snapshot), [
                {"character_id": cid, "taken_at": NOW - timedelta(minutes=15 * (count - i)),
                 "level": 1 + (i // 100) % 60,
                 "ilvl": 80.0 if i == count // 2 else 1.0 if i == count // 3 else 15.0 + i % 9}
                for i in range(count)
            ])
        db.commit()


def test_daily_rollups_keep_endpoints_and_extrema_without_deleting_snapshots(database):
    _, sessions = database
    add_history(sessions)
    with sessions() as db:
        raw = history.chart_history(db, [1, 2], NOW)
        count = db.scalar(select(func.count()).select_from(Snapshot))
    history.backfill_daily_history()
    history.backfill_daily_history()
    with sessions() as db:
        assert (kv_get(db, history.ROLLUP_KEY) or {})["complete"]
        compact = history.chart_history(db, [1, 2], NOW)
        assert db.scalar(select(func.count()).select_from(Snapshot)) == count == 8000
        assert db.scalar(select(func.count()).select_from(SnapshotDay)) < 100
    for cid in (1, 2):
        assert len(raw[cid]) <= history.MAX_CHART_POINTS
        assert len(compact[cid]) <= history.MAX_CHART_POINTS
        assert compact[cid][0].id == raw[cid][0].id
        assert compact[cid][-1].id == raw[cid][-1].id
        assert min(row.ilvl for row in compact[cid]) == 1
        assert max(row.ilvl for row in compact[cid]) == 80
        assert min(row.level for row in compact[cid]) == min(row.level for row in raw[cid])
        assert max(row.level for row in compact[cid]) == max(row.level for row in raw[cid])


def test_rollup_backfill_resumes_and_preserves_out_of_order_observations(database):
    _, sessions = database
    with sessions() as db:
        snapshots = [
            Snapshot(character_id=1, taken_at=NOW - timedelta(hours=5), level=20, ilvl=20),
            Snapshot(character_id=1, taken_at=NOW - timedelta(hours=3), level=21, ilvl=30),
            Snapshot(character_id=1, taken_at=NOW - timedelta(hours=4), level=19, ilvl=10),
        ]
        db.add_all(snapshots)
        db.flush()
        history.update_daily_history(db, snapshots[:2])
        kv_set(db, history.ROLLUP_KEY, {"last_id": snapshots[1].id, "complete": False})
        db.commit()
    history.backfill_daily_history()
    with sessions() as db:
        row = db.get(SnapshotDay, (1, (NOW - timedelta(hours=5)).date()))
        assert (row.first_id, row.last_id) == (1, 2)
        assert (row.level_min, row.level_max, row.ilvl_min, row.ilvl_max) == (19, 21, 10, 30)
        assert row.ilvl_min_id == 3


def test_new_collector_snapshot_updates_daily_history_in_the_same_transaction(database):
    _, sessions = database
    with sessions() as db:
        char = db.get(Character, 1)
        _maybe_snapshot(db, char, {})
        db.commit()
        snapshot = db.scalar(select(Snapshot))
        summary = db.get(SnapshotDay, (char.id, snapshot.taken_at.date()))
        assert summary.first_id == summary.last_id == snapshot.id
        assert summary.level_max == char.level


def test_one_query_computes_pace_for_all_characters(database):
    engine, sessions = database
    with sessions() as db:
        for cid in (1, 2):
            db.add_all([Snapshot(character_id=cid, taken_at=NOW - timedelta(days=3), level=10),
                        Snapshot(character_id=cid, taken_at=NOW - timedelta(days=1), level=12 + cid)])
        db.commit()
        chars = list(db.scalars(select(Character)))
        statements = []
        def record(*args): statements.append(args[2])
        event.listen(engine, "before_cursor_execute", record)
        paces = insights.paces(db, chars, 60, "Europe/Paris")
        event.remove(engine, "before_cursor_execute", record)
        assert len(statements) == 1
        assert paces[1].gained == 3 and paces[2].gained == 4
        assert paces[1].observed_days == 2 and not paces[1].estimated


def test_sql_weekly_totals_and_firsts_preserve_legacy_events_and_faction_scope(database):
    _, sessions = database
    with sessions() as db:
        rows = [
            (1, "level", {"from": 9, "to": 12}, ""),
            (1, "level", {"from": 12, "to": 10}, ""),
            (1, "achievement", {}, ""),
            (1, "deaths", {"count": 3}, ""),
            (1, "mount", {}, ""),
            (1, "ilvl", {"from": 12.5, "to": 11.5}, ""),
            (1, "encounter", {"count": 4}, "4 boss vaincu(s) en donjon"),
            (1, "encounter", {"count": 2, "instance_kind": "raid"}, ""),
            (2, "level", {"from": 1, "to": 60}, ""),
        ]
        for cid, kind, data, text in rows:
            db.add(Event(character_id=cid, at=NOW - timedelta(hours=1), kind=kind, data=data, text=text))
        db.commit()
        chars = [db.get(Character, 1)]
        week = compute_week(db, since=NOW - timedelta(days=7), characters=chars)
        gain = week.gains[0]
        assert (gain.levels, gain.achievements, gain.deaths, gain.mounts, gain.ilvl) == (3, 1, 3, 1, -1.0)
        assert (gain.dungeon_bosses, gain.raid_bosses) == (4, 2)
        firsts = insights.firsts(db, {1})
        assert [f.label for f in firsts] == [
            "Niveau 10", "Première monture", "Premier boss relevé en donjon", "Premier boss relevé en raid"]
        assert {f.character.id for f in firsts} == {1}
        assert insights.firsts(db, set()) == []


def test_community_targets_are_aggregated_without_loading_all_events(database):
    _, sessions = database
    with sessions() as db:
        targets = [{"id": str(i), "title": f"Goal{i}", "kind": "quests", "amount": 100,
                    "start": (NOW - timedelta(days=7 if i % 2 else 1)).isoformat()} for i in range(12)]
        kv_set(db, "community_targets", {"items": targets})
        db.add_all([Event(character_id=1, at=NOW - timedelta(hours=2), kind="quests", data={"count": 5}, text=""),
                    Event(character_id=1, at=NOW - timedelta(days=2), kind="quests", data={"count": 3}, text=""),
                    Event(character_id=2, at=NOW - timedelta(hours=1), kind="quests", data={"count": 99}, text="")])
        db.commit()
        result = squad.community_targets(db, character_ids={1})
        assert [row["progress"] for row in result] == [5, 8] * 6


def test_journal_keyset_pages_do_not_drop_events_with_identical_timestamps(database):
    _, sessions = database
    with sessions() as db:
        db.execute(insert(Event), [{"character_id": 1, "at": NOW, "kind": "quests", "data": {}, "text": str(i)}
                                   for i in range(650)])
        db.commit()
        seen = []
        before = 0
        while True:
            page = insights.load_events(db, character_ids={1}, limit=300, before_id=before)
            if not page:
                break
            seen.extend(e.id for e in page)
            before = page[-1].id
        assert len(seen) == len(set(seen)) == 650


def test_line_chart_has_bounded_interactive_markers_and_exact_final_value():
    points = [(NOW + timedelta(seconds=i), i % 11) for i in range(4000)]
    svg = str(line_chart([Series("Hero", "#abcdef", points)], "Title", "Description", "bounded", step=False))
    assert svg.count('class="chart-point"') <= 80
    assert 'Valeur 6' in svg  # exact final observed value: 3999 % 11


def test_replay_binary_search_keeps_window_endpoints(database):
    _, sessions = database
    with sessions() as db:
        add = []
        for cid in (1, 2):
            for day in range(50):
                add.append(Snapshot(character_id=cid, taken_at=NOW - timedelta(days=day),
                                    level=20 + cid, ilvl=10 + cid))
        db.add_all(add)
        db.commit()
        recent = history.recent_history(db, [1, 2], NOW)
        assert all(len(rows) <= 22 for rows in recent.values())
        assert progression_replay([(1, "One", "#fff", recent[1]), (2, "Two", "#000", recent[2])],
                                  NOW, "Europe/Paris") == []


def test_cached_graphs_invalidate_after_new_snapshot(database):
    _, sessions = database
    with sessions() as db:
        char = db.get(Character, 1)
        db.add(Snapshot(character_id=1, taken_at=NOW - timedelta(days=1), level=20, ilvl=12))
        db.commit()
        first = web._race_chart(db, [char])
        assert web._race_chart(db, [char]) is first
        db.add(Snapshot(character_id=1, taken_at=NOW, level=22, ilvl=14))
        db.commit()
        latest = web._race_chart(db, [char])
        assert latest is not first
        assert latest[0][0]["last"] == 22


def test_slow_page_computation_does_not_block_the_async_loop(monkeypatch):
    def slow(*args):
        time.sleep(0.15)
        return "done"
    monkeypatch.setattr(web, "_home", slow)
    async def run():
        task = asyncio.create_task(web.home(None))
        ticks = 0
        while not task.done():
            await asyncio.sleep(0.01)
            ticks += 1
        assert await task == "done"
        assert ticks >= 3
    asyncio.run(run())



def test_http_compression_and_versioned_static_cache_headers():
    import httpx
    from app.main import app
    async def run():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),
                                     base_url="http://test", trust_env=False,
                                     headers={"Accept-Encoding": "gzip"}) as client:
            response = await client.get("/static/app.js?v=32")
            assert response.status_code == 200
            assert response.headers["content-encoding"] == "gzip"
            assert "immutable" in response.headers["cache-control"]
            assert "accept-encoding" in response.headers["vary"].lower()
            health = await client.get("/healthz")
            assert health.text == "ok"
    asyncio.run(run())


def test_health_endpoint_stays_available_while_a_page_is_computing(monkeypatch):
    import httpx
    from fastapi.responses import HTMLResponse
    from types import SimpleNamespace
    from app.main import app
    monkeypatch.setattr(app.state, "worker", SimpleNamespace(bz=None), raising=False)
    def slow(*args):
        time.sleep(0.3)
        return HTMLResponse("page")
    monkeypatch.setattr(web, "_home", slow)
    async def run():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),
                                     base_url="http://test", trust_env=False) as client:
            page = asyncio.create_task(client.get("/"))
            await asyncio.sleep(0.03)
            health = await client.get("/healthz")
            assert health.text == "ok"
            assert not page.done()
            assert (await page).status_code == 200
    asyncio.run(run())


def test_collector_database_writes_do_not_block_http_loop(monkeypatch):
    from app import collector
    from types import SimpleNamespace
    from unittest.mock import AsyncMock
    monkeypatch.setattr(collector, "fetch_state", AsyncMock(return_value=({}, "ok")))
    def slow(*args):
        time.sleep(0.2)
        return []
    monkeypatch.setattr(collector, "apply_state", slow)
    async def run():
        task = asyncio.create_task(collector.refresh_character(None, None, SimpleNamespace()))
        await asyncio.sleep(0.03)
        assert not task.done()
        assert await task == []
    asyncio.run(run())


def test_worker_database_reads_and_commits_yield_to_http(monkeypatch):
    from app import worker as worker_module
    from app.config import settings
    from unittest.mock import AsyncMock
    from types import SimpleNamespace
    class SlowSession:
        def get(self, *args):
            time.sleep(0.1)
            return SimpleNamespace(battle_id=1, battletag="Test#1")
        def commit(self): time.sleep(0.1)
        def close(self): time.sleep(0.1)
        def scalars(self, statement):
            time.sleep(0.1)
            return SimpleNamespace(all=lambda: [])
    monkeypatch.setattr(worker_module, "SessionLocal", SlowSession)
    monkeypatch.setattr(worker_module, "sync_account", AsyncMock(return_value=0))
    async def run():
        worker = worker_module.Worker(settings, None)
        worker.bz = object()
        worker.remember_user_token(1, "valid", 3600)
        task = asyncio.create_task(worker._sync_one_account(1))
        ticks = 0
        while not task.done():
            await asyncio.sleep(0.01)
            ticks += 1
        await task
        assert ticks >= 15
    asyncio.run(run())
