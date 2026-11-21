"""Run: python -m tests.test_listener

Resync / refetch / unparsed logging against a fake Telethon client and a throwaway SQLite file.
No Telegram account, no network, data.sqlite3 untouched.
"""
import asyncio
import os
import tempfile
from datetime import datetime, timedelta, timezone
from pathlib import Path

from app.console import utf8_console

utf8_console()
os.environ["SYNC_DB_PATH"] = str(Path(tempfile.mkdtemp()) / "test.sqlite3")
from app import db, listener as L  # noqa: E402
db.set_setting("win_notify", 0)  # important events would otherwise pop real Windows notifications
from tests.test_parser import messages  # noqa: E402

RESERVATIONS = [m for m in messages() if "تم حجز قطعة" in m]  # skips the hourly summary
BROKEN = "🏗 تم حجز قطعة (إجمالي اليوم : 99)\n🏙 مدينة\n   رقم القطعه 5"  # no "• رقم القطعة:" field


class FakeMessage:
    def __init__(self, msg_id, text, minutes_ago=0):
        self.id, self.message = msg_id, text
        self.date = datetime.now(timezone.utc) - timedelta(minutes=minutes_ago)


class FakeClient:
    """iter_messages() the way Telethon does it: newest first, or oldest first with reverse=True;
    min_id/offset_date bound the range, limit caps it."""
    def __init__(self, msgs):
        self.msgs = msgs

    def is_connected(self):
        return True

    async def is_user_authorized(self):
        return True

    async def iter_messages(self, channel, limit=None, min_id=0, reverse=False, offset_date=None):
        ms = sorted((m for m in self.msgs if m.id > min_id), key=lambda m: m.id, reverse=not reverse)
        if offset_date and reverse:
            ms = [m for m in ms if m.date >= offset_date]
        for m in ms[:limit]:
            yield m


def make_listener(msgs) -> L.Listener:
    lst = L.Listener()
    lst.client, lst.channel = FakeClient(msgs), object()
    return lst


def saved(msg_id) -> bool:
    return bool(db.q("SELECT 1 FROM plots WHERE msg_id=?", (msg_id,)))


async def test_resync_recovers_older_than_last_msg_id():
    msgs = [FakeMessage(100 + i, t, minutes_ago=30 - i) for i, t in enumerate(RESERVATIONS)]
    lst = make_listener(msgs)
    missed = msgs[2]
    for m in msgs:
        if m is not missed:
            await lst.save_message(m)  # push updates for everything but one
    assert int(db.get_setting("last_msg_id")) > missed.id and not saved(missed.id)

    assert await lst.catch_up() == 0, "catch-up starts after last_msg_id, so it can't see the missed one"
    assert await lst.resync() == 1 and saved(missed.id)
    assert db.q("SELECT detail FROM log WHERE action='resync_recovered'")[0]["detail"] == "recovered 1"
    assert await lst.resync() == 0, "resync is idempotent"


async def test_refetch_today_reaches_past_the_resync_window():
    first = FakeMessage(200, RESERVATIONS[0].replace("رقم القطعة: 172", "رقم القطعة: 9172"))
    msgs = [first] + [FakeMessage(201 + i, t) for i, t in enumerate(RESERVATIONS)]
    lst = make_listener(msgs)
    old_limit, L.RESYNC_LIMIT = L.RESYNC_LIMIT, 3
    try:
        await lst.resync()
        assert not saved(200), "outside the resync window"
        assert await lst.refetch_today() >= 1 and saved(200)
    finally:
        L.RESYNC_LIMIT = old_limit


async def test_unparsed_is_logged_once_and_clears_when_saved():
    today = datetime.now(db.TZ).date().isoformat()
    broken = FakeMessage(300, BROKEN)
    lst = make_listener([broken])
    await lst.resync(); await lst.resync()
    [u] = db.unparsed_today(today)
    assert u["msg_id"] == 300 and u["text"] == BROKEN, "the full text is kept for /unparsed"
    assert len(db.q("SELECT 1 FROM log WHERE action='unparsed'")) == 1
    # the channel edits it into a parseable message -> the next resync saves it and the alert clears
    broken.message = RESERVATIONS[0].replace("رقم القطعة: 172", "رقم القطعة: 8172")
    assert await lst.resync() == 1 and db.unparsed_today(today) == []


async def test_unparsed_hide_restore_and_reason():
    from app import main
    from app.parser import why_unparsed
    today = datetime.now(db.TZ).date().isoformat()
    # a count above 1 stays unparsed ("تم حجز 1 قطعة", seen 2026-10-29, parses since 2026-11-11)
    text = RESERVATIONS[0].replace("تم حجز قطعة", "تم حجز 2 قطعة")
    lst = make_listener([FakeMessage(310, text)])
    await lst.resync()
    assert 310 in [u["msg_id"] for u in db.unparsed_today(today)]
    assert "أكتر من قطعة" in why_unparsed(text)

    main.unparsed_action(310, "dismiss")
    assert 310 not in [u["msg_id"] for u in db.unparsed_today(today)], "hidden from the panel's alert"
    listed = {u["msg_id"]: u for u in (await main.unparsed_list())["items"]}
    assert listed[310]["dismissed"] and listed[310]["text"] == text and "أكتر من قطعة" in listed[310]["reason"]
    main.unparsed_action(310, "restore")
    assert 310 in [u["msg_id"] for u in db.unparsed_today(today)]
    main.unparsed_action(310, "dismiss")  # leave it hidden for the tests after this one


async def test_insert_plot_dedupes_by_msg_id():
    lst = make_listener([])
    m = FakeMessage(400, RESERVATIONS[1].replace("رقم القطعة: 38", "رقم القطعة: 7038"))
    ids = await asyncio.gather(lst.save_message(m), lst.save_message(m))
    assert ids.count(None) == 1 and len(db.q("SELECT 1 FROM plots WHERE msg_id=400")) == 1, ids


async def test_edits():
    queued = []

    async def on_new_plot(plot_id):
        queued.append(plot_id)
    lst = make_listener([])
    lst.on_new_plot = on_new_plot
    text = RESERVATIONS[0].replace("رقم القطعة: 172", "رقم القطعة: 6172")
    row = lambda msg_id: db.q("SELECT * FROM plots WHERE msg_id=?", (msg_id,))[0]  # noqa: E731

    # not saved before (didn't parse at first) -> the edit saves it
    m = FakeMessage(500, BROKEN)
    assert await lst.save_edit(m) == "ignored"
    m.message = text
    assert await lst.save_edit(m) == "new" and row(500)["status"] == "pending"

    # pending + plot changed -> row updated, logged, queued again
    pid = row(500)["id"]
    queued.clear()
    m.message = text.replace("رقم القطعة: 6172", "رقم القطعة: 6173").replace("500 م²", "510 م²")
    assert await lst.save_edit(m) == "updated"
    r = row(500)
    assert (r["plot"], r["area"], r["raw"]) == ("6173", 510, m.message) and r["plot_key"].endswith("|6173")
    assert queued == [pid]
    assert "plot: 6172 -> 6173" in db.q("SELECT detail FROM log WHERE action='edited' AND plot_id=?", (pid,))[0]["detail"]

    # edit that doesn't touch plot fields (e.g. the update timestamp) -> nothing to do
    assert await lst.save_edit(FakeMessage(500, m.message.replace("11:42", "11:50"))) == "unchanged"

    # not pending any more (maybe reserved already) -> keep the row, log for review
    db.update_plot(pid, status="done")
    m.message = m.message.replace("6173", "6174")
    assert await lst.save_edit(m) == "kept"
    assert row(500)["plot"] == "6173" and row(500)["status"] == "done"
    assert db.q("SELECT 1 FROM log WHERE action='edit_ignored' AND plot_id=?", (pid,))

    # a saved message edited into something unparseable -> logged, row untouched
    assert await lst.save_edit(FakeMessage(500, BROKEN)) == "ignored"
    assert row(500)["plot"] == "6173" and db.q("SELECT 1 FROM log WHERE action='edit_unparsed' AND plot_id=?", (pid,))


async def test_gap_triggers_resync():
    lst = make_listener([])
    calls = []

    async def fake_resync():
        lst._last_resync = L.monotonic()
        calls.append(1)
        return 0
    lst.resync = fake_resync
    old = L.TICK, L.RESYNC_EVERY, L.GAP_RESYNC_EVERY
    # wide margins: Windows sleeps in ~15 ms steps, so tighter timings were flaky
    L.TICK, L.RESYNC_EVERY, L.GAP_RESYNC_EVERY = 0.01, 3600, 0.5
    db.missing_day_counts, real = (lambda day: [67]), db.missing_day_counts
    try:
        task = asyncio.create_task(lst._resync_loop())
        await asyncio.sleep(0.1)
        assert calls == [1], "a gap resyncs right away"
        await asyncio.sleep(0.1)
        assert calls == [1], "but at most once per GAP_RESYNC_EVERY"
        db.missing_day_counts = lambda day: []
        await asyncio.sleep(0.6)
        assert calls == [1], "no gap -> only the periodic RESYNC_EVERY"
        task.cancel()
    finally:
        L.TICK, L.RESYNC_EVERY, L.GAP_RESYNC_EVERY = old
        db.missing_day_counts = real


async def test_gap_hide_and_restore():
    """The channel itself can skip a counter: ✕ hides that gap from the alert (and the resync trigger); restore undoes it."""
    from app.parser import plot_key
    day = "2031-03-03"
    for i, n in ((900001, 10), (900002, 12), (900003, 15)):
        r = dict(day_count=n, city="السادات", sector="x", block="", plot=str(n), area=500, features=None,
                 down_payment=None, project_reserved=None, project_total=None)
        db.insert_plot(i, f"{day}T10:{n:02d}:00", r, plot_key(r), "t")
    assert db.missing_day_counts(day) == [11, 13, 14]
    db.dismiss_gap(day, 13)
    assert db.missing_day_counts(day) == [11, 14] and db.missing_day_counts(day, include_dismissed=True) == [11, 13, 14]
    g = {x["counter"]: x for x in db.gaps() if x["day"] == day}
    assert sorted(g) == [11, 13, 14] and g[13]["dismissed"] and not g[11]["dismissed"]
    assert (g[11]["before"]["day_count"], g[11]["after"]["day_count"]) == (10, 12)
    assert (g[13]["before"]["day_count"], g[13]["after"]["day_count"]) == (12, 15)  # 14 is missing too
    db.dismiss_gap(day, 13, hide=False)
    assert db.missing_day_counts(day) == [11, 13, 14]


async def _append(lst, i):
    lst.append(i)


async def test_refetch_day_reads_only_that_day():
    """A past day the panel wasn't running for: refetch_day() saves that day's messages and nothing outside it."""
    now = datetime.now(db.TZ)
    yesterday = (now - timedelta(days=1)).date().isoformat()
    to_mid = (now - datetime.combine(now.date(), datetime.min.time(), db.TZ)).total_seconds() / 60
    texts = RESERVATIONS[:3]
    msgs = [FakeMessage(950001, texts[0], minutes_ago=to_mid + 60 * 30),  # two days ago
            FakeMessage(950002, texts[1], minutes_ago=to_mid + 60 * 3),   # yesterday 9 PM
            FakeMessage(950003, texts[2], minutes_ago=to_mid / 2)]        # today
    lst = make_listener(msgs)
    for m in msgs:
        db.x("DELETE FROM plots WHERE msg_id=?", (m.id,))
    new, old = [], []
    lst.on_new_plot, lst.on_old_plot = (lambda i: _append(new, i)), (lambda i: _append(old, i))
    r = await lst.refetch_day(yesterday)
    assert [saved(m.id) for m in msgs] == [False, True, False]
    assert r["read"] == 1 and r["added"] == 1, r
    assert len(old) == 1 and not new, "a past day's plots are only checked, never auto-reserved"


async def test_edit_of_an_old_unsaved_message_is_never_reserved():
    """Real 2026-11-11: the channel edited msg 12721 (posted 2026-09-27) at 00:05. Saving it must go to on_old_plot
    (check only), not on_new_plot (auto mode would reserve it)."""
    texts = RESERVATIONS[3:5]
    old_msg, today_msg = FakeMessage(970001, texts[0], minutes_ago=60 * 24 * 45), FakeMessage(970002, texts[1])
    lst = make_listener([])
    for m in (old_msg, today_msg):
        db.x("DELETE FROM plots WHERE msg_id=?", (m.id,))
    new, old = [], []
    lst.on_new_plot, lst.on_old_plot = (lambda i: _append(new, i)), (lambda i: _append(old, i))
    assert await lst.save_edit(old_msg) == "new" and len(old) == 1 and not new
    assert await lst.save_edit(today_msg) == "new" and len(new) == 1 and len(old) == 1


async def test_gap_counter_resets_at_the_channels_midnight():
    """Real 2026-10-31: the channel resets its counter at 11 PM Cairo, so 122..125 then 0, 0 is two runs, not 1..121
    missing. A gap inside a run still counts, and its neighbours come from the same run."""
    from app.parser import day_counter, plot_key
    day = "2031-04-04"
    for i, (n, hh) in enumerate([(122, 21), (123, 21), (125, 21), (0, 23), (1, 23), (3, 23)]):
        r = dict(day_count=n, city="السادات", sector="x", block="", plot=str(n), area=500, features=None,
                 down_payment=None, project_reserved=None, project_total=None)
        db.insert_plot(960001 + i, f"{day}T{hh}:{i:02d}:00", r, plot_key(r), "t")
    assert db.missing_day_counts(day) == [2, 124]
    g = {x["counter"]: x for x in db.gaps() if x["day"] == day}
    assert (g[2]["before"]["day_count"], g[2]["after"]["day_count"]) == (1, 3)
    assert (g[124]["before"]["day_count"], g[124]["after"]["day_count"]) == (123, 125)
    assert day_counter("🏗 تم حجز قطعة (إجمالي اليوم : 122 – 41% من الهدف)") == 122
    assert day_counter("🏗 تم حجز 1 قطعة (إجمالي اليوم : 62)") == 62 and day_counter("كيفية تسجيل الدخول") is None


async def run():
    for name, fn in list(globals().items()):
        if name.startswith("test_"):
            await fn(); print("✓", name)


if __name__ == "__main__":
    asyncio.run(run())
