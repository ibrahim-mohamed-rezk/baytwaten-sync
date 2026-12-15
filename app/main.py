import asyncio
import itertools
import json
import logging
import os
import re
import time
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path

import httpx
from dotenv import load_dotenv

load_dotenv(Path(__file__).resolve().parent.parent / ".env")

from fastapi import FastAPI, HTTPException, Query, Request  # noqa: E402
from fastapi.responses import FileResponse  # noqa: E402
from fastapi.staticfiles import StaticFiles  # noqa: E402
from pydantic import BaseModel  # noqa: E402

from . import backup, dashboard, db  # noqa: E402
from .notify import notify, show_windows_toast, unread_important, windows_enabled  # noqa: E402
from .listener import Listener  # noqa: E402
from .sources import Sources, TelegramSource  # noqa: E402
from .sources.eltaiseer import EltaiseerSource  # noqa: E402
from .sources.rabie import RabieSource  # noqa: E402
from . import official  # noqa: E402
from .parser import _AR_NORMALIZE, normalize, why_unparsed  # noqa: E402

logging.basicConfig(level=logging.INFO)
STATIC = Path(__file__).resolve().parent / "static"


def _label(plot: dict) -> str:
    return f"{plot['city']} – رقم {plot['plot']}"


def _get_plot(plot_id: int) -> dict:
    rows = db.q("SELECT * FROM plots WHERE id=?", (plot_id,))
    if not rows:
        raise HTTPException(404)
    return rows[0]


def _merge_if_linked(plot_id: int, dashboard_id: str) -> bool:
    """Merge into a done row for the same dashboard plot only when no sources overlap."""
    plot = _get_plot(plot_id)
    sources = [s for s in (plot["sources"] or "").split(",") if s]
    for other in db.q("SELECT id, sources FROM plots WHERE dashboard_id=? AND status='done' "
                      "AND id!=? ORDER BY id", (dashboard_id, plot_id)):
        other_sources = {s for s in (other["sources"] or "").split(",") if s}
        if not sources or not other_sources or not other_sources.isdisjoint(sources):
            continue
        for source in sources:
            db.add_source(other["id"], source)
        db.log("merged", plot_id, f"-> #{other['id']}")
        db.update_plot(plot_id, status="duplicate", note=f"نفس القطعة جت من مصدر تاني (#{other['id']})")
        return True
    return False


SEARCH_TTL = 60      # seconds a search result is reused within a batch
JOB_DELAY = 0.3      # pause between background jobs so we don't hammer the dashboard
RECHECK_EVERY = 300  # re-verify rows still pending (someone may reserve them by hand later)
COMPARE_EVERY = 900  # compare today's dashboard reservations with Telegram, warn about unexplained ones
_search_cache: dict[str, tuple[float, list[dict]]] = {}


async def _search(number: str, cached: bool) -> list[dict]:
    hit = _search_cache.get(number)
    if cached and hit and time.monotonic() - hit[0] < SEARCH_TTL:
        return hit[1]
    rows = await dashboard.search(number)
    _search_cache[number] = (time.monotonic(), rows)
    return rows


async def find_target(plot: dict, force_id: str | None = None, cached: bool = False,
                      q: str | None = None) -> tuple[dict | None, bool, dict | None, str | None, list[dict]]:
    """Read-only lookup of the dashboard plot for a Telegram row.

    Returns (target, confident, suggestion, reason, choices). target is set only for a confident single match
    (or force_id); suggestion is the lone candidate in a differently named region; reason says why
    there's no target; choices are the candidates when several fit equally (the user picks one).
    q searches another number than the message's (the user's own pick). Network/auth errors propagate.
    """
    if force_id:
        target = await dashboard.get_plot(force_id)
        if not target:
            return None, False, None, f"القطعة #{force_id} مش موجودة في الداشبورد", []
        return target, True, None, None, []
    found = await _search(q or plot["plot"], cached)
    pool, confident = dashboard.match(plot, found, db.get_region_alias(plot["city"], plot["sector"]))
    if not pool:
        return None, False, None, f"مفيش قطعة رقم {plot['plot']} في {plot['city']} على الداشبورد", []
    if len(pool) > 1:
        return None, False, None, f"لقيت {len(pool)} قطع ممكن تكون هي ومش عارف أختار: " + "، ".join(
            f"{c['plot']} ({c['area']}م²)" for c in pool) + ". اختار الصح من الزراير", pool
    if not confident:
        return None, False, pool[0], None, []
    return pool[0], True, None, None, []


def _choices_json(pool: list[dict]) -> str:
    return json.dumps([{k: c.get(k) for k in ("id", "plot", "region", "area", "status")} for c in pool],
                      ensure_ascii=False)


def _mark_unsure(plot: dict, c: dict) -> None:
    """'failed' with a suggestion; the note says what differs so the user can judge before "اربط وحدّث"."""
    why = []
    if not dashboard.area_matches(c, plot):
        why.append(f"المساحة في الداشبورد {c['area']}م² وفي التليجرام {plot['area']:g}م²")
    if not dashboard.region_ok(c["region"], plot):
        why.append(f"المنطقة في الداشبورد اسمها \"{c['region']}\" ({c['area']}م²)")
    db.update_plot(plot["id"], status="failed", suggest_id=c["id"], suggest_region=c["region"],
                   note=f"القطعة #{c['id']} ({c['plot']}): " + "، و".join(why)
                        + ". لو هي نفس القطعة اضغط \"اربط وحدّث\"")


def _err(e: Exception) -> str:
    """httpx timeouts carry no message: say at least which error it was."""
    return str(e) or type(e).__name__


def _transient(e: Exception) -> bool:
    """madinty unreachable or failing (DNS, connection, timeout, 5xx), as opposed to a doubt about the plot."""
    return isinstance(e, (httpx.TransportError, OSError)) or (
        isinstance(e, httpx.HTTPStatusError) and e.response.status_code >= 500)


async def approve(plot_id: int, by: str = "manual", force_id: str | None = None,
                  cached: bool = False, q: str | None = None) -> dict:
    """Find the plot in the dashboard and mark it reserved.

    Only acts when the match is certain; anything else becomes 'failed' with a note
    (and a suggested dashboard plot when there's exactly one candidate in another region).
    """
    plot = _get_plot(plot_id)
    if plot["status"] == "done":
        return plot
    try:
        target, _, c, reason, choices = await find_target(plot, force_id, cached, q)
        if choices:
            db.update_plot(plot_id, status="failed", note=reason, choices=_choices_json(choices),
                           suggest_id=None, suggest_region=None)
            db.log("approve_unsure", plot_id, f"{by}: {len(choices)} choices")
            notify("review", f"محتاجة مراجعة: {_label(plot)}", reason, level="warning",
                   plot_id=plot_id, important=by != "manual")
            return _get_plot(plot_id)
        if c:
            _mark_unsure(plot, c)
            db.log("approve_unsure", plot_id, f"{by}: suggest #{c['id']}")
            notify("review", f"محتاجة مراجعة: {_label(plot)}", _get_plot(plot_id)["note"], level="warning",
                   plot_id=plot_id, important=by != "manual")
            return _get_plot(plot_id)
        if not target:
            raise LookupError(reason)

        if target["status"] == "reserved":
            note = "كانت محجوزة أصلاً في الداشبورد"
        elif target["status"] != "available":
            raise LookupError(f"حالة القطعة في الداشبورد \"{target['status']}\"، مش متاحة")
        else:
            await dashboard.reserve(target["id"])
            _search_cache.pop(plot["plot"], None)
            note = None
        if _merge_if_linked(plot_id, target["id"]):
            return _get_plot(plot_id)
        db.update_plot(plot_id, status="done", dashboard_id=target["id"], note=note,
                       suggest_id=None, suggest_region=None)
        db.log("approve", plot_id, f"{by} -> dashboard #{target['id']}")
        if note:
            notify("done", f"كانت محجوزة في الداشبورد: {_label(plot)}", f"قطعة الداشبورد #{target['id']}",
                   plot_id=plot_id)
        else:
            notify("reserved", f"{'اتحجزت تلقائي' if by == 'auto' else 'اتحجزت'} في الداشبورد: {_label(plot)}",
                   f"قطعة الداشبورد #{target['id']} ({target['plot']})", level="success", plot_id=plot_id,
                   important=by == "auto")
    except dashboard.NotConfigured as e:
        raise HTTPException(409, str(e))
    except Exception as e:
        if by == "auto" and _transient(e):  # madinty didn't answer: nothing to review, try again later
            db.update_plot(plot_id, note=f"الداشبورد مكانش بيرد ({_err(e)[:120]})، هتتجرب تاني تلقائي")
            db.log("approve_error", plot_id, f"{by}: {_err(e)}")
            notify("error", "الداشبورد مش بيرد", _err(e)[:200], level="error", important=True, throttle="dashboard")
            return _get_plot(plot_id)
        db.update_plot(plot_id, status="failed", note=_err(e))
        db.log("approve_failed", plot_id, f"{by}: {_err(e)}")
        notify("review", f"مقدرتش أحدّث الداشبورد: {_label(plot)}", str(e)[:200], level="error", plot_id=plot_id,
               important=by != "manual")
    return _get_plot(plot_id)


async def verify(plot_id: int) -> dict | None:
    """READ-ONLY: if a pending plot is already reserved in the dashboard, tick it off as done.

    Never sends update-status and never marks 'failed': anything unclear leaves the row untouched.
    """
    rows = db.q("SELECT * FROM plots WHERE id=?", (plot_id,))
    if not rows or rows[0]["status"] != "pending" or not dashboard.is_configured():
        return rows[0] if rows else None
    try:
        target, confident, *_ = await find_target(rows[0], cached=True)
    except Exception as e:
        db.log("verify_error", plot_id, str(e))
        notify("error", "الداشبورد مش بيرد", str(e)[:200], level="error", important=True, throttle="dashboard")
        return rows[0]
    if (target and confident and target["status"] == "reserved"
            and _get_plot(plot_id)["status"] == "pending"):  # the user may have acted meanwhile
        if _merge_if_linked(plot_id, target["id"]):
            return _get_plot(plot_id)
        db.update_plot(plot_id, status="done", dashboard_id=target["id"],
                       note="كانت محجوزة في الداشبورد (اتشافت تلقائي)")
        db.log("auto_verified", plot_id, f"dashboard #{target['id']}")
        notify("done", f"كانت محجوزة في الداشبورد: {_label(rows[0])}", f"قطعة الداشبورد #{target['id']}",
               plot_id=plot_id)
    return _get_plot(plot_id)


# ---------- background jobs: one at a time, so catch-up never waits on the dashboard ----------

# Served by priority, so a backlog of read-only checks (e.g. a backfilled month) never delays today's reservations:
# 0 = a new reservation, 1 = a check of a row posted today, 2 = a check of an older row.
_jobs: asyncio.PriorityQueue = asyncio.PriorityQueue()
_queued: dict[int, asyncio.Future] = {}  # plot id -> resolved when its job finishes
_kinds: dict[int, str] = {}  # plot id -> the job it will run ('new' wins over 'verify')
_seq = itertools.count()  # FIFO within one priority
_batch: dict | None = None  # progress of the last "verify pending" run, for the panel's progress bar


def enqueue(plot_id: int, kind: str = "verify") -> asyncio.Future:
    """kind: 'new' (approve in auto mode, else verify) or 'verify'. A plot is queued only once."""
    if plot_id in _queued and (kind != "new" or _kinds.get(plot_id) == "new"):
        return _queued[plot_id]
    if plot_id not in _queued:
        _queued[plot_id] = asyncio.get_running_loop().create_future()
    _kinds[plot_id] = kind  # a 'verify' already waiting is upgraded: the earlier entry is skipped when it comes up
    _jobs.put_nowait((_priority(plot_id, kind), next(_seq), plot_id))
    return _queued[plot_id]


def _priority(plot_id: int, kind: str) -> int:
    if kind == "new":
        return 0
    row = db.q("SELECT posted_at FROM plots WHERE id=?", (plot_id,))
    return 1 if row and (row[0]["posted_at"] or "") >= _today() else 2


def _today() -> str:
    return datetime.now(db.TZ).date().isoformat()  # Cairo


def enqueue_pending() -> list[asyncio.Future]:
    if not dashboard.is_configured():
        return []
    # as 'new' (approve only while auto mode is on): an auto reservation that hit a network error, and one whose
    # auto job never ran (queued in auto mode, then a restart dropped the queue). Everything else is only checked.
    return [enqueue(r["id"], "new" if r["last"] == "approve_error" or (r["queued"] and not r["tried"]) else "verify")
            for r in db.q("SELECT p.id, (SELECT action FROM log WHERE plot_id=p.id ORDER BY id DESC LIMIT 1) AS last,"
                          " EXISTS(SELECT 1 FROM log WHERE plot_id=p.id AND action='auto_queued') AS queued,"
                          " EXISTS(SELECT 1 FROM log WHERE plot_id=p.id AND action LIKE 'approve%') AS tried"
                          " FROM plots p WHERE p.status='pending' ORDER BY p.msg_id")]


async def worker():
    while True:
        _, _, plot_id = await _jobs.get()
        if plot_id not in _queued or plot_id not in _kinds:  # an entry replaced by an upgrade, already done
            _jobs.task_done()
            continue
        kind = _kinds.pop(plot_id)
        try:
            if kind == "new" and db.get_setting("auto_mode") == "1" and dashboard.is_configured():
                if db.q("SELECT 1 FROM plots WHERE id=? AND status='pending'", (plot_id,)):
                    await approve(plot_id, by="auto", cached=True)
            else:
                await verify(plot_id)
        except Exception as e:
            logging.exception("job for plot %s failed", plot_id)
            db.log("error", plot_id, f"job: {e}")
            notify("error", "حصل خطأ وانا بشتغل على قطعة", str(e)[:200], level="error", plot_id=plot_id,
                   important=True, throttle="job")
        finally:
            fut = _queued.pop(plot_id, None)
            if fut and not fut.done():
                fut.set_result(None)
            _jobs.task_done()
        await asyncio.sleep(JOB_DELAY)


_last_compare: dict = {}


def day_summary(day: str) -> dict:
    rows = db.q('SELECT status, source, sources FROM plots WHERE posted_at LIKE ?', (day + '%',))
    counts = {status: sum(r['status'] == status for r in rows)
              for status in ('pending', 'done', 'failed', 'duplicate', 'rejected')}
    sources = {source: sum(r['source'] == source for r in rows) for source in db.SOURCE_LABELS}
    return dict(day=day, total=len(rows), counts=counts, sources=sources,
                confirmed=sum(len(set(filter(None, (r['sources'] or '').split(',')))) > 1 for r in rows),
                unparsed=len(db.unparsed(day)), missing=db.missing_day_counts(day),
                wrong=_last_compare.get('wrong') if _last_compare.get('day') == day else None)


def summary_due(now: datetime, sent: str | None) -> bool:
    return (now.hour, now.minute) >= (23, 50) and sent != now.date().isoformat()


def _summary_body(summary: dict) -> str:
    parts = [f"{summary['total']} حجز"]
    for status, label in (('done', 'اتحدّث'), ('pending', 'منتظر'), ('failed', 'محتاج مراجعة')):
        if n := summary['counts'][status]:
            parts.append(f'{n} {label}')
    groups = ['، '.join(parts)]
    sources = [f'{label} {summary["sources"][source]}' for source, label in db.SOURCE_LABELS.items()
               if summary['sources'][source]]
    if sources:
        groups.append('، '.join(sources))
    for key, label in (('confirmed', 'أكدهم أكتر من مصدر'), ('unparsed', 'رسالة مااتقرتش')):
        if summary[key]:
            groups.append(f'{summary[key]} {label}')
    if summary['missing']:
        groups.append(f"{len(summary['missing'])} عداد ناقص")
    if summary['wrong']:
        groups.append(f"{summary['wrong']} في مدينتي من غير رسالة")
    return ' | '.join(groups)


async def summary_loop():
    while True:
        try:
            now = datetime.now(db.TZ)
            if summary_due(now, db.get_setting('summary_sent')):
                day = now.date().isoformat()
                notify('summary', f'📊 ملخص يوم {day}', _summary_body(day_summary(day)), important=True)
                db.set_setting('summary_sent', day)
        except Exception:
            logging.exception('daily summary failed')
        await asyncio.sleep(60)


async def compare_day(day: str) -> dict:
    """READ-ONLY: the dashboard's own "reserved on `day`" list vs our Telegram rows.

    Every dashboard plot lands in one bucket:
      ok         linked to a Telegram row posted that day
      other_day  linked to a Telegram row from another day (e.g. yesterday evening's, reserved this morning)
      likely     not linked, but a Telegram row handled by hand (no saved link) has the same city and number
      fixed      not linked, but we reserved it ourselves that day to match the official status
                 (log official_fix / source_fix): its message, if any, is from an earlier day
      wrong      no Telegram message at all: reserved in the dashboard by someone else, or by mistake
    and every Telegram row of that day not counted above lands in one too:
      tg_other_day  done, but the dashboard reserved it on another day (fixed later, or reserved before the message)
      not_reserved  still pending or in review
    so telegram = ok + likely + tg_other_day + not_reserved, and dashboard = ok + other_day + likely + fixed + wrong.
    """
    dash = [{**d, "reserved_local": _dash_local(d["reserved_at"])} for d in await dashboard.reserved_on(day)]
    ours = db.q("SELECT * FROM plots WHERE posted_at LIKE ? AND status NOT IN ('duplicate','rejected')", (day + "%",))
    linked = {r["dashboard_id"]: r for r in db.q("SELECT * FROM plots WHERE dashboard_id IS NOT NULL")}
    unlinked = db.q("SELECT * FROM plots WHERE dashboard_id IS NULL AND status NOT IN ('duplicate','rejected')")
    out = {"day": day, "telegram": len(ours), "dashboard": len(dash), "ok": 0,
           "wrong": [], "likely": [], "other_day": [], "fixed": [], "checked_at": db.now()}
    fixes = _fixes_on(day)
    for d in dash:
        r = linked.get(d["id"])
        if r and r["posted_at"].startswith(day):
            out["ok"] += 1
        elif r:
            out["other_day"].append({**d, "our": r})
        elif cand := next((p for p in unlinked if normalize(p["city"]) == normalize(d["city"])
                           and dashboard.same_plot_number(d["plot"], p["plot"], p["block"])), None):
            out["likely"].append({**d, "our": cand})
        elif d["id"] in fixes:
            out["fixed"].append({**d, "fix": fixes[d["id"]]})
        else:
            out["wrong"].append(d)
    out["not_reserved"] = [r for r in ours if r["status"] in ("pending", "failed")]
    listed, likely_ours = {d["id"] for d in dash}, {x["our"]["id"] for x in out["likely"]}
    out["tg_other_day"] = []
    for r in ours:
        if r["status"] != "done" or r["dashboard_id"] in listed or r["id"] in likely_ours:
            continue
        d = None
        if r["dashboard_id"]:  # look up when the dashboard did reserve it (cached search, read-only)
            try:
                d = next((c for c in await _search(r["plot"], cached=True) if c["id"] == r["dashboard_id"]), None)
            except Exception:
                logging.getLogger("compare").exception("lookup of plot %s failed", r["plot"])
        d = d or {"id": r["dashboard_id"], "plot": r["plot"], "city": r["city"], "region": r["sector"],
                  "area": r["area"], "reserved_at": None, "status": None}
        out["tg_other_day"].append({**d, "reserved_local": _dash_local(d["reserved_at"]), "our": r})
    if day == datetime.now(db.TZ).date().isoformat():  # the header badge shows today's result
        _last_compare.update(day=day, wrong=len(out["wrong"]), checked_at=out["checked_at"])
    return out


_FIX_ID = re.compile(r"(?:dashboard|madinty) #(\d+)")


def _fixes_on(day: str) -> dict[str, str]:
    """madinty ids we reserved on `day` to match the official status -> the log line that says why."""
    rows = db.q("SELECT action, detail FROM log WHERE at LIKE ? AND action IN ('official_fix','source_fix') "
                "AND (detail LIKE 'reserve%' OR detail LIKE '%reserved') ORDER BY at", (day + "%",))
    return {m.group(1): r["detail"] for r in rows if (m := _FIX_ID.search(r["detail"] or ""))}


def _dash_local(s: str | None) -> str | None:
    """madinty's تاريخ الحجز is UTC ("2026-11-01 10:24 PM" = 12:24 AM on the 2nd in Cairo) -> local ISO.
    Its reserved_from/reserved_to filter goes by the UTC day too, so Cairo's 12-2 AM count on the day before."""
    try:
        t = datetime.strptime(s or "", "%Y-%m-%d %I:%M %p").replace(tzinfo=timezone.utc)
    except ValueError:
        return None
    return t.astimezone(db.TZ).replace(tzinfo=None).isoformat(timespec="seconds")


def _ar_time(s: str | None) -> str:
    """madinty's "2026-10-28 09:03 AM" (UTC) -> "11:03 ص" local (12-hour clock, like the panel)."""
    t = _dash_local(s)
    if not t:
        return s or "؟"
    h, m = int(t[11:13]), t[14:16]
    return f"{h % 12 or 12}:{m} {'ص' if h < 12 else 'م'}"


async def compare_and_warn(day: str) -> dict:
    """Compare `day` and warn (once per dashboard plot per day) about reservations with no Telegram message."""
    res = await compare_day(day)
    wrong = {d["id"]: d for d in res["wrong"]}
    for i in sorted(db.new_today("compare_notified", day, wrong)):
        d = wrong[i]
        notify("wrong", f"حجز في مدينتي من غير رسالة تليجرام: {d['city']} – رقم {d['plot']}",
               f"{d['region']} | {(d['area'] or 0):g} م² | قطعة الداشبورد #{d['id']} | اتحجزت {_ar_time(d['reserved_at'])}",
               level="error", important=True)
    return res


async def compare_loop():
    await asyncio.sleep(60)  # first run soon after startup, so the header badge has a number
    while True:
        if dashboard.is_configured():
            try:
                await compare_and_warn(datetime.now(db.TZ).date().isoformat())
            except Exception as e:
                notify("error", "مقدرتش أقارن مع الداشبورد", str(e)[:200], level="error", important=True,
                       throttle="dashboard")
        await asyncio.sleep(COMPARE_EVERY)


_official_running = False


async def _official_check():
    global _official_running
    if _official_running:
        raise HTTPException(409, "الفحص شغال دلوقتي")
    _official_running = True
    try:
        return await official.run_check(eltaiseer)
    finally:
        _official_running = False


async def official_loop():
    await asyncio.sleep(300)
    while True:
        if dashboard.is_configured() and not _official_running:
            try:
                await _official_check()
            except Exception as e:
                notify("error", "مقدرتش أقارن مع الموقع الرسمي", _err(e)[:200],
                       level="error", important=True, throttle="official")
        await asyncio.sleep(official.OFFICIAL_EVERY)


async def refresh_failed() -> int:
    """READ-ONLY on the dashboard: re-match every row in review, so its note and suggestion follow matching fixes
    (a saved note can say "not found" for a plot that matches now). Never reserves; a confident match that is
    already reserved is ticked off as done, like verify(). Returns how many rows changed."""
    changed = 0
    for r in db.q("SELECT * FROM plots WHERE status='failed' ORDER BY msg_id"):
        try:
            target, _, c, reason, choices = await find_target(r, cached=True)
        except Exception as e:
            db.log("verify_error", r["id"], str(e))
            continue
        if _get_plot(r["id"])["status"] != "failed":  # the user acted meanwhile
            continue
        if target and target["status"] == "reserved":
            if _merge_if_linked(r["id"], target["id"]):
                changed += 1
                continue
            db.update_plot(r["id"], status="done", dashboard_id=target["id"],
                           note="كانت محجوزة في الداشبورد (اتشافت تلقائي)", suggest_id=None, suggest_region=None)
            db.log("auto_verified", r["id"], f"dashboard #{target['id']}")
            changed += 1
            continue
        if c:
            if c["id"] != r["suggest_id"]:
                _mark_unsure(r, c)
                db.update_plot(r["id"], choices=None)
                changed += 1
            continue
        if target:
            note = (f"دلوقتي فيه قطعة مطابقة أكيدة #{target['id']} ({target['plot']}). اضغط \"حدّث الداشبورد\""
                    if target["status"] == "available"
                    else f"القطعة المطابقة #{target['id']} ({target['plot']}) حالتها في الداشبورد \"{target['status']}\"")
            new = dict(note=note, suggest_id=None, suggest_region=None, choices=None)
        else:
            new = dict(note=reason, suggest_id=None, suggest_region=None,
                       choices=_choices_json(choices) if choices else None)
        if any(r[k] != v for k, v in new.items()):
            db.update_plot(r["id"], **new)
            db.log("rematched", r["id"], new["note"][:200])
            changed += 1
    return changed


async def recheck_loop():
    while True:
        await asyncio.sleep(RECHECK_EVERY)
        enqueue_pending()
        if dashboard.is_configured():
            try:
                await refresh_failed()
            except Exception:
                logging.getLogger("recheck").exception("refresh_failed")


async def on_new_plot(plot_id: int):
    """Queue it: auto mode approves, otherwise a read-only check ticks off plots already reserved."""
    if db.get_setting("auto_mode") == "1" and dashboard.is_configured():
        db.log("auto_queued", plot_id)  # so a restart before its turn still auto-reserves it (enqueue_pending)
    enqueue(plot_id, "new")


async def on_old_plot(plot_id: int):
    """A past day's message read back later: only the read-only check, never a reservation (even in auto mode)."""
    enqueue(plot_id, "verify")


_release_tasks: set[asyncio.Task] = set()


async def on_release(rows: list[dict]):
    async def check():
        try:
            await official.check_rows(eltaiseer, rows)
        except Exception as e:
            logging.exception('official release check failed')
            db.log('error', detail=f'official release: {e}')

    task = asyncio.create_task(check())
    _release_tasks.add(task)
    task.add_done_callback(_release_tasks.discard)


listener = Listener(on_new_plot=on_new_plot, on_old_plot=on_old_plot)
eltaiseer = EltaiseerSource(on_new_plot=on_new_plot, on_old_plot=on_old_plot, on_release=on_release)
rabie = RabieSource(on_new_plot=on_new_plot, on_old_plot=on_old_plot)
sources = Sources([TelegramSource(listener), eltaiseer, rabie])


@asynccontextmanager
async def lifespan(app):
    tasks = [asyncio.create_task(worker()), asyncio.create_task(recheck_loop()),
             asyncio.create_task(compare_loop()), asyncio.create_task(sources.watch()),
             asyncio.create_task(official_loop()), asyncio.create_task(backup.backup_loop()),
             asyncio.create_task(summary_loop())]
    if db.get_setting("listener_enabled") == "1":
        result = await sources.start_all()
        labels = {s['name']: s['label'] for s in sources.states()}
        for name, error in result['errors'].items():
            logging.error("source %s didn't start: %s", name, error)
            notify("error", f"مقدرتش أبدأ {labels[name]}", error[:200], level="error", important=True)
    try:
        yield
    finally:
        tasks.extend(_release_tasks)
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        try:
            await eltaiseer.stop()
        finally:
            try:
                await rabie.stop()
            finally:
                await listener.shutdown()


app = FastAPI(lifespan=lifespan)
app.mount("/static", StaticFiles(directory=STATIC), name="static")  # shell.css / shell.js shared by every page


@app.post('/api/backup')
async def create_backup():
    path = await asyncio.to_thread(backup.backup_now)
    await asyncio.to_thread(backup.prune, path.parent)
    db.prune_notifications(days=90)
    db.log('backup', detail=path.name)
    return {'file': path.name, 'size': path.stat().st_size}


@app.get('/api/summary')
def summary_day(day: str | None = None):
    return day_summary(day or _today())


@app.get('/api/stats')
def stats(day: str | None = None, days: int = Query(7, ge=1, le=31)):
    day = day or _today()
    try:
        end = datetime.strptime(day, '%Y-%m-%d').date()
    except ValueError:
        raise HTTPException(400, 'التاريخ مش صحيح')
    dates = [(end - timedelta(days=i)).isoformat() for i in reversed(range(days))]
    rows = db.q("SELECT posted_at, status FROM plots WHERE substr(posted_at,1,10)>=? "
                "AND substr(posted_at,1,10)<=? AND status NOT IN ('duplicate','rejected')", (dates[0], day))
    hours = [0] * 24
    buckets = {d: dict(day=d, total=0, done=0, pending=0, failed=0) for d in dates}
    for row in rows:
        posted = row['posted_at']
        bucket = buckets[posted[:10]]
        bucket['total'] += 1
        bucket[row['status']] += 1
        if posted[:10] == day:
            hours[int(posted[11:13])] += 1
    return dict(hours=hours, days=list(buckets.values()))


class BulkAction(BaseModel):
    ids: list[int]
    action: str


@app.post('/api/plots/bulk')
async def bulk_plots(body: BulkAction):
    if body.action not in ('mark-done', 'reject', 'reset', 'verify'):
        raise HTTPException(400, 'الإجراء مش معروف')
    if len(body.ids) > 1000:
        raise HTTPException(400, 'اختار ١٠٠٠ حجز بالكتير')
    changed = 0
    for plot_id in dict.fromkeys(body.ids):
        rows = db.q('SELECT status FROM plots WHERE id=?', (plot_id,))
        allowed = ('done', 'rejected', 'failed', 'duplicate') if body.action == 'reset' else (
            ('pending',) if body.action == 'verify' else ('pending', 'failed'))
        if not rows or rows[0]['status'] not in allowed:
            continue
        if body.action == 'verify':
            enqueue(plot_id, 'verify')
        else:
            {'mark-done': mark_done, 'reject': reject, 'reset': reset}[body.action](plot_id)
        changed += 1
    return {'queued': changed} if body.action == 'verify' else {'changed': changed, 'skipped': len(body.ids) - changed}


@app.get("/")
def index():
    return FileResponse(STATIC / "index.html")


@app.get("/compare")
def compare_page():
    return FileResponse(STATIC / "compare.html")


@app.get("/sources")
def sources_page():
    return FileResponse(STATIC / "sources.html")


@app.get("/api/state")
def state():
    today = datetime.now(db.TZ).date().isoformat()
    counts = {r["status"]: r["n"] for r in db.q(
        "SELECT status, COUNT(*) n FROM plots WHERE posted_at LIKE ? GROUP BY status", (today + "%",))}
    return {
        "listener": {"running": listener.running, "error": listener.error,
                     "last_message_at": listener.last_message_at},
        "sources": sources.states(),
        "sources_running": sources.running,
        "auto_mode": db.get_setting("auto_mode") == "1",
        "queue": len(_queued),
        "verify_batch": _batch,
        "compare": _last_compare if _last_compare.get("day") == today else None,
        "official": official.summary(),
        "dashboard_configured": dashboard.is_configured(),
        "dashboard_url": os.environ.get("DASHBOARD_BASE_URL", "").rstrip("/")
                         + f"/{os.environ.get('DASHBOARD_LOCALE', 'ar')}/dashboard/land_plots",
        "today": today,
        "counts": counts,
        "missing": db.missing_day_counts(today),
        "unparsed": db.unparsed_today(today),
        "tg_channel_id": db.get_setting("tg_channel_id"),
        "notifications_unread": unread_important(),
    }


def _archive_sql(archive: str) -> str:
    archived = "COALESCE(julianday(created_at)-julianday(posted_at)>2, 0)"
    if archive not in ('hide', 'only', 'all'):
        raise HTTPException(400, 'اختار hide أو only أو all للأرشيف')
    return {'hide': f' AND NOT ({archived})', 'only': f' AND ({archived})', 'all': ''}[archive]


@app.get("/api/plots/counts")
def plot_counts(day: str | None = None, archive: str = 'hide'):
    """Rows per status for one day (YYYY-MM-DD), or for every day when `day` is empty: the panel's tabs and cards."""
    where = ' WHERE 1=1' + (' AND posted_at LIKE ?' if day else '')
    args = (day + '%',) if day else ()
    rows = db.q('SELECT status, COUNT(*) n FROM plots' + where + _archive_sql(archive) + ' GROUP BY status', args)
    return {**{r['status']: r['n'] for r in rows},
            'archived': db.q('SELECT COUNT(*) n FROM plots' + where + _archive_sql('only'), args)[0]['n']}


@app.get("/api/plots")
def plots(status: str | None = None, day: str | None = None, search: str | None = None, archive: str = 'hide'):
    sql, args = "SELECT * FROM plots WHERE 1=1" + _archive_sql(archive), []
    if status:
        sql += " AND status=?"; args.append(status)
    if day:
        sql += " AND posted_at LIKE ?"; args.append(day + "%")
    if search:
        sql += " AND (plot=? OR city LIKE ? OR sector LIKE ? OR block LIKE ?)"
        args += [search] + [f"%{search}%"] * 3
    return db.q(sql + " ORDER BY posted_at DESC, msg_id DESC LIMIT 5000", args)  # the panel sorts them itself


@app.get("/api/dashboard/zones")
async def dashboard_zones():
    try:
        return {"zones": await dashboard.zones()}
    except dashboard.NotConfigured as e:
        raise HTTPException(409, str(e))
    except Exception as e:
        raise HTTPException(502, f"مش قادر أوصل للداشبورد: {e}")


@app.get("/api/plots/{plot_id}/candidates")
async def candidates(plot_id: int, q: str | None = None, region: str | None = None,
                     dashboard_id: str | None = None):
    """READ-ONLY: every dashboard plot for this number (or the user's own search `q`), for picking by hand.
    Each says how it compares with the Telegram row; the likeliest come first."""
    plot = _get_plot(plot_id)
    used_zones = []
    query = (q or "").strip() if region else (q or plot["plot"]).strip()
    try:
        if dashboard_id:
            target = await dashboard.get_plot(dashboard_id)
            found = [target] if target else []
        elif region:
            zones = await dashboard.zones()
            key = normalize(region)
            selected = [z for z in zones if normalize(z["label"]) == key]
            selected = (selected or [z for z in zones if key in normalize(z["label"])])[:10]
            used_zones = [z["label"] for z in selected]
            merged = {}
            for z in selected:
                merged.update({c["id"]: c for c in await dashboard.search(query, zone_id=z["id"])})
            found = list(merged.values())
        else:
            found = await dashboard.search(query)
    except dashboard.NotConfigured as e:
        raise HTTPException(409, str(e))
    except Exception as e:
        raise HTTPException(502, f"مش قادر أوصل للداشبورد: {e}")
    alias = db.get_region_alias(plot["city"], plot["sector"])
    out = []
    for c in found:
        same_city = normalize(c["city"]) == normalize(plot["city"])
        number = dashboard.same_number_loose(c["plot"], plot["plot"], plot["block"])
        region = dashboard.region_ok(c["region"], plot, alias)
        area = bool(c.get("area") and plot.get("area")) and abs(c["area"] - plot["area"]) < 1
        out.append({**c, "same_city": same_city, "same_number": number, "same_region": region, "same_area": area})
    out.sort(key=lambda c: (-c["same_city"], -c["same_number"], -c["same_region"], -c["same_area"],
                            abs((c.get("area") or 0) - (plot.get("area") or 0))))
    return {"plot": plot, "q": query, "items": out, "zones": used_zones}


@app.post("/api/plots/{plot_id}/approve")
async def approve_one(plot_id: int, dashboard_id: str | None = None, q: str | None = None):
    """dashboard_id: the dashboard plot the user picked (a saved choice, or from the "اختار من مدينتي" list,
    searched by q). Verify it with a fresh lookup by id before reserving it."""
    if dashboard_id:
        try:
            target = await dashboard.get_plot(dashboard_id)
        except Exception as e:
            raise HTTPException(502, f"مش قادر أوصل للداشبورد: {e}")
        if not target:
            raise HTTPException(409, "القطعة دي مش في نتايج البحث. اعمل تحديث للصفحة وجرّب تاني")
        db.log("manual_pick", plot_id, f"#{dashboard_id} (q={q or ''})")
    return await approve(plot_id, force_id=dashboard_id, q=q)


@app.post("/api/plots/{plot_id}/link-region")
async def link_region(plot_id: int):
    """Accept the suggested dashboard plot (and its region name, remembered for next time).

    The suggestion was saved when the row was last matched. Matching may have improved since, so look again
    first: if today's suggestion differs, show it and act on nothing.
    """
    plot = _get_plot(plot_id)
    if not plot["suggest_id"]:
        raise HTTPException(400, "مفيش اقتراح للقطعة دي")
    try:
        target, _, c, reason, _ = await find_target(plot)
    except dashboard.NotConfigured as e:
        raise HTTPException(409, str(e))
    except Exception as e:
        raise HTTPException(502, f"مش قادر أوصل للداشبورد: {e}")
    if target and target["id"] == plot["suggest_id"]:  # matching improved and now agrees: just reserve it
        return await approve(plot_id, force_id=target["id"])
    if not c or c["id"] != plot["suggest_id"]:
        if c:
            _mark_unsure(plot, c)
        elif target:
            db.update_plot(plot_id, suggest_id=None, suggest_region=None,
                           note=f"دلوقتي فيه قطعة مطابقة أكيدة #{target['id']} ({target['plot']}). اضغط \"حدّث الداشبورد\"")
        else:
            db.update_plot(plot_id, suggest_id=None, suggest_region=None, note=reason)
        db.log("link_region_stale", plot_id,
               f"saved #{plot['suggest_id']}, now #{(c or target or {}).get('id')}")
        raise HTTPException(409, "الاقتراح اتغيّر بعد تحديث المطابقة. راجع القطعة تاني قبل ما تربط")
    if not dashboard.region_ok(c["region"], plot):  # area-only differences teach no alias
        db.set_region_alias(plot["city"], plot["sector"], c["region"])
        db.log("link_region", plot_id, f"{plot['sector']} -> {c['region']}")
    return await approve(plot_id, force_id=c["id"])


@app.post("/api/plots/approve-pending")
async def approve_all():
    ids = [r["id"] for r in db.q("SELECT id FROM plots WHERE status='pending' ORDER BY msg_id")]
    results = [await approve(i) for i in ids]
    return {"done": sum(r["status"] == "done" for r in results),
            "failed": sum(r["status"] == "failed" for r in results)}


@app.post("/api/plots/verify-pending")
async def verify_pending():
    """Read-only re-check of every pending row. Waits for the queue so it can report the count."""
    if not dashboard.is_configured():
        raise HTTPException(409, "لازم الربط مع الداشبورد يكون جاهز الأول")
    global _batch
    if _batch and _batch["checked"] < _batch["total"]:
        raise HTTPException(409, "في مراجعة شغالة دلوقتي")
    await refresh_failed()  # rows in review get today's matching too
    ids = [r["id"] for r in db.q("SELECT id FROM plots WHERE status='pending' ORDER BY msg_id")]
    futs = [enqueue(i) for i in ids]
    batch = _batch = {"total": len(futs), "checked": 0, "done": 0}

    def tick(_, plot_id):
        batch["checked"] += 1
        batch["done"] += _get_plot(plot_id)["status"] == "done"
    for plot_id, fut in zip(ids, futs):
        fut.add_done_callback(lambda f, i=plot_id: tick(f, i))
    await asyncio.gather(*futs)
    return {"checked": batch["total"], "done": batch["done"]}


@app.get("/api/compare")
async def compare(day: str | None = None):
    if not dashboard.is_configured():
        raise HTTPException(409, "لازم الربط مع الداشبورد يكون جاهز الأول")
    try:
        return await compare_day(day or datetime.now(db.TZ).date().isoformat())
    except Exception as e:
        raise HTTPException(502, f"مش قادر أوصل للداشبورد: {e}")


@app.get("/api/official")
def official_result():
    return official.last_result()


@app.post("/api/official/check")
async def official_check():
    if not dashboard.is_configured():
        raise HTTPException(409, "لازم الربط مع الداشبورد يكون جاهز الأول")
    try:
        return await _official_check()
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(502, _err(e))


@app.post("/api/official/fix")
async def official_fix(dashboard_id: str, action: str, confirm: int = 0):
    if action not in ("reserve", "release") or (action == "release" and confirm != 1):
        raise HTTPException(400, "لازم تأكد رجوع القطعة متاحة" if action == "release" else "اختيار مش صحيح")
    try:
        return await official.fix(eltaiseer, dashboard_id, action)
    except LookupError as e:
        raise HTTPException(409, str(e))
    except Exception as e:
        raise HTTPException(502, _err(e))


@app.post("/api/official/fix-all")
async def official_fix_all():
    pairs = (official.last_result() or {}).get("reserve", [])
    fixed, skipped, errors = 0, 0, {}
    for pair in pairs:
        try:
            await official.fix(eltaiseer, pair['dashboard_id'], 'reserve')
            fixed += 1
        except LookupError:
            skipped += 1
        except Exception as e:  # madinty or the feed unreachable: report it, keep going with the rest
            errors[pair['dashboard_id']] = _err(e)[:200]
        await asyncio.sleep(JOB_DELAY)
    return {"fixed": fixed, "skipped": skipped, "errors": errors}


@app.post("/api/official/alias")
def official_alias(city: str, sector: str, region: str):
    db.set_region_alias(city, sector, region)
    return {"ok": True}


@app.post("/api/plots/{plot_id}/mark-done")
def mark_done(plot_id: int):
    """Updated by hand in the dashboard — just tick it off here."""
    db.update_plot(plot_id, status="done", note="اتحدّثت يدوي")
    db.log("mark_done", plot_id)
    return {"ok": True}


@app.post("/api/plots/{plot_id}/reject")
def reject(plot_id: int):
    db.update_plot(plot_id, status="rejected")
    db.log("reject", plot_id)
    return {"ok": True}


@app.post("/api/plots/{plot_id}/reset")
def reset(plot_id: int):
    db.update_plot(plot_id, status="pending", note=None)
    db.log("reset", plot_id)
    return {"ok": True}


@app.post("/api/listener/start")
async def start():
    result = await sources.start_all()
    enabled = [s for s in sources.states() if s['enabled']]
    if enabled and len(result['errors']) == len(enabled):
        raise HTTPException(400, '، '.join(result['errors'].values()))
    return result


@app.post("/api/listener/refetch-today")
async def refetch_today():
    """Recover gaps: re-read all of today's channel messages, ignoring last_msg_id."""
    try:
        return {"added": await listener.refetch_today()}
    except Exception as e:
        raise HTTPException(400, str(e))


@app.post("/api/listener/stop")
async def stop():
    await sources.stop_all()
    return {"ok": True}


@app.get("/api/sources")
def source_states():
    return {"running": sources.running, "items": sources.states()}


@app.post("/api/sources/eltaiseer/backfill")
@app.post("/api/sources/rabie/backfill")
async def source_backfill(request: Request, day: str):
    try:
        if datetime.strptime(day, '%Y-%m-%d').strftime('%Y-%m-%d') != day:
            raise ValueError
    except ValueError:
        raise HTTPException(404) from None
    source = rabie if request.url.path == '/api/sources/rabie/backfill' else eltaiseer
    return await source.backfill_day(day)


@app.post("/api/sources/{name}/{action}")
async def source_enabled(name: str, action: str):
    if action not in ('on', 'off'):
        raise HTTPException(404)
    try:
        await sources.set_enabled(name, action == 'on')
    except KeyError:
        raise HTTPException(404) from None
    except Exception as exc:
        raise HTTPException(400, str(exc)) from None
    return {"ok": True}


@app.post("/api/auto-mode/{on}")
def auto_mode(on: int):
    if on and not dashboard.is_configured():
        raise HTTPException(409, "لازم الربط مع الداشبورد يكون جاهز الأول")
    db.set_setting("auto_mode", 1 if on else 0)
    db.log("auto_mode", detail=str(on))
    notify("settings", "التحديث التلقائي اشتغل" if on else "التحديث التلقائي اتقفل")
    return {"ok": True}


@app.get("/unparsed")
def unparsed_page():
    return FileResponse(STATIC / "unparsed.html")


@app.get("/api/unparsed")
async def unparsed_list(day: str | None = None):
    """Every message that looked like a reservation but didn't parse, with the reason and the full text.

    While the listener is connected it also reads them from the channel: older rows stored only 200
    characters, and the channel has the post/edit times. Read-only towards Telegram."""
    items = db.unparsed(day)
    try:
        live = await listener.fetch([u["msg_id"] for u in items])
    except Exception as e:
        logging.getLogger("unparsed").warning("reading from the channel failed: %s", e)
        live = {}
    for u in items:
        m = live.get(u["msg_id"])
        if m and m.message and m.message != u["text"]:
            u["text"] = m.message
            db.set_unparsed_text(u["msg_id"], m.message)
        u["posted_at"] = m.date.astimezone(db.TZ).replace(tzinfo=None).isoformat() if m else None
        u["edited_at"] = m.edit_date.astimezone(db.TZ).replace(tzinfo=None).isoformat() if m and m.edit_date else None
        u["deleted"] = bool(live) and m is None  # connected, but the channel no longer has it
        u["reason"] = why_unparsed(u["text"])
        u["counter"] = (c := re.search(r"اجمالي\s*اليوم\s*:?\s*(\d+)", u["text"].translate(_AR_NORMALIZE))) and int(c[1])
    return {"items": items, "live": bool(live)}


@app.get("/api/gaps")
def gap_list():
    return {"items": db.gaps(), "today": datetime.now(db.TZ).date().isoformat()}


@app.post("/api/gaps/{day}/{counter}/{action}")
def gap_action(day: str, counter: str, action: str):
    """✕ on a counter gap: hidden from the panel's alert and no longer resynced for. restore undoes it.
    counter "all" = every gap of that day."""
    if action not in ("dismiss", "restore") or not re.fullmatch(r"\d{4}-\d\d-\d\d", day):
        raise HTTPException(404)
    if counter == "all":
        counters = db.missing_day_counts(day, include_dismissed=True)
    elif counter.isdigit():
        counters = [int(counter)]
    else:
        raise HTTPException(404)
    for n in counters:
        db.dismiss_gap(day, n, hide=action == "dismiss")
    return {"ok": True, "count": len(counters)}


@app.post("/api/gaps/{day}/refetch")
async def gap_refetch(day: str):
    """Re-read that whole day from the channel, to bring back the messages behind its gaps."""
    if not re.fullmatch(r"\d{4}-\d\d-\d\d", day):
        raise HTTPException(404)
    try:
        r = await listener.refetch_day(day)
    except Exception as e:
        raise HTTPException(502, f"مش قادر أقرا القناة: {e}")
    missing = db.missing_day_counts(day, include_dismissed=True)
    # a number that IS in the channel but still missing here is a message whose layout we can't read
    return {"added": r["added"], "read": r["read"], "missing": missing,
            "in_channel": [n for n in missing if n in r["counters"]],
            "not_in_channel": [n for n in missing if n not in r["counters"]]}


@app.post("/api/unparsed/{msg_id}/{action}")
def unparsed_action(msg_id: int, action: str):
    if action not in ("dismiss", "restore"):
        raise HTTPException(404)
    db.dismiss_unparsed(msg_id, hide=action == "dismiss")
    return {"ok": True}


@app.get("/notifications")
def notifications_page():
    return FileResponse(STATIC / "notifications.html")


@app.get("/api/notifications")
def notifications(filter: str = "all", limit: int = 300):
    where = {"important": "n.important=1", "unread": "n.read=0"}.get(filter, "1=1")
    return {
        "items": db.q(f"""SELECT n.*, p.plot AS plot_no, p.status AS plot_status FROM notifications n
                          LEFT JOIN plots p ON p.id = n.plot_id WHERE {where} ORDER BY n.id DESC LIMIT ?""",
                      (min(limit, 1000),)),
        "unread": db.q("SELECT COUNT(*) n FROM notifications WHERE read=0")[0]["n"],
        "unread_important": unread_important(),
        "windows": windows_enabled(),
    }


@app.post("/api/notifications/read")
def notifications_read(up_to: int):
    db.x("UPDATE notifications SET read=1 WHERE id<=? AND read=0", (up_to,))
    return {"ok": True}


@app.post("/api/notifications/{nid}/read")
def notification_read(nid: int):
    """One notification marked read (the header's 🔔 dropdown)."""
    db.x("UPDATE notifications SET read=1 WHERE id=?", (nid,))
    return {"ok": True}


class PanelMessage(BaseModel):
    text: str
    level: str = "info"


@app.post("/api/notifications/panel")
def notifications_panel(m: PanelMessage):
    """Toasts shown in the panel, so the notifications page has every message the user saw."""
    notify("panel", m.text[:300], level=m.level if m.level in ("info", "success", "warning", "error") else "info")
    return {"ok": True}


@app.post("/api/notifications/windows/{on}")
def notifications_windows(on: int):
    db.set_setting("win_notify", 1 if on else 0)
    return {"ok": True}


@app.post("/api/notifications/test")
async def notifications_test():
    ok = await asyncio.to_thread(show_windows_toast, "🔔 تجربة إشعارات اللوحة", "لو شايف الرسالة دي يبقى الإشعارات شغالة")
    notify("test", "إشعار تجربة" + (" اتبعت لويندوز" if ok else ": ويندوز رفض الإشعار"), level="success" if ok else "error")
    return {"ok": ok}


@app.get("/api/log")
def get_log():
    return db.q("SELECT * FROM log ORDER BY id DESC LIMIT 200")
