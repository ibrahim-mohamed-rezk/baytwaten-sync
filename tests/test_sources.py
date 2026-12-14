"""Run: python -m tests.test_sources. Source dedupe with a throwaway DB, no network."""
import asyncio
import inspect
import os
import tempfile
from pathlib import Path

from app.console import utf8_console

utf8_console()
os.environ["SYNC_DB_PATH"] = str(Path(tempfile.mkdtemp()) / "test.sqlite3")
os.environ.update(DASHBOARD_BASE_URL="http://fake", DASHBOARD_EMAIL="any", DASHBOARD_PASSWORD="pw",
                  DASHBOARD_COOKIE="", TG_API_ID="", TG_API_HASH="")
from app import db  # noqa: E402

db.set_setting("win_notify", 0)
from app import main  # noqa: E402


def ev(city, block, plot, area, sector=None):
    return dict(city=city, block=block, plot=plot, area=area, sector=sector, day_count=None,
                features=None, down_payment=None, project_reserved=None, project_total=None, updated_at=None)


def one(plot_id):
    return db.q("SELECT * FROM plots WHERE id=?", (plot_id,))[0]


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
    assert out == "new" and one(again)["status"] == "duplicate"
    later, out = db.insert_event("eltaiseer", "9:2026-12-14 09:00:00", "2026-12-14T09:00:00", ev("السادات", "المجاورة 5", "88", 500), "r")
    assert out == "new" and later not in (first, again)
    p, _ = db.insert_event("telegram", "2003", "2026-12-14T10:00:00", ev("بدر", "الحى 3", "7", 500), "m", msg_id=2003)
    db.insert_event("eltaiseer", "5:2026-12-14 10:01:00", "2026-12-14T10:01:00", ev("بدر", "الحى 3", "7", 620), "r")
    assert one(p)["status"] == "failed" and "المساحة" in one(p)["note"]
    assert one(p)["note"] == "المصادر مختلفة في المساحة: التليجرام 500 م² والتيسير 620 م²"
    assert db.q("SELECT 1 FROM log WHERE action='source_conflict' AND plot_id=?", (p,))


def test_plots_api_lists_every_source_newest_first():
    rows = main.plots(day="2026-12-14")
    assert rows == sorted(rows, key=lambda r: (r["posted_at"], r["msg_id"]), reverse=True)
    assert any(r["msg_id"] < 0 for r in rows)


def test_handled_area_conflict_notifies_without_changing_status():
    r = ev("بدر", "الحى 4", "9", 500)
    pid, _ = db.insert_event("telegram", "3001", "2026-12-14T12:00:00", r, "m", msg_id=3001)
    db.update_plot(pid, status="done", dashboard_id="42")
    r["area"] = 501
    assert db.insert_event("eltaiseer", "conflict:done", "2026-12-14T12:01:00", r, "r") == (pid, "confirmed")
    assert one(pid)["status"] == "done" and one(pid)["dashboard_id"] == "42"
    assert db.q("SELECT 1 FROM notifications WHERE kind='edit' AND important=1 AND plot_id=?", (pid,))
    db.add_source(pid, "eltaiseer")
    assert one(pid)["sources"] == "telegram,eltaiseer"


def test_same_source_after_confirmation_and_negative_ids():
    r = ev("بدر", "الحى 4", "9", 500)
    pid, out = db.insert_event("eltaiseer", "repeat:done", "2026-12-14T12:02:00", r, "r")
    assert out == "new" and one(pid)["status"] == "duplicate"
    ids = [r["msg_id"] for r in db.q("SELECT msg_id FROM plots WHERE msg_id < 0 ORDER BY id")]
    assert ids[0] == -1 and all(b == a - 1 for a, b in zip(ids, ids[1:]))
    assert db.ident("أكتوبر الجديدة", None, "٥") == db.ident("اكتوبر الجديده", "", "5")


async def run():
    for name, fn in list(globals().items()):
        if name.startswith("test_"):
            result = fn()
            if inspect.isawaitable(result):
                await result
            print("✓", name)


if __name__ == "__main__":
    asyncio.run(run())
