# Multi-source Reservations Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.
> In this project the user's global setup applies: Codex writes each task (via `codex-delegate` under `codex-guard.mjs`), Claude reviews every diff, re-runs the suites and commits.

**Goal:** Reservations reach the panel from Telegram and from eltaiseer's public official-status feed at the same time, deduplicated into one row per reservation. Each source's health is visible and switchable, and madinty is checked against the official status so that every mismatch can be fixed.

**Architecture:** Every source turns what it reads into the `parse_reservation()` dict and saves it through one new `db.insert_event()`. That function dedupes by `(source, ref)` and across sources by `ident = city|block|plot`. The eltaiseer source keeps a local copy of the official status (`official_plots`) and diffs it against `/api/delta` every minute (a full snapshot as a safety net), so a change of status is an event. A small registry starts and stops the sources, reports their health and warns when one goes down. A separate read-only job matches every madinty plot to the official copy and lists the mismatches, with fix buttons.

**Tech Stack:** Python 3.14, FastAPI, httpx, SQLite (stdlib), Telethon (unchanged), vanilla JS pages (`app/static`).

**Spec:** `docs/superpowers/specs/2026-12-14-multi-source-design.md`. Facts measured on 2026-12-14 that this plan relies on:
- eltaiseer `status_since` is Cairo local time: 8,206 Telegram posts fall within ±15 min of it.
- eltaiseer `square` equals Telegram's المربع (`block`) in 10,018 of 10,060 rows.
- Telegram's 🏘 is the middle of eltaiseer's zone `sector` ("المرحلة الحادية عشر - <🏘> - <city>").
- `GET /baitelwatan/api/delta?since=<server_time>&since_event=<id>` returns `{server_time, columns, rows, events (newest 200), sync:{healthy, max_age_s}}`, where `rows` = every row changed since `since` (576 rows over four days).

**Out of scope:** Rabie's site (baytwaten4all.online, needs the user's login) and the third site the user will send. Each gets its own small plan once explored. Both will plug into `Sources` and `db.insert_event()` exactly like eltaiseer.

## Global Constraints

- Never modify the madinty backend. Only the calls the browser makes: GET pages, POST `/land_plots/{id}/update-status`.
- eltaiseer is read only: GET `https://eltaiseer.com/baitelwatan/api/plots?public=1`, `/api/delta`, `/api/sync/status`. No login, no other endpoint. The base comes from env `ELTAISEER_URL` (default `https://eltaiseer.com/baitelwatan`).
- Any event whose time (Cairo) is before today is verify-only (`on_old_plot`), from every source, even in auto mode.
- An official release (`reserved -> available`) never changes madinty or a row's status by itself. Setting a madinty plot to `available` only happens on an explicit user confirmation (`confirm=1`).
- UI text is Egyptian Arabic and RTL; code, comments and commits are English. Every time shown uses `t12()`.
- Tests are plain-assert modules run as `.venv\Scripts\python -m tests.<name>`: temp DB via `SYNC_DB_PATH`, `db.set_setting("win_notify", 0)`, no network (`httpx.MockTransport` / `httpx.ASGITransport`).
- Existing suites keep passing unchanged: `tests.test_parser`, `tests.test_verify`, `tests.test_listener`, `tests.test_notify`.
- Never commit `.env`, `telegram.session` or `data.sqlite3`. Work happens on branch `feat/multi-source`.

## Review Focus

1. eltaiseer answers 200 with an HTML or empty body (maintenance, Cloudflare): it must not look like "everything was released". Nothing is applied, and the source shows an error (Task 2, `test_bad_payload_changes_nothing`).
2. The first run, or a wiped `official_plots`: only today's reservations become rows, never ~12,800 (Task 2, `test_first_run_baseline_only_today`).
3. The same reservation from both sources in either order, and Telegram's resync re-reading a message that was already merged: exactly one row, one callback (Task 1, `test_both_orders_make_one_row`).
4. A long downtime (the PC was off for a day): the gap is recovered from a full snapshot, and yesterday's events are verify-only (Task 2, `test_long_gap_uses_full_snapshot`, `test_old_event_is_verify_only`).
5. A fix button pressed on stale data: `official.fix()` re-reads both sides and refuses when they no longer disagree (Task 6, `test_fix_rechecks_fresh`).

---

### Task 1: One insert path for every source (db)

**Files:**
- Modify: `app/db.py` (schema, migration, `ident`, `insert_event`, `insert_plot` becomes a wrapper, `add_source`)
- Modify: `app/main.py:463-473` (`plots()` ordering)
- Create: `tests/test_sources.py`

**Interfaces:**
- Produces:
  - `db.DEDUPE_DAYS = 30`.
  - `db.ident(city: str | None, block: str | None, plot: str | None) -> str`: `"|".join(normalize(x) for x in ...)`.
  - `db.insert_event(source: str, ref: str, posted_at: str, r: dict, raw: str, msg_id: int | None = None) -> tuple[int | None, str]`. The outcome is `"seen"` (this `(source, ref)` was saved before; returns its plot id or None), `"confirmed"` (another source has a row with the same `ident`, posted within `DEDUPE_DAYS`, status not duplicate/rejected; returns that row's id) or `"new"`.
  - `db.add_source(plot_id: int, source: str) -> None`.
  - Columns on `plots`: `source TEXT` (who reported it first), `sources TEXT` (comma list in arrival order, e.g. `"telegram,eltaiseer"`), `ident TEXT` (indexed).
  - Table `source_refs(source TEXT, ref TEXT, plot_id INTEGER, at TEXT, PRIMARY KEY(source, ref))`.
  - Non-Telegram rows get `msg_id = min(-1, MIN(msg_id) - 1)`: unique, negative, never a Telegram id.

- [ ] **Step 1: Write the failing tests** in `tests/test_sources.py`, with the harness from `tests/test_listener.py` (temp `SYNC_DB_PATH` before importing `app.db`, `win_notify=0`, a `run()` that executes every `test_*`, sync or async). Helper `ev(city, block, plot, area, sector=None)` returns a `parse_reservation()`-shaped dict.

```python
def test_both_orders_make_one_row():
    a, out_a = db.insert_event("telegram", "1001", "2026-12-14T10:00:00",
                               ev("أكتوبر الجديدة", "منطقة عمرانى 2  - الحى الثانى", "565", 500), "msg", msg_id=1001)
    b, out_b = db.insert_event("eltaiseer", "79766:2026-12-14 10:00:02", "2026-12-14T10:00:02",
                               ev("أكتوبر الجديدة", "منطقة عمرانى 2 - الحى الثانى", "565", 500), "row")
    assert (out_a, out_b) == ("new", "confirmed") and a == b
    row = one(a)
    assert (row["source"], row["sources"], row["msg_id"]) == ("telegram", "telegram,eltaiseer", 1001)
    c, out_c = db.insert_event("eltaiseer", "1:2026-12-14 11:00:00", "2026-12-14T11:00:00", ev("سفنكس الجديدة", "منطقة 145 فدان", "275", 500), "row")
    d, out_d = db.insert_event("telegram", "1002", "2026-12-14T11:05:00", ev("سفنكس الجديدة", "منطقة 145 فدان", "275", 500), "msg", msg_id=1002)
    assert (out_c, out_d, d) == ("new", "confirmed", c) and one(c)["msg_id"] < 0 and one(c)["sources"] == "eltaiseer,telegram"
    assert db.insert_event("telegram", "1002", "2026-12-14T11:05:00", ev("سفنكس الجديدة", "منطقة 145 فدان", "275", 500), "msg", msg_id=1002) == (c, "seen")
    assert db.insert_plot(1002, "2026-12-14T11:05:00", ev("سفنكس الجديدة", "منطقة 145 فدان", "275", 500), "k", "msg") is None
    assert db.q("SELECT COUNT(*) n FROM plots")[0]["n"] == 2

def test_window_same_source_and_area_conflict():
    first, _ = db.insert_event("telegram", "2001", "2026-10-01T10:00:00", ev("السادات", "المجاورة 5", "88", 500), "m", msg_id=2001)
    again, out = db.insert_event("telegram", "2002", "2026-10-01T12:00:00", ev("السادات", "المجاورة 5", "88", 500), "m", msg_id=2002)
    assert out == "new" and one(again)["status"] == "duplicate"          # same source repeating: unchanged behaviour
    later, out = db.insert_event("eltaiseer", "9:2026-12-14 09:00:00", "2026-12-14T09:00:00", ev("السادات", "المجاورة 5", "88", 500), "r")
    assert out == "new" and later not in (first, again)                    # past DEDUPE_DAYS: a new reservation
    p, _ = db.insert_event("telegram", "2003", "2026-12-14T10:00:00", ev("بدر", "الحى 3", "7", 500), "m", msg_id=2003)
    db.insert_event("eltaiseer", "5:2026-12-14 10:01:00", "2026-12-14T10:01:00", ev("بدر", "الحى 3", "7", 620), "r")
    assert one(p)["status"] == "failed" and "المساحة" in one(p)["note"]   # sources disagree on area -> review
    assert db.q("SELECT 1 FROM log WHERE action='source_conflict' AND plot_id=?", (p,))

def test_plots_api_lists_every_source_newest_first():
    rows = main.plots(day="2026-12-14")
    assert rows == sorted(rows, key=lambda r: (r["posted_at"], r["msg_id"]), reverse=True)
    assert any(r["msg_id"] < 0 for r in rows)
```

- [ ] **Step 2: Run them and see them fail**
Run: `.venv\Scripts\python -m tests.test_sources`
Expected: FAIL with `AttributeError: module 'app.db' has no attribute 'insert_event'`

- [ ] **Step 3: Implement in `app/db.py`**
  - Schema: add `source_refs` to `SCHEMA` and `CREATE INDEX IF NOT EXISTS plots_ident ON plots(ident)`.
  - Migration in the module body, after the existing ALTERs: add `source`, `sources` and `ident` when missing; backfill `source='telegram'`, `sources='telegram'`, `ident` (in Python, over every row); insert `('telegram', str(msg_id), id)` into `source_refs` for every row with `msg_id > 0`.
  - `insert_event`: do the whole thing under `_lock`:
    1. `INSERT OR IGNORE` into `source_refs` (`plot_id` NULL). Rowcount 0 means seen; return the stored `plot_id`.
    2. Look for a match: same `ident`, `source`/`sources` not containing this source, `posted_at >= posted_at - DEDUPE_DAYS`, status not in (duplicate, rejected). If found, `add_source`, log `confirmed_by` (detail `"<source> <ref>"`) and point the ref at that row. When both areas are known and differ by ≥ 1 m²: log `source_conflict`. A `pending` row becomes `failed` with the note `"المصادر مختلفة في المساحة: {sources[0]} {a:g} م² و{source} {b:g} م²"`; otherwise send an important notification (kind `edit`). Return `"confirmed"`.
    3. Otherwise insert the way `insert_plot` does today (same-source `plot_key` duplicate logic included), with `source`, `sources=source`, `ident` and `msg_id` (given, or the negative rule above). Set the ref's `plot_id` and return `"new"`.
  - `insert_plot(msg_id, posted_at, r, key, raw)` keeps its contract: `pid, out = insert_event("telegram", str(msg_id), posted_at, r, raw, msg_id=msg_id); return pid if out == "new" else None`. `key` is now unused; say so in the docstring.
  - `main.plots()`: `ORDER BY posted_at DESC, msg_id DESC`.

- [ ] **Step 4: Run the new suite and every existing suite**
Run: `.venv\Scripts\python -m tests.test_sources`, then `tests.test_listener`, `tests.test_verify`, `tests.test_parser`, `tests.test_notify`, one at a time.
Expected: every line `✓ …`, no traceback.

- [ ] **Step 5: Commit**
`git add app/db.py app/main.py tests/test_sources.py`, then `git commit -m "Save every source through one deduplicating insert path"`

---

### Task 2: eltaiseer source

**Files:**
- Create: `app/sources/__init__.py` (empty for now), `app/sources/eltaiseer.py`
- Modify: `app/db.py` (tables `official_plots`, `official_zones` and their helpers)
- Modify: `.env.example` (`ELTAISEER_URL`, `ELTAISEER_EVERY`, commented, with Arabic notes like the rest)
- Test: `tests/test_sources.py`

**Interfaces:**
- Consumes: `db.insert_event` (Task 1).
- Produces (`app/sources/eltaiseer.py`):
  - Constants `POLL_EVERY = int(env ELTAISEER_EVERY or 60)`, `FULL_EVERY = 1800`, `FULL_AFTER = 6 * 3600`, `STALE_AFTER = 300`, `MIN_SHARE = 0.9`.
  - `sector_from_zone(zone_sector: str) -> str`.
  - `telegram_sectors() -> dict[tuple[str, str], str]`: `(normalize(city), normalize(block))` → the 🏘 Telegram rows used most for it (cached for 1 h).
  - `to_plot(row: dict, zone: dict, sectors: dict) -> dict`: a `parse_reservation()`-shaped dict. `city=zone["city"]`, `block=row["square"]`, `plot=row["plot_number"]`, `area=row["area"]`, `sector=sectors.get(key) or sector_from_zone(zone["sector"])`, `features` = `"🔷 ناصية"` / `"🌳 حديقة"` joined by `" | "` (from `corner > 0` / `garden > 0`), `down_payment=f"{round(down / 1000)}K $"` or None. The other fields are None.
  - `class EltaiseerSource` with `name = "eltaiseer"`, `label = "التيسير"`, `__init__(self, on_new_plot, on_old_plot, client: httpx.AsyncClient | None = None)`, `async start() -> int`, `async stop()`, `async poll_once() -> int`, `async backfill_day(day: str) -> dict` (`{"added", "confirmed", "read"}`), `async current_snapshot(max_age: int = 600) -> tuple[list[dict], dict]` (rows and zones: the stored copy when the last successful poll is younger than `max_age`, otherwise a fresh full fetch kept in memory only) and `health() -> dict` (`{running, error, last_event_at, last_ok_at, detail}`).
  - Settings it persists: `eltaiseer_server_time` (the last delta `server_time`), `eltaiseer_since_event` (the highest event id seen), `eltaiseer_full_at` (ISO time of the last full fetch; empty forces one).
  - db: `official_plots(pid TEXT PRIMARY KEY, zone_id INTEGER, plot TEXT, square TEXT, area REAL, corner REAL, garden REAL, down REAL, status TEXT, status_since TEXT, seen_at TEXT)`, `official_zones(zone_id INTEGER PRIMARY KEY, city TEXT, name TEXT, sector TEXT)`; `db.official_rows() -> dict[str, dict]`, `db.official_save(rows: list[dict]) -> None` (upsert), `db.official_zones_save(zones: dict) -> None`, `db.official_zones() -> dict[str, dict]`.

`sector_from_zone`'s body (an algorithm the tests alone don't pin down):

```python
body = zone_sector.split(" - ", 1)[-1]     # drop "المرحلة الحادية عشر"
return body.rsplit("-", 1)[0].strip()       # the last dash, spaced or not, starts the city
```

The event rules in `_apply(rows)`, shared by delta, the full snapshot and the backfill:
- For each row, compare it with the stored status for its `pid`.
  - `available -> reserved`: a reservation. `posted_at = status_since.replace(" ", "T")`, `ref = f"{pid}:{status_since}"`, `raw` = `"🌐 التيسير\n🏙 {city}\n• المربع: {square}\n• رقم القطعة: {plot}\n• المساحة: {area:g} م²\n🕒 اتحجزت: {status_since}"`.
  - `reserved -> available`: a release. Important notification, kind `released`, title `"حجز اتلغى رسمياً: {city} – رقم {plot}"`, plus a `log("official_release", plot_id-or-None, ...)`.
  - A new `pid` that is already reserved: a reservation only when `status_since` is today. Same-status rows only refresh the copy.
- A `"new"` outcome notifies `new_plot` the way the listener does, then calls `on_old_plot` when `posted_at[:10]` is before today (Cairo), else `on_new_plot`.
- First run (empty `official_plots`): a full fetch. Save it, and emit only reserved rows whose `status_since` is today.
- `poll_once`: full when `official_plots` is empty, when the last full fetch is older than `FULL_EVERY`, or when the stored `server_time` is older than `FULL_AFTER`; otherwise delta with the stored `server_time` and `since_event`.
- A full payload without `rows`/`columns`/`zones`, or with fewer than `MIN_SHARE` × the stored row count, raises `ValueError("بيانات التيسير ناقصة")`. A delta without `rows`/`server_time` raises the same. Nothing is saved, `error` is set, and it backs off to 300 s after three failures in a row.
- `detail`: `"بيانات التيسير متأخرة {n} دقيقة"` when `sync.healthy` is false or `sync.max_age_s > 900`.

- [ ] **Step 1: Write the failing tests.** Like `tests/test_listener.py`, the tests run in file order and share the temp DB. Fixtures:
  - `orow(zone_id, plot, area, status, since, pid, corner=0, garden=0, down=18750.0) -> list`: one row in the API's 16-column order (`COLS`).
  - `ZONES`: uses the real 3795 zone (`"المرحلة الحادية عشر - منطقة عمرانى 2 جنوب طريق الواحات - أكتوبر الجديدة"`).
  - `FakeEltaiseer`:
    - holds `rows`, `zones`, `server_time` and `mode` (`"ok"` | `"html"` | `"empty"`);
    - serves `/api/plots` and `/api/delta` through `httpx.MockTransport`, and counts calls per path in `calls`;
    - `change(pid, status, since)` updates a row and marks it changed for the next delta.
  - `calls = {"new": [], "old": []}`: what the source's two callbacks received.
  - `row_id_of(pid)` / `to_plot_of(pid)`: small lookups over the DB and the fixture.

```python
def test_sector_from_zone():
    S = el.sector_from_zone
    assert S("المرحلة الحادية عشر - الاسكان المتميز - التوسعات الجنوبية الشرقية- أسيوط الجديدة") == "الاسكان المتميز - التوسعات الجنوبية الشرقية"
    assert S("المرحلة الحادية عشر - منطقة الحزام الاخضر حوض 21-22 - السادس من اكتوبر") == "منطقة الحزام الاخضر حوض 21-22"
    assert S("المرحلة الحادية عشر - الحى 24 -منطقة TJ- العبور الجديدة") == "الحى 24 -منطقة TJ"
    assert S("المرحلة الحادية عشر - مركز المال و الاعمال (فيلات)- العاشر من رمضان") == "مركز المال و الاعمال (فيلات)"

def test_to_plot_matches_madinty_like_telegram():
    p = el.to_plot(orow(3795, "565", 500.0, "reserved", "2026-12-11 11:35:02", "79766", corner=8, down=19750), ZONES["3795"], {})
    assert (p["sector"], p["block"], p["features"], p["down_payment"]) == ("منطقة عمرانى 2 جنوب طريق الواحات", "منطقة عمرانى 2 - الحى الثانى", "🔷 ناصية", "20K $")
    region = "منطقة عمرانى 2 جنوب طريق الواحات - الحي الثاني"
    mad = [{"id": "18641", "plot": "565A", "city": "اكتوبر الجديدة", "region": region, "neighborhood": "المجاورة A", "area": 500.0, "status": "reserved"},
           {"id": "19278", "plot": "565B", "city": "اكتوبر الجديدة", "region": region, "neighborhood": "المجاورة B", "area": 500.0, "status": "reserved"}]
    pool, sure = dashboard.match(p, mad)
    assert [c["id"] for c in pool] == ["18641"] and sure

async def test_first_run_baseline_only_today():  # today = date.today() in Cairo; rows: today 10:00, yesterday, 2026-12-01 (reserved) + 2 available
    assert await src.start() == 1 and len(db.official_rows()) == 5 and calls["new"] == [today_row_id] and calls["old"] == []

async def test_delta_reservation_and_release():
    fake.change(pid_a, "reserved", f"{today} 12:59:12"); fake.change(pid_b, "available", f"{today} 13:00:00")
    assert await src.poll_once() == 1 and fake.calls["/api/delta"] == 1
    assert db.q("SELECT 1 FROM notifications WHERE kind='released' AND important=1")
    assert row_of(pid_b_plot)["status"] == before_status            # a release changes no row

async def test_old_event_is_verify_only():
    fake.change(pid_c, "reserved", f"{yesterday} 23:50:00")
    await src.poll_once()
    assert calls["old"] == [row_id_of(pid_c)] and row_id_of(pid_c) not in calls["new"]

async def test_bad_payload_changes_nothing():
    before = db.official_rows()
    for bad in ("html", "empty"):
        fake.mode = bad; db.set_setting("eltaiseer_full_at", "")        # force a full fetch
        assert await src.poll_once() == 0
        assert db.official_rows() == before and src.health()["error"]
    fake.mode = "ok"; await src.poll_once(); assert src.health()["error"] is None

async def test_long_gap_uses_full_snapshot():
    db.set_setting("eltaiseer_server_time", "2026-12-01 00:00:00")
    fake.change(pid_d, "reserved", f"{today} 08:00:00")
    assert await src.poll_once() == 1 and fake.calls["/api/plots"] >= 2

async def test_backfill_day_and_telegram_confirm():
    tg = db.insert_plot(5001, f"{today}T08:01:00", to_plot_of(pid_d), "k", "msg")   # Telegram already had pid_d
    assert tg is None                                                              # pid_d's row came first, so Telegram confirms
    res = await src.backfill_day("2026-12-10")
    assert res["read"] == 2 and res["added"] == 2 and all(i in calls["old"] for i in added_ids)
```

- [ ] **Step 2: Run them and see them fail**
Run: `.venv\Scripts\python -m tests.test_sources`
Expected: FAIL with `ModuleNotFoundError: No module named 'app.sources.eltaiseer'`

- [ ] **Step 3: Implement `app/sources/eltaiseer.py` and the db helpers** to the interfaces and rules above. Use httpx with gzip, a 30 s timeout and a generic `User-Agent: Mozilla/5.0`. The loop task runs `poll_once()` every `POLL_EVERY`; exceptions set `error`, call `log("source_error", detail=...)` and never stop the loop. Persist `eltaiseer_server_time`, `eltaiseer_since_event` and the last full-fetch time in settings.

- [ ] **Step 4: Run all five suites** (same commands as Task 1). Expected: all `✓`.

- [ ] **Step 5: Commit**
`git add app/sources app/db.py .env.example tests/test_sources.py`, then `git commit -m "Add the eltaiseer official-status source"`

---

### Task 3: Source registry, Telegram adapter and API

**Files:**
- Modify: `app/sources/__init__.py` (`TelegramSource`, `Sources`)
- Modify: `app/listener.py` (`last_ok_at` set after a successful `catch_up()`/`resync()`; `error` set by a failing resync and cleared by the next good one)
- Modify: `app/main.py` (construction, lifespan, endpoints, `/api/state`)
- Test: `tests/test_sources.py`

**Interfaces:**
- Consumes: `EltaiseerSource` (Task 2), `Listener`.
- Produces:
  - `TelegramSource(listener)` with `name = "telegram"`, `label = "التليجرام"`, `start() -> int`, `stop()` and `health()`, all delegating to the listener.
  - `Sources(items: list)`:
    - `enabled(name) -> bool`: setting `source_off:<name>` != `"1"`.
    - `async start_all() -> dict`: `{"caught_up": int, "errors": {name: str}}`. It starts every enabled source, one failing never blocks the others, and it sets `listener_enabled=1`.
    - `async stop_all()`: sets `listener_enabled=0`.
    - `async set_enabled(name, on: bool)`: persists the setting, and starts or stops that source when sources are running.
    - `states() -> list[dict]`: `{name, label, enabled, running, state, error, last_event_at, last_ok_at, detail}`. `state` is one of:
      - `"off"`: disabled.
      - `"bad"`: an error, or a running source whose `last_ok_at` is older than its `STALE_AFTER` (Telegram 600 s, eltaiseer 300 s).
      - `"warn"`: not running, or has a `detail`.
      - `"ok"`: otherwise.
    - `check_health()`: one tick. An important notification, kind `source`, for each source that just became `bad` (throttle `source:<name>`, 600 s), and an important `"كل المصادر واقفة"` (throttle `source:all`) when every enabled source is bad.
    - `async watch()`: `check_health()` every 60 s.
    - Property `running`.
  - Endpoints in `main.py`:
    - `POST /api/listener/start` → `sources.start_all()`. It answers 400 only when every enabled source failed (message = the joined errors).
    - `POST /api/listener/stop` → `sources.stop_all()`.
    - `GET /api/sources` → `{"running", "items": states()}`.
    - `POST /api/sources/{name}/{on|off}`.
    - `POST /api/sources/eltaiseer/backfill?day=YYYY-MM-DD` (404 for a bad day).
    - `/api/state` gains `"sources": states()` and `"sources_running"`; `"listener"` stays as it is.
  - Lifespan: when `listener_enabled == "1"`, `start_all()` (errors become notifications, as today), plus a `sources.watch()` task.

- [ ] **Step 1: Write the failing tests** with two fake sources: `good`, and `broken`, whose `start()` raises `RuntimeError("down")`. Both have the source interface. The second test reuses the first one's `s`.

```python
async def test_registry_start_stop_enable():
    s = Sources([good, broken])
    res = await s.start_all()
    assert res["errors"] == {"broken": "down"} and good.running and db.get_setting("listener_enabled") == "1"
    st = {x["name"]: x for x in s.states()}
    assert (st["good"]["state"], st["broken"]["state"], st["broken"]["error"]) == ("ok", "bad", "down")
    await s.set_enabled("good", False)
    assert not good.running and db.get_setting("source_off:good") == "1" and s.states()[0]["state"] == "off"
    await s.stop_all(); await s.set_enabled("good", True)
    assert not good.running and db.get_setting("listener_enabled") == "0"   # enabling while stopped doesn't start it

def test_check_health_notifies_once():
    s.check_health(); s.check_health()
    assert len(db.q("SELECT * FROM notifications WHERE kind='source' AND important=1 AND title LIKE '%broken%'")) == 1
    assert db.q("SELECT 1 FROM notifications WHERE title='كل المصادر واقفة'")   # good is disabled, broken is bad
```

- [ ] **Step 2: Run them and see them fail**: `.venv\Scripts\python -m tests.test_sources`. Expected: `ImportError: cannot import name 'Sources'`.
- [ ] **Step 3: Implement** the registry, the adapter, the listener's `last_ok_at`/`error` and the `main.py` wiring above.
- [ ] **Step 4: Run all five suites.** Expected: all `✓`.
- [ ] **Step 5: Commit**: `git commit -am "Run every enabled source together, with health and on/off"` (plus `git add` of any new file).

---

### Task 4: Second-chance dedupe when a row is linked to madinty

A Telegram block that differs from the official square (0.4%: السادات الحى المتميز `56` vs `56-1-1`) gives two rows for one reservation. The madinty id joins them.

**Files:**
- Modify: `app/main.py` (`approve()`, `verify()`, `refresh_failed()`: where a row gets `dashboard_id` and becomes `done`)
- Test: `tests/test_verify.py`

**Interfaces:**
- Consumes: `db.add_source` (Task 1).
- Produces: `_merge_if_linked(plot_id: int, dashboard_id: str) -> bool`. If another row from a *different* source already has this `dashboard_id` and is `done`: this row becomes `duplicate` with the note `"نفس القطعة جت من مصدر تاني (#{other})"`, the other row gains this row's sources, log `merged`, return True. Same-source double links are left alone (they point at a matching problem).

- [ ] **Step 1: Write the failing test** `test_cross_source_rows_merge_on_link` in `tests/test_verify.py`. Two rows for fake plot `7002` (السادات 38): a Telegram row with block `"المحور المركزى"` and an eltaiseer row with block `"المحور المركزى الأول"`, so the idents differ. Verify both. The first becomes `done`, the second `duplicate`, and `one(first)["sources"] == "telegram,eltaiseer"`. Two Telegram rows linked to the same plot both stay `done`.
- [ ] **Step 2: Run it and see it fail** (`python -m tests.test_verify`).
- [ ] **Step 3: Implement** `_merge_if_linked` and call it before each `update_plot(..., status="done", dashboard_id=...)`; when it returns True, skip that update.
- [ ] **Step 4: Run all five suites.** Expected: all `✓`.
- [ ] **Step 5: Commit**: `git commit -am "Merge rows from different sources that link to the same madinty plot"`

---

### Task 5: Panel UI for sources

**Files:**
- Create: `app/static/sources.html` (route `GET /sources` in `main.py`)
- Modify: `app/static/shell.js` (a `LINKS` entry, source chips, ▶/⏸ wording), `app/static/index.html` (source chips per row, Telegram link only for Telegram rows), `app/static/compare.html` (the "تليجرام" count label becomes "عندنا")

**Interfaces:**
- Consumes: `/api/state.sources`, `/api/state.sources_running`, `GET /api/sources`, `POST /api/sources/{name}/{on|off}`, `POST /api/sources/eltaiseer/backfill` (Task 3).
- Produces: nothing other code uses.

Behaviour (copy is fixed):
- `LINKS`: `{ href: "/sources", icon: "🛰", label: "المصادر", badge: s => (s.sources || []).filter(x => x.state === "bad").length, hint: "مصادر فيها مشكلة" }`.
- The header's `stListener` chip becomes one chip per source: `✈️ التليجرام` / `🌐 التيسير`. Class `ok live` / `warn` / `bad` / `off` from `state`; title = `آخر حجز {t12(last_event_at)}` or the error. The button reads `sources_running` (`⏸ إيقاف` / `▶ تشغيل`), and its toast reads `▶ اشتغل – جاب {caught_up} حجز فاتوا`, plus `⚠️ {name}: {error}` for each error.
- `sources.html`, one card per source:
  - status text: `شغال` / `واقف` / `فيه مشكلة` / `مقفول`;
  - `آخر حجز جه منه`, `آخر مرة اشتغل تمام` and the error or `detail`;
  - today's count (rows from `/api/plots?day=today` whose `sources` contains the name);
  - a switch `شغّال / مقفول`.
  - The eltaiseer card adds a day picker and the button `📥 هات حجوزات اليوم ده من التيسير`; its toast reads `رجعت {added} قطعة جديدة و{confirmed} كانت عندنا`.
- `index.html`: a small chip per entry in `sources` (`✈️` / `🌐`), with a title of the source label. `tgLink()` only when `msg_id > 0`. The message-number column shows `—` for negative ids.

- [ ] **Step 1: Implement** the pages above (no automated UI tests in this project).
- [ ] **Step 2: Verify in the running panel** (Claude). Restart the panel (memory: kill and restart, never `--reload`). Open `/` and `/sources` in the built-in browser. Expected: two chips in the header, the eltaiseer card showing `شغال` within a minute, rows with both chips after Telegram and eltaiseer report the same plot, and no console errors (`read_console_messages`).
- [ ] **Step 3: Commit**: `git add app/static app/main.py`, then `git commit -m "Show and control sources in the panel"`

---

### Task 6: madinty vs the official status

**Files:**
- Modify: `app/dashboard.py` (`set_status`, `all_plots`; `reserve` calls `set_status`)
- Create: `app/official.py`
- Modify: `app/main.py` (endpoints, loop, `/api/state.official`), `app/static/compare.html` (section), `app/static/shell.js` (the compare badge)
- Create: `tests/test_official.py`
- Modify: `tests/fake_dashboard.py` only if a fixture plot is missing

**Interfaces:**
- Consumes: `EltaiseerSource.current_snapshot()`, `to_plot`, `telegram_sectors` (Task 2); `dashboard.match`, `db.get_region_alias`, `db.set_region_alias`.
- Produces:
  - `dashboard.set_status(dashboard_id, status: str) -> dict`: the same POST as `reserve`, with `{"status": status}` and the same success check against `status`.
  - `dashboard.all_plots() -> list[dict]`: every madinty plot, read zone by zone (`zones()` + `_all_pages("", zone_id=...)`) and deduped by id.
  - `official.OFFICIAL_EVERY = 3600`.
  - `async official.run_check(source: EltaiseerSource) -> dict`: `{checked_at, official, matched, unmatched, reserve: [pair], release: [pair], aliases: [suggestion]}`.
    - `pair = {dashboard_id, plot, city, region, area, madinty_status, official_plot, square, official_status, status_since}`.
    - `reserve` = officially reserved but available in madinty; `release` = the reverse.
    - The result is stored in setting `official_check` (JSON). One important notification, kind `official`, per run with new pairs (`db.new_today("official_notified", ...)`): title `"مدينتي مختلفة عن الموقع الرسمي في {n} قطعة"`, body listing the first 10.
  - `official.summary() -> dict | None`: `{checked_at, reserve: n, release: n, unmatched: n}`.
  - `async official.fix(source, dashboard_id: str, action: str) -> dict`: `action` is `reserve` | `release`. It re-reads the official row (`current_snapshot(max_age=120)`) and `dashboard.get_plot(id)` fresh. It raises `LookupError("مبقاش فيه اختلاف")` unless they still disagree in that direction, then calls `set_status` and logs `official_fix`.
  - `official.alias_suggestions(unmatched: list[tuple[dict, list[dict]]]) -> list[dict]`. Each input is (official plot as `to_plot` dict, madinty pool). Group by `(city, sector)`. Suggest `{city, sector, region, plots}` when at least `max(10, 0.8 × group)` plots have exactly one candidate within 1 m² and all those candidates share one region.
  - Endpoints:
    - `GET /api/official` → the last result.
    - `POST /api/official/check` → 409 while one runs.
    - `POST /api/official/fix?dashboard_id=&action=` → `release` also requires `confirm=1` (else 400).
    - `POST /api/official/fix-all` → reserve direction only, sequential with `JOB_DELAY`.
    - `POST /api/official/alias?city=&sector=&region=` → `db.set_region_alias`.
    - `/api/state` adds `"official": official.summary()`.
  - Loop: one run 5 min after startup, then every `OFFICIAL_EVERY`, only when the dashboard is configured.

- [ ] **Step 1: Write the failing tests** in `tests/test_official.py`: the `test_verify` harness (fake dashboard over ASGI) plus a stub source. Its `current_snapshot()` returns rows/zones built for fake plots `9414` (القاهره الجديده 163, 594.2, available in madinty, official `reserved`) and `7002` (السادات 38, 500, reserved in madinty, official `available`). `stub.set_status(dashboard_id, status)` flips the official row built for that fake plot. Helpers `plot(city, sector, number, area)` (a `to_plot`-shaped dict) and `mad(number, region, area)` (a madinty row) feed `alias_suggestions`.

```python
async def test_check_finds_both_directions():
    res = await official.run_check(stub)
    assert [p["dashboard_id"] for p in res["reserve"]] == ["9414"] and [p["dashboard_id"] for p in res["release"]] == ["7002"]
    assert official.summary()["reserve"] == 1 and fake.POSTS == []
    await official.run_check(stub)
    assert len(db.q("SELECT * FROM notifications WHERE kind='official'")) == 1

async def test_fix_rechecks_fresh():
    await official.fix(stub, "9414", "reserve"); assert fake.POSTS == ["9414"]
    stub.set_status("7002", "reserved")                       # official changed back meanwhile
    try: await official.fix(stub, "7002", "release"); raise AssertionError("must refuse")
    except LookupError: pass
    assert fake.POSTS == ["9414"]

def test_alias_suggestions():
    grp = [(plot("سوهاج الجديدة", "التوسعات الجنوبية - الحى الثامن", str(n), 500), [mad(str(n), "التوسعات الجنوبية - الحى الثامن ب", 500)]) for n in range(12)]
    assert official.alias_suggestions(grp) == [{"city": "سوهاج الجديدة", "sector": "التوسعات الجنوبية - الحى الثامن",
                                                "region": "التوسعات الجنوبية - الحى الثامن ب", "plots": 12}]
    assert official.alias_suggestions(grp[:9]) == []
    grp[0] = (grp[0][0], [mad("0", "منطقة تانية", 500)])
    assert official.alias_suggestions(grp) == []
```

- [ ] **Step 2: Run and see it fail**: `.venv\Scripts\python -m tests.test_official`. Expected: `ModuleNotFoundError: No module named 'app.official'`.
- [ ] **Step 3: Implement** the dashboard additions, `app/official.py`, the endpoints and loop, and the `compare.html` section `🏛 مدينتي مقابل الموقع الرسمي`:
  - the last check time and `🔎 افحص دلوقتي`;
  - cards: `اتربطت {matched}`, `مش متربطة {unmatched}`, `محجوزة رسمي ومتاحة عندنا {reserve}`, `متاحة رسمي ومحجوزة عندنا {release}`;
  - a reserve table with `احجز في مدينتي` per row and `احجز الكل`;
  - a release table with `رجّعها متاحة`, behind `confirm()`: `"القطعة {plot} هترجع متاحة في مدينتي. متأكد؟"`;
  - an aliases table with `اربط` per row.

  The `/compare` badge becomes `compare.wrong + official.reserve + official.release`.
- [ ] **Step 4: Run all six suites** (`tests.test_official` added). Expected: all `✓`.
- [ ] **Step 5: Commit**: `git add app/official.py app/dashboard.py app/main.py app/static tests/test_official.py`, then `git commit -m "Check madinty against the official status, with fix buttons"`

---

### Task 7: Docs, live run and clean-up of the data

**Files:**
- Modify: `CLAUDE.md` (layout: `app/sources/`, `app/official.py`, the new tables, settings and endpoints, the measured facts from the Spec line, and the new suites in Run/test), `README.md` (a short Arabic section `المصادر`)

- [ ] **Step 1: Write the docs** in the files' existing style.
- [ ] **Step 2: Run all six suites.** Expected: all `✓`.
- [ ] **Step 3: Live check (Claude).** Restart the panel. Within 2 minutes `/api/state.sources` shows `telegram` and `eltaiseer` both `ok`. The next Telegram reservation ends with `sources = "telegram,eltaiseer"` once eltaiseer reports it. `POST /api/official/check` finishes, and its `matched` count is well above the 8,831 measured on 2026-12-14 (Telegram's own 🏘 now feeds the matching).
- [ ] **Step 4: Backfill the outage days**, with the user's go-ahead: `POST /api/sources/eltaiseer/backfill?day=2026-12-10` and `…2026-12-11`. Those rows are verify-only.
- [ ] **Step 5: Clean up madinty**, with the user's go-ahead: `fix-all` for the reserve direction. Each release is done only for the plots the user names. Review the alias suggestions with the user before pressing `اربط`.
- [ ] **Step 6: Commit**: `git commit -am "Document the sources and the official check"`
