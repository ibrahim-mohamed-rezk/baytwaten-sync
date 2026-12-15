"""Run: python -m tests.test_verify

The background verify flow against tests/fake_dashboard.py, served in-process (no port, no network)
with a throwaway SQLite file, so data.sqlite3 and the real .env dashboard are never touched.
"""
import asyncio
import itertools
import os
import tempfile
from pathlib import Path

from app.console import utf8_console

utf8_console()
os.environ.update(
    SYNC_DB_PATH=str(Path(tempfile.mkdtemp()) / "test.sqlite3"),
    DASHBOARD_BASE_URL="http://fake", DASHBOARD_LOGIN_PATH="/login", DASHBOARD_LOCALE="ar",
    DASHBOARD_EMAIL="any", DASHBOARD_PASSWORD="pw", DASHBOARD_COOKIE="", DASHBOARD_UPDATE_METHOD="POST",
)
import httpx  # noqa: E402

from app import dashboard, db, main  # noqa: E402
from app.parser import plot_key  # noqa: E402
from tests import fake_dashboard as fake  # noqa: E402
db.set_setting("win_notify", 0)  # important events would otherwise pop real Windows notifications

AUTO_NOTE = "كانت محجوزة في الداشبورد (اتشافت تلقائي)"
_msg_ids = itertools.count(1)


def use_dashboard(transport: httpx.AsyncBaseTransport):
    dashboard._client = httpx.AsyncClient(transport=transport, base_url="http://fake", follow_redirects=True)
    dashboard._csrf = None
    dashboard._zones = None
    main._search_cache.clear()


def add_plot(city, sector, plot, area, block="") -> int:
    r = dict(day_count=None, city=city, sector=sector, block=block, plot=plot, area=area, features=None,
             down_payment=None, project_reserved=None, project_total=None)
    return db.insert_plot(next(_msg_ids), db.now(), r, plot_key(r), "test")


def row(plot_id) -> dict:
    return db.q("SELECT * FROM plots WHERE id=?", (plot_id,))[0]


async def drain():
    await asyncio.gather(*list(main._queued.values()))


async def test_verify_is_read_only():
    use_dashboard(httpx.ASGITransport(app=fake.app))
    reserved = add_plot("السادات", "المحور المركزى", "38", 500)
    available = add_plot("القاهرة الجديدة", "الامتداد الجنوبى بالقرب من ديستركت 5", "163", 594)
    ambiguous = add_plot("العبور الجديدة", "الحى الخامس", "500", 400)
    mismatch = add_plot("العبور الجديدة", "الحى العاشر", "612", 500)
    before = {k: p["status"] for k, p in fake.PLOTS.items()}

    for i in (reserved, available, ambiguous, mismatch):
        await main.on_new_plot(i)  # auto mode is off -> verify
    assert len(main._queued) == 4, "on_new_plot must only enqueue, never wait on the dashboard"
    await drain()

    r = row(reserved)
    assert (r["status"], r["dashboard_id"], r["note"]) == ("done", "7002", AUTO_NOTE), r
    for i in (available, ambiguous, mismatch):
        r = row(i)
        assert (r["status"], r["note"], r["suggest_id"]) == ("pending", None, None), r
    assert fake.POSTS == [], "verify must never send update-status"
    assert {k: p["status"] for k, p in fake.PLOTS.items()} == before
    assert db.q("SELECT 1 FROM log WHERE action='auto_verified' AND plot_id=?", (reserved,))


async def test_unreachable_and_unconfigured():
    def refuse(request):
        raise httpx.ConnectError("connection refused", request=request)
    use_dashboard(httpx.MockTransport(refuse))
    p = add_plot("السادات", "المحور المركزى", "39", 500)
    await main.verify(p)
    assert row(p)["status"] == "pending" and row(p)["note"] is None
    assert db.q("SELECT 1 FROM log WHERE action='verify_error' AND plot_id=?", (p,))

    os.environ["DASHBOARD_BASE_URL"] = ""
    try:
        await main.verify(p)  # skipped silently
        assert row(p)["status"] == "pending"
        assert main.enqueue_pending() == []
    finally:
        os.environ["DASHBOARD_BASE_URL"] = "http://fake"


async def test_auto_network_error_retries_instead_of_review():
    """2026-12-13: an auto reservation hit a timeout (empty message) and sat in review with a confident match.
    A network error now leaves the row pending, and the recheck tries the auto reservation again."""
    def timeout(request):
        raise httpx.ReadTimeout("", request=request)
    use_dashboard(httpx.MockTransport(timeout))
    p = add_plot("الشيخ زايد", "الحى الأول", "880", 400)
    await main.approve(p, by="auto")
    r = row(p)
    assert r["status"] == "pending" and "ReadTimeout" in r["note"], r
    assert db.q("SELECT 1 FROM log WHERE action='approve_error' AND plot_id=?", (p,))

    # manual approvals and doubts still go to review, now with a readable message
    q = add_plot("الشيخ زايد", "الحى الأول", "881", 400)
    await main.approve(q, by="manual")
    assert (row(q)["status"], row(q)["note"]) == ("failed", "ReadTimeout")
    db.update_plot(q, status="rejected")

    use_dashboard(httpx.ASGITransport(app=fake.app))
    db.set_setting("auto_mode", "1")
    try:
        main.enqueue_pending()
        await drain()
    finally:
        db.set_setting("auto_mode", "0")
    assert (row(p)["status"], row(p)["dashboard_id"]) == ("done", "9500"), row(p)
    assert fake.POSTS == ["9500"]
    fake.POSTS.clear()


async def test_verify_pending_endpoint():
    use_dashboard(httpx.ASGITransport(app=fake.app))
    # reserved by hand in the dashboard after the message arrived
    p = add_plot("العبور الجديدة", "الحى 24 -منطقة TJ", "271", 500)
    assert (await main.verify_pending())["done"] == 0
    fake.PLOTS["8905"]["status"] = "reserved"
    main._search_cache.clear()
    r = await main.verify_pending()
    assert r["done"] == 1 and r["checked"] >= 1, r
    assert main._batch == {"total": r["checked"], "checked": r["checked"], "done": 1}, main._batch
    assert row(p)["status"] == "done" and fake.POSTS == []


async def test_approve_unchanged():
    """approve() on top of find_target still reserves, and still flags region mismatches."""
    use_dashboard(httpx.ASGITransport(app=fake.app))
    available = db.q("SELECT id FROM plots WHERE plot='163'")[0]["id"]
    mismatch = db.q("SELECT id FROM plots WHERE plot='612'")[0]["id"]
    assert (await main.approve(available))["status"] == "done"
    assert fake.POSTS == ["9414"] and fake.PLOTS["9414"]["status"] == "reserved"
    r = await main.approve(mismatch)
    assert (r["status"], r["suggest_id"]) == ("failed", "8908"), r
    # right region and number, but Telegram says 685 m² and the dashboard 583.3 -> suggest, don't reserve
    p = add_plot("العبور الجديدة", "الحى 24 -منطقة TJ", "777", 685)
    r = await main.approve(p)
    assert (r["status"], r["suggest_id"]) == ("failed", "8909") and "المساحة" in r["note"], r
    assert "8909" not in fake.POSTS and fake.PLOTS["8909"]["status"] == "available"


async def test_link_region_rechecks_saved_suggestion():
    from fastapi import HTTPException
    use_dashboard(httpx.ASGITransport(app=fake.app))
    posts = len(fake.POSTS)
    # a suggestion saved by older matching rules: plot 777 now points at 8909, not 8908
    p = db.q("SELECT id FROM plots WHERE plot='777'")[0]["id"]
    db.update_plot(p, suggest_id="8908", suggest_region="الحى 24 -منطقة TJ", note="old")
    try:
        await main.link_region(p)
        raise AssertionError("a stale suggestion must not be acted on")
    except HTTPException as e:
        assert e.status_code == 409
    r = row(p)
    assert (r["status"], r["suggest_id"]) == ("failed", "8909") and "المساحة" in r["note"], r
    assert len(fake.POSTS) == posts and not db.q("SELECT 1 FROM region_aliases")

    # a current suggestion still links: plot 612, region named differently -> alias learned, row done
    m = db.q("SELECT id FROM plots WHERE plot='612'")[0]["id"]
    r = await main.link_region(m)
    assert (r["status"], r["dashboard_id"]) == ("done", "8908"), r
    assert db.get_region_alias("العبور الجديدة", "الحى العاشر") == "الحى 24 -منطقة TJ"
    assert len(fake.POSTS) == posts, "8908 was already reserved, nothing to send"


async def test_search_reads_every_page():
    """q is a substring search, so a short number can exceed one page (real q=10: 655 rows > 500).
    السادات C10 sat on page 2 and came back "not found"."""
    use_dashboard(httpx.ASGITransport(app=fake.app))
    old, dashboard.PER_PAGE = dashboard.PER_PAGE, 1
    try:
        rows = await dashboard.search("38")  # 7001 (العبور) on page 1, 7002 (السادات) on page 2
        assert sorted(r["id"] for r in rows) == ["7001", "7002"], rows
        tg = {"city": "السادات", "sector": "المحور المركزى", "plot": "38", "area": 500}
        assert [c["id"] for c in dashboard.match(tg, rows)[0]] == ["7002"]
    finally:
        dashboard.PER_PAGE = old


async def test_choices_and_refresh_failed():
    """Two sub-plots fit equally (السادات "56-1-1" 630.0 vs "56-1-2" 630.5, Telegram says 630): the row keeps both as
    choices and the user picks one. refresh_failed() re-matches rows in review without reserving anything."""
    from fastapi import HTTPException
    use_dashboard(httpx.ASGITransport(app=fake.app))
    for i, plot, area in (("8801", "56-1-1", 630.0), ("8802", "56-1-2", 630.5)):
        fake.PLOTS[i] = dict(plot=plot, phase="1", city="السادات", region="الحى المتميز", nb="المجاورة 1", area=area,
                             status="available")
    p = add_plot("السادات", "الحى المتميز", "56", 630, block="المجاورة 1- منطقة D")
    posts = len(fake.POSTS)
    r = await main.approve(p)
    assert r["status"] == "failed" and [c["id"] for c in main.json.loads(r["choices"])] == ["8801", "8802"], r
    assert len(fake.POSTS) == posts

    # an old note (from before a matching fix) is refreshed, read-only
    db.update_plot(p, note="old note", choices=None, suggest_id="4702")
    assert await main.refresh_failed() >= 1
    r = row(p)
    assert r["note"] != "old note" and r["suggest_id"] is None and r["choices"], r
    assert len(fake.POSTS) == posts, "refresh_failed never reserves"
    assert await main.refresh_failed() == 0, "nothing changed -> rows left alone"

    # the "اختار من مدينتي" list: every plot with that number, the likeliest first, read-only
    c = await main.candidates(p)
    assert [x["id"] for x in c["items"][:2]] == ["8801", "8802"] and c["items"][0]["same_area"], c
    assert len(fake.POSTS) == posts

    try:  # a plot that no longer exists can't be picked (stale page)
        await main.approve_one(p, dashboard_id="999999")
        raise AssertionError("a missing plot must be refused")
    except HTTPException as e:
        assert e.status_code == 409
    assert row(p)["status"] == "failed" and len(fake.POSTS) == posts
    assert await dashboard.search("not-the-plot") == []
    r = await main.approve_one(p, dashboard_id="8802", q="not-the-plot")
    assert (r["status"], r["dashboard_id"], r["choices"]) == ("done", "8802", None), r
    assert fake.POSTS[-1] == "8802" and fake.PLOTS["8801"]["status"] == "available"


async def test_short_numbers_fall_back_to_city_zones():
    """q=1 matches >10000 madinty plots, so the paged read stops early and missed the plot (248 old rows, 2026-12-15).
    A cut-off search is read again zone by zone for the message's city."""
    use_dashboard(httpx.ASGITransport(app=fake.app))
    old = dashboard.PER_PAGE, dashboard.MAX_PAGES
    dashboard.PER_PAGE = dashboard.MAX_PAGES = 1
    try:  # page 1 of q=38 holds only 7001 (العبور); 7002 is in السادات
        assert [r["id"] for r in await dashboard.search("38")] == ["7001"]
        assert {r["id"] for r in await dashboard.search_in_city("38", "السادات")} == {"7002"}
        assert {r["id"] for r in await dashboard.search_in_city("38", "مدينة مش موجودة")} == {"7001"}
    finally:
        dashboard.PER_PAGE, dashboard.MAX_PAGES = old
    # a short number goes to the city's zones even when nothing is cut off; a longer one keeps the global search
    assert {r["id"] for r in await dashboard.search_in_city("38", "السادات")} == {"7002"}
    old_short, dashboard.SHORT_NUMBER = dashboard.SHORT_NUMBER, 1
    try:
        assert {r["id"] for r in await dashboard.search_in_city("38", "السادات")} >= {"7001", "7002"}
    finally:
        dashboard.SHORT_NUMBER = old_short


async def test_candidates_region_and_id():
    use_dashboard(httpx.ASGITransport(app=fake.app))
    p = add_plot("العبور الجديدة", "الحى 24 -منطقة TJ", "271", 500)
    posts = list(fake.POSTS)
    zones = await dashboard.zones()
    assert {z["id"] for z in zones} == {"1", "2", "3", "4", "5"}, zones
    label = next(z["label"] for z in zones if z["id"] == "2")
    assert (await main.dashboard_zones())["zones"] == zones
    assert await dashboard.plot_ref("7002") == ("38", "4")
    old = dashboard.PER_PAGE, dashboard.MAX_PAGES
    dashboard.PER_PAGE = dashboard.MAX_PAGES = 1
    try:  # 7001 is the first global hit for 38; 7002 must be found in its own zone.
        assert (await dashboard.get_plot("7002"))["id"] == "7002"
    finally:
        dashboard.PER_PAGE, dashboard.MAX_PAGES = old
    assert await dashboard.get_plot("999999") is None

    c = await main.candidates(p, q="7", region=label, dashboard_id=None)
    assert {x["id"] for x in c["items"]} == {"8905", "8909"} and c["zones"] == [label], c
    c = await main.candidates(p, q="", region="الحى 24", dashboard_id=None)
    assert {x["id"] for x in c["items"]} == {"8905", "8908", "8909"} and c["q"] == "", c
    c = await main.candidates(p, q=None, region=label, dashboard_id=None)
    assert len(c["items"]) == 3 and c["q"] == "", c
    c = await main.candidates(p, q="wrong", region="unknown", dashboard_id="7002")
    assert [x["id"] for x in c["items"]] == ["7002"] and c["zones"] == [], c
    c = await main.candidates(p, q=None, region=None, dashboard_id="999999")
    assert c["items"] == [], c
    c = await main.candidates(p, q=None, region="unknown", dashboard_id=None)
    assert c["items"] == [] and c["zones"] == [], c
    assert fake.POSTS == posts, "picker searches must never send update-status"


async def test_compare_day():
    """The dashboard's own "reserved on D" list vs Telegram, one plot per bucket. Read-only."""
    use_dashboard(httpx.ASGITransport(app=fake.app))
    D, city, region = "2030-01-15", "العبور الجديدة", "الحى 24 -منطقة TJ"
    for i, plot, at in [("9001", "101", D), ("9002", "102", D), ("9003", "103", D), ("9004", "104", D),
                        ("9005", "105", "2030-01-14"), ("9006", "107", D), ("9007", "108", D)]:
        fake.PLOTS[i] = dict(plot=plot, phase="1", city=city, region=region, nb="", area=500, status="reserved",
                             at=f"{at} 10:00 AM")

    def tg(plot, posted, **fields):
        r = dict(day_count=None, city=city, sector=region, block="", plot=plot, area=500, features=None,
                 down_payment=None, project_reserved=None, project_total=None)
        pid = db.insert_plot(next(_msg_ids), f"{posted}T09:00:00", r, plot_key(r), "test")
        db.update_plot(pid, **fields)
        return pid
    ok = tg("101", D, status="done", dashboard_id="9001")
    other = tg("102", "2030-01-14", status="done", dashboard_id="9002")   # yesterday's message
    manual = tg("103", D, status="done", note="اتحدّثت يدوي")                # ticked by hand, no link
    waiting = tg("106", D)                                                  # still pending
    later = tg("105", D, status="done", dashboard_id="9005")  # the dashboard reserved it another (UTC) day
    # reserved by our own fix buttons that day, to match the official status: not "wrong"
    db.x("INSERT INTO log(at, action, detail) VALUES (?,?,?)",
         (f"{D}T13:00:00", "official_fix", "reserve -> dashboard #9006, official #1"))
    db.x("INSERT INTO log(at, action, detail) VALUES (?,?,?)",
         (f"{D}T13:01:00", "source_fix", "eltaiseer says reserved since 2030-01-02 10:00:00: madinty #9007 108 (x) reserved"))
    db.x("INSERT INTO log(at, action, detail) VALUES (?,?,?)",  # another day's fix doesn't count
         ("2030-01-10T13:00:00", "official_fix", "reserve -> dashboard #9004, official #2"))
    posts = len(fake.POSTS)

    r = await main.compare_day(D)
    assert (r["telegram"], r["dashboard"], r["ok"]) == (4, 6, 1), r
    assert [d["id"] for d in r["fixed"]] == ["9006", "9007"], r["fixed"]  # 102 was posted the day before
    assert [d["id"] for d in r["wrong"]] == ["9004"], r["wrong"]
    assert [(d["id"], d["our"]["id"]) for d in r["likely"]] == [("9003", manual)]
    assert [(d["id"], d["our"]["id"]) for d in r["other_day"]] == [("9002", other)]
    assert [p["id"] for p in r["not_reserved"]] == [waiting] and ok
    assert [(d["id"], d["our"]["id"], d["reserved_local"]) for d in r["tg_other_day"]] ==         [("9005", later, "2030-01-14T12:00:00")], r["tg_other_day"]
    # every number accounted for on both sides
    assert r["telegram"] == r["ok"] + len(r["likely"]) + len(r["tg_other_day"]) + len(r["not_reserved"])
    assert r["dashboard"] == r["ok"] + len(r["other_day"]) + len(r["likely"]) + len(r["fixed"]) + len(r["wrong"])
    # madinty's تاريخ الحجز is UTC: 10:00 AM there is noon in Cairo
    assert (r["wrong"][0]["reserved_at"], r["wrong"][0]["reserved_local"]) == (f"{D} 10:00 AM", f"{D}T12:00:00")
    assert len(fake.POSTS) == posts, "comparing is read-only"

    # the background check warns once per wrong plot, not on every run
    await main.compare_and_warn(D)
    await main.compare_and_warn(D)
    warned = db.q("SELECT * FROM notifications WHERE kind='wrong'")
    assert len(warned) == 1 and "104" in warned[0]["title"] and warned[0]["important"], warned
    assert "12:00 م" in warned[0]["body"], warned[0]["body"]

    # the header badge carries today's result only
    assert main.state()["compare"] is None


async def test_new_reservations_jump_the_backlog():
    """A backlog of read-only checks on old rows never delays today's new reservation."""
    def old_row(plot):
        r = dict(day_count=None, city="السادات", sector="x", block="", plot=plot, area=500, features=None,
                 down_payment=None, project_reserved=None, project_total=None)
        return db.insert_plot(next(_msg_ids), "2026-01-01T10:00:00", r, plot_key(r), "test")
    order = []
    real_verify, real_approve = main.verify, main.approve
    async def fake_verify(pid): order.append(("verify", pid))
    async def fake_approve(pid, **kw): order.append(("approve", pid))
    main.verify, main.approve = fake_verify, fake_approve
    auto = db.get_setting("auto_mode")
    db.set_setting("auto_mode", "1")
    try:
        backlog = [old_row(f"9{i}") for i in range(5)]
        today = add_plot("السادات", "x", "77", 500)
        for i in backlog:
            main.enqueue(i, "verify")
        main.enqueue(today, "verify")      # today's check before the old ones
        new = add_plot("السادات", "x", "78", 500)
        main.enqueue(new, "new")           # a new reservation first of all
        main.enqueue(backlog[3], "new")    # an upgrade: runs once, as 'new'
        await drain()
        assert order[:3] == [("approve", new), ("approve", backlog[3]), ("verify", today)], order
        assert sorted(order[3:]) == sorted(("verify", i) for i in backlog if i != backlog[3]), order
        assert len(order) == 7, "every plot runs once"
        # after a restart: a row queued in auto mode whose job never ran comes back as 'new'; the rest only as checks
        lost = add_plot("السادات", "x", "79", 500)
        await main.on_new_plot(lost)
        main._queued.clear(); main._kinds.clear()   # the restart
        while not main._jobs.empty(): main._jobs.get_nowait(); main._jobs.task_done()
        main.enqueue_pending()
        assert main._kinds[lost] == "new", main._kinds
        assert main._kinds[today] == "verify" and main._kinds[backlog[0]] == "verify", main._kinds
        await drain()
    finally:
        main.verify, main.approve = real_verify, real_approve
        db.set_setting("auto_mode", auto or "0")


async def test_cross_source_rows_merge_on_link():
    """Different blocks can identify one dashboard plot; only disjoint sources merge."""
    use_dashboard(httpx.ASGITransport(app=fake.app))
    first = add_plot("السادات", "المحور المركزى", "964", 500, block="المحور المركزى")
    same_source = add_plot("السادات", "المحور المركزى", "964", 500, block="المحور المركزى الثانى")
    r = dict(day_count=None, city="السادات", sector="المحور المركزى", block="المحور المركزى الأول",
             plot="964", area=500, features=None, down_payment=None, project_reserved=None, project_total=None)
    second, outcome = db.insert_event("eltaiseer", "9700:reserved", db.now(), r, "official row")
    assert outcome == "new" and second not in (first, same_source)
    assert row(first)["ident"] != row(second)["ident"]
    posts = list(fake.POSTS)

    await main.verify(first)
    await main.verify(same_source)
    assert all((row(p)["status"], row(p)["dashboard_id"]) == ("done", "9700")
               for p in (first, same_source)), "same-source links must stay done"
    result = await main.verify(second)
    assert result["status"] == "duplicate", result
    assert result["note"] == f"نفس القطعة جت من مصدر تاني (#{first})", result
    assert result["done_at"] is None
    assert (row(first)["status"], row(first)["sources"]) == ("done", "telegram,eltaiseer")
    assert row(same_source)["sources"] == "telegram"
    assert db.q("SELECT detail FROM log WHERE action='merged' AND plot_id=?", (second,)) == [
        {"detail": f"-> #{first}"}]
    assert not db.q("SELECT 1 FROM log WHERE action='auto_verified' AND plot_id=?", (second,))
    assert fake.POSTS == posts, "merging during verify must stay read-only"

    # Sharing any source prevents a merge, even when the source lists differ.
    overlap = add_plot("السادات", "المحور المركزى", "964", 500, block="المحور المركزى الثالث")
    await main.verify(overlap)
    assert (row(overlap)["status"], row(overlap)["dashboard_id"]) == ("done", "9700")


async def test_bulk_actions_and_guards():
    from unittest.mock import patch
    ids = [add_plot('bulk', 'bulk', str(n), 500) for n in range(6)]
    for pid, status in zip(ids, ('pending', 'failed', 'done', 'rejected', 'duplicate', 'pending')):
        db.update_plot(pid, status=status)
    posts = list(fake.POSTS)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=main.app), base_url='http://panel') as client:
        async def bulk(action, selected):
            return await client.post('/api/plots/bulk', json=dict(action=action, ids=selected))

        assert (await bulk('bad', ids)).status_code == 400
        assert (await bulk('reset', [ids[0]] * 1001)).status_code == 400
        assert (await bulk('mark-done', ids[:5] + [999999])).json() == dict(changed=2, skipped=4)
        assert row(ids[0])['note'] == 'اتحدّثت يدوي'
        assert (await bulk('reject', ids)).json() == dict(changed=1, skipped=5)
        assert (await bulk('reset', ids)).json() == dict(changed=6, skipped=0)
        assert all(row(pid)['status'] == 'pending' and row(pid)['note'] is None for pid in ids)
        db.update_plot(ids[1], status='failed')
        with patch.object(main, 'enqueue') as enqueue:
            assert (await bulk('verify', ids[:2] + [999999])).json() == dict(queued=1)
            enqueue.assert_called_once_with(ids[0], 'verify')
        assert (await bulk('reset', ids[:1])).json() == dict(changed=0, skipped=1)
        assert (await bulk('reject', ids[:2])).json() == dict(changed=2, skipped=0)
    for action, pid in (('mark_done', ids[0]), ('reject', ids[1]), ('reset', ids[2])):
        assert db.q('SELECT 1 FROM log WHERE action=? AND plot_id=?', (action, pid))
    assert fake.POSTS == posts


async def test_summary_and_stats():
    from datetime import datetime
    from unittest.mock import patch
    day = '2025-07-15'
    ids = [add_plot('summary', 'summary', str(n), 500) for n in range(6)]
    for n, (pid, status) in enumerate(zip(ids, ('done', 'pending', 'failed', 'duplicate', 'rejected', 'done'))):
        db.x('UPDATE plots SET posted_at=?, status=?, source=?, sources=? WHERE id=?',
             (f'{day}T{n:02d}:00:00', status, ('telegram', 'eltaiseer', 'rabie')[n % 3],
              'telegram,eltaiseer' if n == 0 else 'telegram', pid))
    previous = add_plot('stats', 'stats', 'previous', 500)
    db.x('UPDATE plots SET posted_at=? WHERE id=?', ('2025-07-14T23:00:00', previous))
    with patch.object(main, '_last_compare', dict(day=day, wrong=2)):
        summary = main.day_summary(day)
        assert summary['total'] == 6 and summary['counts'] == dict(done=2, pending=1, failed=1, duplicate=1, rejected=1)
        assert summary['sources'] == dict(telegram=2, eltaiseer=2, rabie=2)
        assert summary['confirmed'] == 1 and summary['wrong'] == 2
        assert summary['unparsed'] == 0 and summary['missing'] == []
        assert main.day_summary('2025-07-14')['wrong'] is None
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=main.app), base_url='http://panel') as client:
            assert (await client.get('/api/summary', params=dict(day=day))).json() == summary
            stats = (await client.get('/api/stats', params=dict(day=day, days=2))).json()
            assert len(stats['hours']) == 24 and sum(stats['hours']) == 4
            assert stats['hours'][:6] == [1, 1, 1, 0, 0, 1]
            assert stats['days'] == [dict(day='2025-07-14', total=1, done=0, pending=1, failed=0),
                                     dict(day=day, total=4, done=2, pending=1, failed=1)]
            assert len((await client.get('/api/stats')).json()['days']) == 7
            for days in (0, 32):
                assert (await client.get('/api/stats', params=dict(days=days))).status_code == 422
    assert not main.summary_due(datetime(2025, 7, 15, 23, 49), None)
    assert main.summary_due(datetime(2025, 7, 15, 23, 50), None)
    assert not main.summary_due(datetime(2025, 7, 15, 23, 59), day)


async def test_backup_and_notification_retention():
    import sqlite3
    from contextlib import closing
    from datetime import datetime, timedelta
    from app import backup
    with tempfile.TemporaryDirectory() as directory:
        dest = Path(directory)
        path = backup.backup_now(dest)
        with closing(sqlite3.connect(path)) as conn:
            assert conn.execute("SELECT name FROM sqlite_master WHERE name='plots'").fetchone()
            assert conn.execute('SELECT COUNT(*) FROM plots').fetchone()[0] == db.q('SELECT COUNT(*) n FROM plots')[0]['n']
        assert backup.backup_now(dest) == path
        for n in range(15):
            (dest / f'data-2000-01-{n + 1:02d}.sqlite3').touch()
        backup.prune(dest)
        assert len(list(dest.glob('data-*.sqlite3'))) == 14
        assert path.exists() and not (dest / 'data-2000-01-01.sqlite3').exists()
    now = datetime.now(db.TZ)
    ids = []
    for days, read in ((91, 1), (91, 0), (89, 1)):
        ids.append(db.x("INSERT INTO notifications(at,kind,title,read,level) VALUES(?,?,?,?,'info')",
                        ((now - timedelta(days=days)).isoformat(), 'test', 'اختبار', read)))
    logs = db.q('SELECT * FROM log')
    db.prune_notifications()
    assert not db.q('SELECT 1 FROM notifications WHERE id=?', (ids[0],))
    assert all(db.q('SELECT 1 FROM notifications WHERE id=?', (pid,)) for pid in ids[1:])
    assert db.q('SELECT * FROM log') == logs
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=main.app), base_url='http://panel') as client:
        response = await client.post('/api/backup')
        assert response.status_code == 200 and response.json()['size'] > 0
        assert (db.DB_PATH.parent / 'backups' / response.json()['file']).exists()


async def test_summary_loop_sends_once():
    from datetime import datetime
    from unittest.mock import patch
    day = '2025-07-15'
    sent = db.get_setting('summary_sent')
    db.set_setting('summary_sent', '')
    ticks = 0

    async def tick(seconds):
        nonlocal ticks
        assert seconds == 60
        ticks += 1
        if ticks == 2:
            raise asyncio.CancelledError

    try:
        with patch.object(main, 'datetime') as clock, patch.object(main.asyncio, 'sleep', tick), \
             patch.object(main, 'notify') as notify:
            clock.now.return_value = datetime(2025, 7, 15, 23, 50, tzinfo=db.TZ)
            try:
                await main.summary_loop()
            except asyncio.CancelledError:
                pass
            notify.assert_called_once()
            args, kwargs = notify.call_args
            assert args[:2] == ('summary', f'📊 ملخص يوم {day}') and kwargs['important']
            assert 'التليجرام 2' in args[2] and 'التيسير 2' in args[2] and 'م. ربيع 2' in args[2]
            assert '0 ' not in args[2]
            assert db.get_setting('summary_sent') == day
        with patch.object(db, 'unparsed', return_value=[{}, {}]), \
             patch.object(db, 'missing_day_counts', return_value=[3, 4]):
            summary = main.day_summary(day)
            assert summary['unparsed'] == 2 and summary['missing'] == [3, 4]
    finally:
        if sent is None:
            db.x("DELETE FROM settings WHERE key='summary_sent'")
        else:
            db.set_setting('summary_sent', sent)


async def test_release_callback_runs_in_background():
    from unittest.mock import patch
    entered, finish = asyncio.Event(), asyncio.Event()
    rows = [dict(pid='release')]

    async def check(source, changed):
        assert source is main.eltaiseer and changed is rows
        entered.set()
        await finish.wait()
        raise RuntimeError('fake release failure')

    with patch.object(main.official, 'check_rows', check), patch.object(main.logging, 'exception'), \
         patch.object(db, 'log') as log:
        await main.on_release(rows)
        await entered.wait()
        tasks = list(main._release_tasks)
        assert len(tasks) == 1 and not tasks[0].done()
        finish.set()
        await asyncio.gather(*tasks)
        log.assert_called_once_with('error', detail='official release: fake release failure')
    assert not main._release_tasks


async def run():
    main.JOB_DELAY = 0
    worker = asyncio.create_task(main.worker())
    try:
        for name, fn in list(globals().items()):
            if name.startswith("test_"):
                await fn(); print("✓", name)
    finally:
        worker.cancel()


if __name__ == "__main__":
    asyncio.run(run())
