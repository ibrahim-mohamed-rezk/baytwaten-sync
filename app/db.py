import os
import sqlite3
import threading
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

DB_PATH = Path(os.environ.get("SYNC_DB_PATH") or Path(__file__).resolve().parent.parent / "data.sqlite3")
_lock = threading.RLock()  # insert_event also calls the locked DB helpers
TZ = ZoneInfo(os.environ.get("TZ_NAME", "Africa/Cairo"))
DEDUPE_DAYS = 30  # another source reporting the same plot within this many days is the same reservation
SOURCE_LABELS = {"telegram": "التليجرام", "eltaiseer": "التيسير", "rabie": "م. ربيع"}  # for notes the user reads

SCHEMA = """
CREATE TABLE IF NOT EXISTS plots (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    msg_id INTEGER UNIQUE NOT NULL,
    posted_at TEXT NOT NULL,          -- ISO, local time of the Telegram message
    day_count INTEGER,
    city TEXT, sector TEXT, block TEXT, plot TEXT,
    area REAL, features TEXT, down_payment TEXT,
    project_reserved INTEGER, project_total INTEGER,
    plot_key TEXT NOT NULL,
    -- pending | done | rejected | failed | duplicate
    status TEXT NOT NULL DEFAULT 'pending',
    dashboard_id TEXT,
    note TEXT,
    raw TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS plots_key ON plots(plot_key);
CREATE INDEX IF NOT EXISTS plots_status ON plots(status);
CREATE TABLE IF NOT EXISTS source_refs (
    source TEXT, ref TEXT, plot_id INTEGER, at TEXT, PRIMARY KEY(source, ref)
);
CREATE TABLE IF NOT EXISTS settings (key TEXT PRIMARY KEY, value TEXT);
CREATE TABLE IF NOT EXISTS official_plots (
    pid TEXT PRIMARY KEY, zone_id INTEGER, plot TEXT, square TEXT, area REAL,
    corner REAL, garden REAL, down REAL, status TEXT, status_since TEXT, seen_at TEXT
);
CREATE TABLE IF NOT EXISTS official_zones (
    zone_id INTEGER PRIMARY KEY, city TEXT, name TEXT, sector TEXT
);
CREATE TABLE IF NOT EXISTS rabie_plots (
    key TEXT PRIMARY KEY, booked INTEGER, booking_date TEXT, seen_at TEXT
);
-- Telegram region name -> dashboard المنطقة, learned once per region
CREATE TABLE IF NOT EXISTS region_aliases (
    tg_key TEXT PRIMARY KEY, dash_region TEXT NOT NULL, created_at TEXT NOT NULL
);
-- everything shown to the user: platform events and panel toasts. important=1 also pops a Windows notification
CREATE TABLE IF NOT EXISTS notifications (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    at TEXT NOT NULL,
    kind TEXT NOT NULL,               -- new_plot | reserved | review | error | gap | unparsed | panel | ...
    level TEXT NOT NULL,              -- info | success | warning | error
    title TEXT NOT NULL, body TEXT, plot_id INTEGER,
    important INTEGER NOT NULL DEFAULT 0,
    read INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS notifications_read ON notifications(read, important);
-- unparsed messages the user hid from the panel's alert (still listed on /unparsed)
CREATE TABLE IF NOT EXISTS unparsed_dismissed (msg_id INTEGER PRIMARY KEY, at TEXT NOT NULL);
-- daily-counter gaps the user hid with ✕ (e.g. the channel itself skipped that number)
CREATE TABLE IF NOT EXISTS gap_dismissed (day TEXT NOT NULL, counter INTEGER NOT NULL, at TEXT NOT NULL,
                                          PRIMARY KEY (day, counter));
CREATE TABLE IF NOT EXISTS log (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    at TEXT NOT NULL, plot_id INTEGER, action TEXT NOT NULL, detail TEXT
);
"""


def now() -> str:
    return datetime.now(TZ).replace(tzinfo=None).isoformat(timespec="seconds")


def ident(city: str | None, block: str | None, plot: str | None) -> str:
    """Ignore sector wording, which differs between sources."""
    from .parser import normalize
    return "|".join(normalize(x) for x in (city, block, plot))


def connect() -> sqlite3.Connection:
    conn = sqlite3.connect(DB_PATH, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    return conn


_conn = connect()
_conn.executescript(SCHEMA)
# columns added after the first release
_cols = {r[1] for r in _conn.execute("PRAGMA table_info(plots)")}
for col in ("suggest_id", "suggest_region", "done_at", "choices"):  # choices: JSON list of equally good candidates
    if col not in _cols:
        _conn.execute(f"ALTER TABLE plots ADD COLUMN {col} TEXT")
if "done_at" not in _cols:  # backfill: when the row was last approved / verified, else its last change
    _conn.execute("""UPDATE plots SET done_at = COALESCE((SELECT MAX(at) FROM log WHERE log.plot_id = plots.id
                     AND action IN ('approve', 'auto_verified')), updated_at) WHERE status = 'done'""")
for col in ("source", "sources", "ident"):
    if col not in _cols:
        _conn.execute(f"ALTER TABLE plots ADD COLUMN {col} TEXT")
_conn.execute("CREATE INDEX IF NOT EXISTS plots_ident ON plots(ident)")
for row in _conn.execute("SELECT * FROM plots WHERE ident IS NULL").fetchall():  # once per row, not every start
    _conn.execute("UPDATE plots SET source=COALESCE(source, 'telegram'), "
                  "sources=COALESCE(sources, 'telegram'), ident=? WHERE id=?",
                  (ident(row["city"], row["block"], row["plot"]), row["id"]))
    if row["msg_id"] > 0:
        _conn.execute("INSERT OR IGNORE INTO source_refs(source,ref,plot_id,at) VALUES('telegram',?,?,?)",
                      (str(row["msg_id"]), row["id"], row["posted_at"]))
_conn.commit()


def q(sql: str, params=()) -> list[dict]:
    with _lock:
        return [dict(r) for r in _conn.execute(sql, params).fetchall()]


def x(sql: str, params=()) -> int:
    with _lock:
        cur = _conn.execute(sql, params)
        _conn.commit()
        return cur.lastrowid


def get_setting(key: str, default=None):
    rows = q("SELECT value FROM settings WHERE key=?", (key,))
    return rows[0]["value"] if rows else default


def set_setting(key: str, value) -> None:
    x("INSERT INTO settings(key,value) VALUES(?,?) "
      "ON CONFLICT(key) DO UPDATE SET value=excluded.value", (key, str(value)))


def log(action: str, plot_id: int | None = None, detail: str = "") -> None:
    x("INSERT INTO log(at,plot_id,action,detail) VALUES(?,?,?,?)",
      (now(), plot_id, action, detail))


def prune_notifications(days: int = 90) -> None:
    cutoff = (datetime.now(TZ) - timedelta(days=days)).isoformat()
    x("DELETE FROM notifications WHERE read=1 AND julianday(at)<julianday(?)", (cutoff,))


def official_rows() -> dict[str, dict]:
    return {r['pid']: r for r in q('SELECT * FROM official_plots')}


def official_save(rows: list[dict]) -> None:
    with _lock, _conn:
        _conn.executemany('''INSERT INTO official_plots
            (pid,zone_id,plot,square,area,corner,garden,down,status,status_since,seen_at)
            VALUES(?,?,?,?,?,?,?,?,?,?,?) ON CONFLICT(pid) DO UPDATE SET
            zone_id=excluded.zone_id, plot=excluded.plot, square=excluded.square, area=excluded.area,
            corner=excluded.corner, garden=excluded.garden, down=excluded.down, status=excluded.status,
            status_since=excluded.status_since, seen_at=excluded.seen_at''',
            [(str(r['pid']), r['zone_id'], r.get('plot_number', r.get('plot')), r['square'], r['area'],
              r['corner'], r['garden'], r['down'], r['status'], r['status_since'], now()) for r in rows])


def rabie_save(rows: list[dict]) -> None:
    with _lock, _conn:
        _conn.executemany(
            'INSERT INTO rabie_plots(key,booked,booking_date,seen_at) VALUES(?,?,?,?) '
            'ON CONFLICT(key) DO UPDATE SET booked=excluded.booked, '
            'booking_date=excluded.booking_date, seen_at=excluded.seen_at',
            [(r['key'], int(r['isBooked']), r['bookingDate'], now()) for r in rows])


def official_zones_save(zones: dict) -> None:
    with _lock, _conn:
        _conn.executemany('''INSERT INTO official_zones(zone_id,city,name,sector) VALUES(?,?,?,?)
            ON CONFLICT(zone_id) DO UPDATE SET city=excluded.city,name=excluded.name,sector=excluded.sector''',
            [(int(k), z['city'], z['name'], z['sector']) for k, z in zones.items()])


def official_zones() -> dict[str, dict]:
    return {str(r['zone_id']): r for r in q('SELECT * FROM official_zones')}


def add_source(plot_id: int, source: str) -> None:
    """Keep each reporting source once, in arrival order."""
    with _lock:
        rows = q("SELECT sources FROM plots WHERE id=?", (plot_id,))
        if rows:
            sources = [s for s in (rows[0]["sources"] or "").split(",") if s]
            if source not in sources:
                sources.append(source)
                x("UPDATE plots SET sources=?, updated_at=? WHERE id=?",
                  (",".join(sources), now(), plot_id))


def insert_event(source: str, ref: str, posted_at: str, r: dict, raw: str,
                 msg_id: int | None = None) -> tuple[int | None, str]:
    """Claim each event once; another source can confirm an existing reservation."""
    from .parser import plot_key
    with _lock:
        cur = _conn.execute("INSERT OR IGNORE INTO source_refs(source,ref,at) VALUES(?,?,?)",
                            (source, ref, posted_at))
        if not cur.rowcount:
            return q("SELECT plot_id FROM source_refs WHERE source=? AND ref=?", (source, ref))[0]["plot_id"], "seen"
        identity = ident(r["city"], r["block"], r["plot"])
        since = (datetime.fromisoformat(posted_at) - timedelta(days=DEDUPE_DAYS)).isoformat()
        matches = q("SELECT * FROM plots WHERE ident=? AND status NOT IN ('duplicate','rejected') "
                    "AND posted_at>=? AND source!=? AND instr(',' || sources || ',', ',' || ? || ',')=0 "
                    "ORDER BY posted_at DESC, id DESC LIMIT 1", (identity, since, source, source))
        if matches:
            row = matches[0]
            pid = row["id"]
            add_source(pid, source)
            log("confirmed_by", pid, f"{source} {ref}")
            a, b = row["area"], r["area"]
            if a is not None and b is not None and abs(a - b) >= 1:
                first = row["sources"].split(",")[0]
                note = (f"المصادر مختلفة في المساحة: {SOURCE_LABELS.get(first, first)} {a:g} م² "
                        f"و{SOURCE_LABELS.get(source, source)} {b:g} م²")
                log("source_conflict", pid, note)
                if row["status"] == "pending":
                    update_plot(pid, status="failed", note=note)
                else:
                    from .notify import notify
                    notify("edit", note, level="warning", plot_id=pid, important=True)
            x("UPDATE source_refs SET plot_id=? WHERE source=? AND ref=?", (pid, source, ref))
            return pid, "confirmed"

        key = plot_key(r)
        dup = q("SELECT id FROM plots WHERE plot_key=? AND status!='duplicate' "
                "AND instr(',' || sources || ',', ',' || ? || ',')>0 LIMIT 1", (key, source))
        status, note = ("duplicate", f"نفس القطعة اتسجلت قبل كده (#{dup[0]['id']})") if dup else ("pending", None)
        if msg_id is None:
            msg_id = min(-1, (q("SELECT MIN(msg_id) n FROM plots")[0]["n"] or 0) - 1)
        t = now()
        cur = _conn.execute(
            """INSERT OR IGNORE INTO plots(msg_id,posted_at,day_count,city,sector,block,plot,area,features,
               down_payment,project_reserved,project_total,plot_key,status,note,raw,created_at,updated_at,
               source,sources,ident) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (msg_id, posted_at, r["day_count"], r["city"], r["sector"], r["block"], r["plot"],
             r["area"], r["features"], r["down_payment"], r["project_reserved"], r["project_total"],
             key, status, note, raw, t, t, source, source, identity),
        )
        pid = cur.lastrowid if cur.rowcount else None
        x("UPDATE source_refs SET plot_id=? WHERE source=? AND ref=?", (pid, source, ref))
        return pid, "new"


def insert_plot(msg_id: int, posted_at: str, r: dict, key: str, raw: str) -> int | None:
    """Keep listener dedupe unchanged; key is unused because the event computes it."""
    pid, out = insert_event("telegram", str(msg_id), posted_at, r, raw, msg_id=msg_id)
    return pid if out == "new" else None


def log_unparsed(msg_id: int, text: str) -> bool:
    """A message that looks like a reservation but didn't parse. Logged once per message; True if new."""
    if q("SELECT 1 FROM log WHERE action='unparsed' AND detail LIKE ?", (f"msg {msg_id}:%",)):
        return False
    log("unparsed", detail=f"msg {msg_id}: {text}")  # the full text: /unparsed shows it
    return True


def set_unparsed_text(msg_id: int, text: str) -> None:
    """Replace a stored text (older rows kept only the first 200 characters)."""
    x("UPDATE log SET detail=? WHERE action='unparsed' AND detail LIKE ?", (f"msg {msg_id}: {text}", f"msg {msg_id}:%"))


def unparsed(day: str | None = None) -> list[dict]:
    """Every unparsed message (or one day's), newest first, with whether it was hidden or saved as a plot since."""
    rows = q("SELECT at, detail FROM log WHERE action='unparsed'" + (" AND at LIKE ?" if day else "") + " ORDER BY id DESC",
             (day + "%",) if day else ())
    hidden = {r["msg_id"] for r in q("SELECT msg_id FROM unparsed_dismissed")}
    out = []
    for r in rows:
        msg_id, _, text = r["detail"].partition(": ")
        msg_id = int(msg_id.removeprefix("msg "))
        plot = q("SELECT id, plot, city, status FROM plots WHERE msg_id=?", (msg_id,))
        out.append({"at": r["at"], "msg_id": msg_id, "text": text, "dismissed": msg_id in hidden,
                    "plot": plot[0] if plot else None})
    return out


def unparsed_today(day: str) -> list[dict]:
    """The panel's alert: today's unparsed messages, minus those saved as a plot since or hidden by the user."""
    return [u for u in reversed(unparsed(day)) if not u["plot"] and not u["dismissed"]]


def dismiss_unparsed(msg_id: int, hide: bool = True) -> None:
    if hide:
        x("INSERT OR IGNORE INTO unparsed_dismissed(msg_id, at) VALUES(?,?)", (msg_id, now()))
    else:
        x("DELETE FROM unparsed_dismissed WHERE msg_id=?", (msg_id,))


def update_plot(plot_id: int, **fields) -> None:
    fields["updated_at"] = now()
    if "status" in fields:  # done_at = when it was reserved / confirmed in the dashboard
        fields.setdefault("done_at", fields["updated_at"] if fields["status"] == "done" else None)
        if fields["status"] != "failed":  # candidates to pick from only make sense while in review
            fields.setdefault("choices", None)
    cols = ", ".join(f"{k}=?" for k in fields)
    x(f"UPDATE plots SET {cols} WHERE id=?", (*fields.values(), plot_id))


RESET_DROP = 5  # a counter this much lower than the one before = the channel started a new day


def _day_gaps(day: str) -> list[tuple[int, dict | None, dict | None]]:
    """Gaps in the channel's daily counter (إجمالي اليوم) on `day`, each with the saved messages around it.

    The channel's counter resets at ITS midnight, which is 11 PM in Cairo (2026-10-31: 122, 123, 124, 125 then 0, 0),
    so one Cairo day holds two runs. Rows go in message order and a big drop starts a new run; only numbers
    missing inside a run count. Counting the whole day as one run reported 1..121 as missing."""
    rows = q("SELECT msg_id, posted_at, city, plot, day_count FROM plots WHERE posted_at LIKE ? "
             "AND day_count IS NOT NULL ORDER BY msg_id", (day + "%",))
    runs: list[list[dict]] = []
    for r in rows:
        if not runs or r["day_count"] < runs[-1][-1]["day_count"] - RESET_DROP:
            runs.append([])
        runs[-1].append(r)
    out = []
    for run in runs:
        by_n = sorted(run, key=lambda r: r["day_count"])
        seen = {r["day_count"] for r in run}
        for n in range(by_n[0]["day_count"] + 1, by_n[-1]["day_count"]):
            if n not in seen:
                out.append((n, next(r for r in reversed(by_n) if r["day_count"] < n),
                            next(r for r in by_n if r["day_count"] > n)))
    return out


def missing_day_counts(day: str, include_dismissed: bool = False) -> list[int]:
    """Gaps in the channel's daily counter = messages we never received (or the channel skipped).
    Gaps the user hid (gap_dismissed) are left out unless include_dismissed."""
    gaps = {n for n, _, _ in _day_gaps(day)}
    if not include_dismissed:
        gaps -= {r["counter"] for r in q("SELECT counter FROM gap_dismissed WHERE day=?", (day,))}
    return sorted(gaps)


def gaps() -> list[dict]:
    """Every counter gap on every day, newest first, with the messages just before and after it."""
    out = []
    days = [r["d"] for r in q("SELECT DISTINCT substr(posted_at, 1, 10) d FROM plots WHERE day_count IS NOT NULL "
                              "ORDER BY d DESC")]
    for day in days:
        hidden = {r["counter"] for r in q("SELECT counter FROM gap_dismissed WHERE day=?", (day,))}
        for n, before, after in reversed(_day_gaps(day)):
            out.append({"day": day, "counter": n, "dismissed": n in hidden, "before": before, "after": after})
    return out


def dismiss_gap(day: str, counter: int, hide: bool = True) -> None:
    if hide:
        x("INSERT OR IGNORE INTO gap_dismissed(day, counter, at) VALUES(?,?,?)", (day, counter, now()))
    else:
        x("DELETE FROM gap_dismissed WHERE day=? AND counter=?", (day, counter))


def new_today(key: str, day: str, items) -> set[str]:
    """Items not seen yet under `key` for `day`, then remembered. Kept in settings so a restart doesn't
    repeat a warning; a new day starts empty."""
    saved_day, _, saved = (get_setting(key, "") or "").partition(":")
    seen = set(saved.split(",")) - {""} if saved_day == day else set()
    new = {str(i) for i in items} - seen
    if new:
        set_setting(key, f"{day}:" + ",".join(sorted(seen | new)))
    return new


def region_key(city: str, sector: str) -> str:
    from .parser import normalize
    return f"{normalize(city)}|{normalize(sector)}"


def get_region_alias(city: str, sector: str) -> str | None:
    rows = q("SELECT dash_region FROM region_aliases WHERE tg_key=?", (region_key(city, sector),))
    return rows[0]["dash_region"] if rows else None


def set_region_alias(city: str, sector: str, dash_region: str) -> None:
    x("INSERT INTO region_aliases(tg_key,dash_region,created_at) VALUES(?,?,?) "
      "ON CONFLICT(tg_key) DO UPDATE SET dash_region=excluded.dash_region",
      (region_key(city, sector), dash_region, now()))
