# baytwaten-sync – Telegram → dashboard reservation sync

## What this is
A standalone local tool. It reads plot-reservation messages ("🏗 تم حجز قطعة") from an external Telegram
**channel** (بيت الوطن | موقع م. ربيع). It shows them in its own panel at http://localhost:8800, and on approval
it marks the same plot as reserved in **our** Laravel dashboard (madinty).
Since 2026-12-14 reservations also come from a second source, eltaiseer's public official-status feed, so the work goes on
when the channel is down (it was, about 2026-12-10/11). Every source feeds the same table and flow (see `app/sources/`).

The user speaks Egyptian Arabic, so reply in Egyptian Arabic. Code, comments and commits stay in English.
UI text is Egyptian Arabic, RTL.

## Hard constraints (decided with the user, don't revisit)
- **Never modify the dashboard backend.** We act as a logged-in user over HTTP, the same requests the browser sends.
- **The panel stays separate from the dashboard.** No changes to dashboard pages.
- **The Telegram channel isn't ours.** It's private, we're only members, and it's a channel, not a group.
  So no bot: we read it with Telethon on a member account (`login.py` makes `telegram.session`).
- **The user can start/stop listening any time.** On start it catches up on everything posted while stopped
  (`last_msg_id` in settings), so nothing is lost.
- **Safety over automation.** The dashboard is only changed on a certain match. Anything doubtful goes to "محتاج مراجعة".
  Auto mode is opt-in, via a checkbox in the panel.
- Runs locally on the user's Windows machine (`start.bat`). A VPS is possible later.

## Layout
- `app/backup.py`: online daily SQLite backup after 2 min, checked hourly; keeps 14 files in `backups/`.
  `POST /api/backup` runs it now. The daily pass prunes read notifications older than 90 days, never the audit log.
- `app/main.py`: `POST /api/plots/bulk` handles mark-done/reject/reset/verify with status guards, at most 1000 ids; never reserves.
  `day_summary(day)` / `GET /api/summary?day=` and `summary_loop()` send one important summary after 23:50 Cairo.
  `GET /api/stats?day=&days=7` gives 24 hourly counts and 1..31 daily totals, excluding duplicate/rejected.
- `dashboard.search_in_city(number, city)` is the search every check uses (find_target, compare, check_rows, candidates).
  A number of 1-3 characters (`SHORT_NUMBER`) reads the city's zones (labels "region (city)") one by one, and a longer one
  does so only when its global search hit `MAX_PAGES`. `q=1` matches >10000 plots, so the global read stopped before
  the plot: 248 backfilled rows (all short numbers) stayed pending though madinty had them reserved (2026-12-15).
  No hit in the city's zones falls back to the global search. Search cache key = number|city.
- `EltaiseerSource.on_release` queues `official.check_rows(source, rows)` after saving cancellations.
  It shares full-check matching rules and notification keys; only reads madinty and adds release pairs.
  `dashboard.ZONE_CONCURRENCY = 3`: the full official scan reads up to three zones at a time, still retries each three times.
- `app/parser.py`: parses a message into city/sector/block/plot/area/features/down_payment/day_count/project counts.
  `_number()` reads thousands separators ("1,050", "1،050", "١٬٠٥٠", "1 050" = 1050; a comma before 1-2 digits is a decimal).
  Before 2026-12-14 areas over 1000 read as 1; the 78 stored rows were fixed (log `area_fixed`).
  `normalize()` folds Arabic variants (ة/ه, ى/ي, أ/ا, digits, punctuation). It applies NFC and drops combining marks
  first: madinty writes "حدائق" as ي + combining hamza (U+064A U+0654), Telegram as one ئ, and they never matched. `plot_key` = city|sector|block|plot.
  Hourly "🔥 الأكثر حجزًا" summaries are ignored.
  The header may carry a count: "تم حجز 1 قطعة" parses (`HEADER_RE`). A count above 1, or two "رقم القطعة" lines, never
  parses (one plot per row); `why_unparsed()` says so.
- `app/listener.py`: Telethon client. Resolves the invite link via `CheckChatInviteRequest`, then runs a NewMessage handler and `catch_up()`.
  - **Don't rely on push updates alone.** Telethon can miss channel updates after a short disconnect or sleep.
    On 2026-10-28, counter 67 (msg 16244) never reached the handler. It was posted while the listener ran and
    edited 16 minutes later, so either the push was missed or its original text didn't parse. We can't tell which.
  - The client is created with `catch_up=True`, and `start()` calls `client.catch_up()` once the handler is registered.
  - `resync()` re-reads the latest `RESYNC_LIMIT` (100) messages by recent window, **not** `min_id=last_msg_id`,
    because a missed message can be older than `last_msg_id`. `_resync_loop` runs it every `RESYNC_EVERY` (2 min)
    while listening, and at most every `GAP_RESYNC_EVERY` (1 min) while `missing_day_counts()` is non-empty.
    Recoveries are logged as `resync_recovered`. The window can reach into yesterday, which is fine.
  - `refetch_today()` re-reads all of today, ignoring `last_msg_id`. It's behind the gap alert's
    "🔁 هات الرسايل الناقصة" button (`POST /api/listener/refetch-today`).
  - Edits: a `MessageEdited` handler runs `save_edit()`.
    - A message we never saved gets saved now; it may only parse after the edit.
      If it was posted before today (Cairo) it is saved `old=True` = verify only, never reserved, even in auto mode:
      the channel edits old messages too (2026-11-11 00:00: msg 12721 from 2026-09-27, "تم حجز 1 قطعة").
    - A saved row that is still `pending` takes the new plot fields (`EDIT_FIELDS`), is logged as `edited`
      ("plot: 6172 -> 6173"), and is queued again.
    - A row with any other status is left alone (it may already be reserved in the dashboard) and logged as `edit_ignored`.
    - An edit that no longer parses is logged as `edit_unparsed`.
    - Resync doesn't apply edits to rows that already exist. Only the handler does.
  - A message containing "تم حجز" that doesn't parse is logged once as `unparsed` (`msg <id>: <first 200 chars>`).
    `db.unparsed_today()` feeds the panel's expandable "في N رسالة مااتقرتش" alert, leaving out any message that has a
    plot row since, or that the user hid with its ✕ (table `unparsed_dismissed`, `POST /api/unparsed/{id}/dismiss|restore`).
  - The full text is logged; rows before 2026-10-29 kept only 200 characters.
  - Page `/unparsed` (`app/static/unparsed.html`, header link "📨 رسايل مااتقرتش") lists every unparsed message, all days, as
    open / hidden / saved-since. Each card shows the reason (`parser.why_unparsed()`), the counter, the times and the full text.
    `GET /api/unparsed` reads them back from the channel while the listener is connected (`Listener.fetch()`, read-only):
    it upgrades truncated texts and adds the post/edit times.
  - Counter gaps: the panel's alert lists today's open gaps as chips, each with a ✕ (`POST /api/gaps/{day}/{n|all}/dismiss|restore`,
    table `gap_dismissed`). A hidden gap leaves `missing_day_counts()` (so also the alert, the header badge and the gap
    resync), unless `include_dismissed=True`. When "هات الرسايل الناقصة" brings nothing back, the channel itself skipped it.
    The unparsed page's "🔢 عدادات ناقصة" tab (`?tab=gaps`, `GET /api/gaps` = `db.gaps()`) lists every day's gaps as ranges,
    with the messages around each (12 or fewer), hide/restore per gap or per day, and "🔁 هات رسايل اليوم ده"
    (`POST /api/gaps/{day}/refetch` -> `Listener.refetch_day()`, that day only, deduped). Its toast says which missing
    numbers aren't in the channel at all (`parser.day_counter()` over every message read, parsed or not) and which are
    there but unreadable.
  - **History:** Telegram has no read limit here, the channel keeps everything (since 2025-02, ~17,600 messages). The panel
    only started on 2026-10-28 and its first catch-up read just that day, so earlier days (e.g. 2026-10-01: 207 messages,
    207 in madinty) have no rows. `refetch_day()` brings a day back; for a **past** day it saves with `old=True`, which
    routes new plots to `on_old_plot` = verify only, never approve, even in auto mode (a plot available in madinty weeks
    later may have been cancelled). The compare page shows "📥 هات رسايل اليوم ده من التليجرام" when telegram < dashboard.
  - **The channel's counter resets at its own midnight = 11 PM Cairo** (2026-10-31: 122..125, then 0, 0). `db._day_gaps()`
    splits a Cairo day into runs at a drop of more than `RESET_DROP` (5) and only counts gaps inside a run.
    Before that, 2026-10-31 showed 1..121 as missing.
  - **The channel itself skips numbers**, checked against the channel on 2026-11-04: 2026-10-30 goes 4 (16:00) -> 119 (18:20),
    2026-10-25 jumps 17 -> 36 and 47 -> 123 within a minute, 2026-10-29 has 77, 79, 79 and no 78. Those gaps are real
    in the counter but no message was ever posted, so hiding them is right.
  - "✈️ افتح في التليجرام" links are `tg://privatepost?channel=<id>&post=<msg_id>`. They open the Telegram desktop app,
    members only. The id is saved as setting `tg_channel_id` when the listener connects.
- `app/sources/`: every source of reservations. Spec `docs/superpowers/specs/2026-12-14-multi-source-design.md`,
  plan `docs/superpowers/plans/2026-12-14-multi-source.md`.
  - Every source saves through `db.insert_event(source, ref, posted_at, r, raw, msg_id=None)`: `r` is the
    `parse_reservation()` dict. It returns `(plot_id, "new"|"confirmed"|"seen")`:
    - `seen`: this `(source, ref)` was saved before (table `source_refs`).
    - `confirmed`: another source already has a row with the same `ident` = normalized `city|block|plot`, posted within
      `DEDUPE_DAYS` (30), not duplicate/rejected. The row gains the source in `plots.sources` (log `confirmed_by`).
      Areas 1 m² or more apart: log `source_conflict`; a pending row goes to review with "المصادر مختلفة في المساحة".
    - `new`: a row like before. `plots.source` = who reported it first. Non-Telegram rows get a negative `msg_id`.
    - `insert_plot()` is a wrapper with its old contract, so the listener is unchanged.
    - Telegram's block differs from eltaiseer's square in 0.4% (السادات الحى المتميز). Those make two rows, which
      `main._merge_if_linked()` joins once both link to the same madinty plot (the later one becomes duplicate, log `merged`).
  - `eltaiseer.py`, `EltaiseerSource` (label التيسير). Read only, no login: GET `https://eltaiseer.com/baitelwatan/api/plots?public=1`
    (all ~15,558 phase-11 plots, ~3 MB) and `/api/delta?since=<server_time>&since_event=<id>` (rows changed since then).
    - Its copy of the official status is `official_plots` / `official_zones`. A poll every `ELTAISEER_EVERY` (60 s)
      diffs delta rows against it; a full fetch every 30 min, when the copy is empty, or after 6 h away.
    - `available -> reserved` is a reservation (`posted_at` = `status_since`, Cairo time, ref `pid:status_since`).
      `reserved -> available` is only an important notification (kind `released`) and log `official_release`.
    - First run: a baseline, only today's reservations become rows. An event before today goes to `on_old_plot` (verify only).
    - A broken payload (not JSON, missing keys, fewer than 90% of the stored rows, more than 10 and 10% odd rows)
      changes nothing and sets the error. 116 live rows have no `pid` (mostly السادات): they're keyed `z<zone>:<number>`.
      A delta naming an unknown zone triggers a full fetch.
    - `to_plot()` builds the Telegram-shaped dict: square = block, 🏘 = Telegram's most used sector for that city+block
      (`telegram_sectors()`), else the middle of the zone sector ("المرحلة الحادية عشر - <🏘> - <city>").
    - Measured 2026-12-14: `status_since` is Cairo time (8,206 Telegram posts within ±15 min); square = Telegram's
      المربع in 10,018 of 10,060 rows. madinty's تاريخ الحجز for 565A/565B equalled `status_since` to the minute,
      which questions the "madinty is UTC" note under Comparison; not resolved.
    - `backfill_day(day)` re-reads one day's reservations (verify only). 12-10..12-12 all matched existing rows.
  - `__init__.py`: `TelegramSource(listener)` and `Sources([...])`. ▶/⏸ (`/api/listener/start|stop`) start/stop every
    enabled source; `listener_enabled` belongs to the registry now. Setting `source_off:<name>` turns one off.
    `retry_failed()` (from `watch()`, every `RETRY_EVERY_MIN` = 2 min) starts again an enabled source that is down with an
  error while running (log `source_retry`): at Windows sign-in the panel can start before the network is up, and on
  2026-12-15 Telegram gave up after 5 tries and stayed stopped. A source stopped on purpose is never restarted.
  `states()` gives ok / warn (stopped or late) / bad (error, or `last_ok_at` older than `STALE_AFTER`: Telegram 600 s,
    eltaiseer 300 s) / off. `watch()` notifies once when a source, or every source, goes bad while running.
  - API: `GET /api/sources`, `POST /api/sources/{name}/{on|off}`, `POST /api/sources/eltaiseer/backfill?day=`;
    `/api/state.sources` + `sources_running`. Page `/sources` (`app/static/sources.html`, "🛰 المصادر").
  - Later (not built yet): م. ربيع's site (baytwaten4all.online, needs the user's login, RABIE_USER/RABIE_PASSWORD in `.env`)
    and a third site the user will send. Each plugs into `Sources` and `insert_event()` the same way.
- `app/official.py`: madinty vs the official status, read-only until a button is pressed.
  - `run_check()` (hourly, 5 min after startup, and `POST /api/official/check`): `dashboard.all_plots()` reads madinty zone
    by zone (~34,000 plots, ~7 min, each zone retried 3 times), indexes it by city + base number, and matches every
    official plot with the same `match()` and region aliases as Telegram rows. Result in setting `official_check`.
    Lists `reserve` (reserved officially, available in madinty) and `release` (the reverse). 2026-12-14: 15,014 of 15,558
    matched, 6 reserve, 16 release.
  - madinty sub-plots (`36-1-1`, السادات الحى المتميز) are never listed: the feed shows the number as one row with one status.
  - `fix()` re-reads both sides (`current_snapshot(max_age=120)`, `dashboard.get_plot`) and refuses when they no longer
    disagree. `dashboard.set_status()` = the same update-status POST as `reserve()`. A release needs `confirm=1`;
    `/api/official/fix-all` only reserves. `alias_suggestions()` proposes region aliases (none yet live).
  - Compare page section "🏛 مدينتي مقابل الموقع الرسمي"; the `/compare` badge adds both counts.
  - The official site lags: a release whose madinty plot has a done row posted after the official `status_since`
    is `backed` (`official.backed()`, computed on read by `view()`, never stored). The page shows "✅ اتحجزت … الرسمي متأخر"
    instead of the button, `fix()` refuses it, and it is left out of the badge and notifications (454B/506B, 2026-12-15).
- `app/db.py`: SQLite (`data.sqlite3`, overridable with `SYNC_DB_PATH`, which tests use). Tables: `plots`, `settings`, `region_aliases`, `log`,
  `source_refs`, `official_plots`, `official_zones`.
  - Plot statuses: pending | done | rejected | failed | duplicate.
  - `missing_day_counts()` uses the channel's sequential "إجمالي اليوم" counter to detect missed messages.
  - Small ALTER-based migrations live in the module body.
  - `insert_plot()` dedupes with `INSERT OR IGNORE` on the UNIQUE `msg_id`, because the handler, catch-up and
    resync can save the same message concurrently. Saving any message twice is safe.
- `app/dashboard.py`: the dashboard client. See "Dashboard facts" below.
- `app/main.py`: FastAPI app and `/api/*` endpoints.
  - `find_target(plot)` is the read-only lookup: search + `match()`, returns `(target, confident, suggestion, reason)`.
  - `approve()` builds on it and reserves. Anything doubtful becomes `failed`.
    An **auto** approve that hits a network error (DNS, connection, timeout, 5xx: `_transient()`) stays `pending`
    instead, logged `approve_error`; `enqueue_pending()` queues such rows as `new`, so the recheck retries the auto
    reservation while auto mode is on. Error notes use `_err()` (httpx timeouts have an empty message).
  - `verify()` builds on it and is **read-only**. It never sends update-status and never marks `failed`.
    A pending plot whose confident single match is already `reserved` in the dashboard becomes `done`
    (note "كانت محجوزة في الداشبورد (اتشافت تلقائي)", log `auto_verified`). Anything else, errors included,
    leaves the row untouched; errors are logged as `verify_error`. Skipped when the dashboard isn't configured.
  - Background worker: one `asyncio.PriorityQueue` started in the lifespan: 0 = a new reservation, 1 = a check of a row
    posted today, 2 = a check of an older row, so a backfill's ~2,700 checks never delay today's reservations
    (2026-12-14: حدائق العاشر 17 waited 40 min behind them). A 'verify' already waiting is upgraded by a later 'new'.
    In auto mode `on_new_plot` logs `auto_queued`; `enqueue_pending` re-queues as 'new' a pending row with
    `auto_queued` and no `approve*` log (its job was lost to a restart), never other rows. `on_new_plot` only enqueues, so `catch_up()`
    and `/api/listener/start` never wait on the dashboard. A new plot runs `approve()` in auto mode, `verify()`
    otherwise. Jobs run one at a time, `JOB_DELAY` (0.3s) apart. Searches are cached per plot number for
    `SEARCH_TTL` (60s) in queued jobs; manual approve always searches fresh. A plot is queued once at a time.
  - Every `RECHECK_EVERY` (5 min) all still-pending rows are queued for `verify()`, to catch plots reserved by
    hand in the dashboard after the message arrived. `POST /api/plots/verify-pending` (panel button
    "🔄 راجع مع الداشبورد") does the same and waits, returning `{checked, done}`. Only one such run at a time (409 otherwise).
    Its live progress is in `/api/state.verify_batch` (`{total, checked, done}`), which the panel polls every 0.5s
    to drive a progress-bar popup.
    `/api/state.queue` drives the header pill "بيراجع مع الداشبورد… (N)".
- Comparison with madinty (`compare_day(day)` in `app/main.py`, read-only):
  - It reads the dashboard's own "reserved on that day" list: `dashboard.reserved_on(day)` =
    `status=reserved&reserved_from=day&reserved_to=day`, every page. The "تاريخ الحجز" column is parsed as `reserved_at`.
  - Each dashboard plot goes into one bucket:
    - `ok`: linked to a Telegram row posted that day.
    - `other_day`: linked to a row from another day. E.g. yesterday evening's messages recovered and reserved this morning.
    - `likely`: not linked, but a row ticked by hand has the same city and number.
    - `fixed`: not linked, but we reserved it that day with a fix button to match the official status (log `official_fix` /
      `source_fix`, `_fixes_on(day)`). madinty stamps the fix date, not the real reservation date. Not counted as wrong.
    - `wrong`: no Telegram message at all.
  - Every Telegram row of that day lands in one bucket too: `ok`, `likely`, `tg_other_day` (done, but madinty reserved it
    on another day: fixed later, or 12-2 AM, see below) or `not_reserved` (still pending or in review). The page shows
    both sums: telegram = ok + likely + tg_other_day + not_reserved, dashboard = ok + other_day + likely + fixed + wrong.
  - **madinty's تاريخ الحجز is UTC**, and so is its reserved_from/reserved_to day filter, so Cairo's 12-2 AM reservations
    count on the day before. `_dash_local()` converts it; the page and notifications show Cairo time (`reserved_local`).
  - Page `/compare` (`app/static/compare.html`, "📊 مقارنة مع مدينتي") calls `GET /api/compare?day=` on load and on demand,
    never on the 5s poll. It has a day picker (`?day=` in the URL), summary cards, a verdict and one collapsible table per bucket.
  - `compare_loop` runs a minute after startup, then every `COMPARE_EVERY` (15 min), for today. Each new `wrong` plot gets
    one important notification (`db.new_today("compare_notified", …)`). Today's last result is in `/api/state.compare`
    (`{day, wrong, checked_at}`), which drives the header badge.
  - On 2026-10-28: Telegram 133 vs madinty 138. That was 4 from the day before, plus #1601 (العلمين plot 10),
    which was reserved by hand with no message.
- `app/notify.py`: notifications.
  - `notify(kind, title, body, level, plot_id, important, throttle)` stores a row in `notifications`.
  - `important=True` also shows a Windows toast via PowerShell's WinRT API. It goes through `-EncodedCommand`
    (UTF-16) so Arabic survives, uses PowerShell's app id, and needs no dependency. Clicking it opens `/notifications`.
  - The user wants Windows popups **only for the important things**; everything else is listed on the page.
    - Important: auto-mode reservations, review/failed rows from auto or background jobs, unparsed messages,
      gaps still missing after a resync (once per counter per day, kept in settings `gap_notified`),
      channel edits to rows already handled, and errors (dashboard down, channel unreadable). Errors are throttled to one per 10 min.
    - Page only: new plots, auto-verified, manual reservations, recoveries, listener start/stop, settings, panel toasts.
  - Setting `win_notify` (default on) is toggled on the page.
  - `/api/notifications` (filter all/important/unread), `/read?up_to=`, `/{id}/read` (one, from the header's 🔔 dropdown), `/panel` (the panel's toasts), `/windows/{on}`, `/test`.
- `app/static/notifications.html`: the notifications page at `/notifications`. Grouped by day, with filters, auto-refresh,
  and "افتح القطعة" links (`/?q=<plot>`). What's shown while the page is visible counts as read. The header's 🔔 link
  shows unread important ones.
- `app/static/shell.js` + `shell.css` (served under `/static`): shared by every page.
  - The header is one row: brand, nav links (`LINKS`, each with an optional badge; icons only below 1150 px), the 🔔 icon
    (the `bell: true` entry, with its unread badge: it opens a dropdown of the 8 latest important notifications, each with a ✓
    to mark it read, "علّم الكل مقروء" and a link to the full page) and a small status button ("شغال" / "متأخر" / "مشكلة" /
    "واقف", plus 🔄N queue and ⚡ auto tags; details in its tooltip). It opens a dropdown with every source, madinty,
    the auto-mode switch and the ▶/⏸ button for every source. It polls `/api/state` every 5s; pages subscribe with `Shell.onState(fn)`.
  - Helpers `$`, `esc`, `t12` (12-hour clock with ص/م, used for every time shown), `api`, `toast`, `STATUS`.
  - Adding a page: one `LINKS` entry plus one `FileResponse` route in `main.py`.
  - A refresh reopens the same view on every page. Each page keeps its tab/filter/day/search/sort in the URL
    (`param()` / `setParam()`; index: `tab`, `day`, `search`, `sort`, `dir`; notifications: `filter`; unparsed: `tab`;
    compare: `day`). `Restore` (shell.js, sessionStorage) brings back the scroll position per URL and which `<details>`
    were open, and the header links reopen each page's last view. It hooks `history.replaceState`, so pages just update their URL.
    `/?q=<plot>` links are rewritten to `?tab=all&day=all&search=<plot>`.
- `app/static/index.html`: the panel (الحجوزات). Vanilla JS, polls `/api/state` and `/api/plots` every 5s.
  - A day picker (→ / date / ← / النهارده / كل الأيام) filters every tab. `?day=YYYY-MM-DD` or `?day=all` is kept in the URL;
    with no `day` it follows today. The cards and tab counts come from `GET /api/plots/counts?day=` (empty = every day).
  - Every column header sorts the table (click again to flip), in every tab. Sorting is client-side (`COLS`, `sortRows`);
    `?sort=<key>&dir=asc|desc` is kept in the URL, default newest message first. `/api/plots` returns up to 5000 rows.
    "اتحجزت امتى" is `plots.done_at`, set by `db.update_plot()` whenever the status becomes done (cleared otherwise);
    older rows were backfilled from the last `approve`/`auto_verified` log entry. It is when we reserved or confirmed it,
    not madinty's own تاريخ الحجز.
- UI extras (2026-12-15): the panel shows every row in one place (an archive filter for backfilled
  rows was tried and removed on the user's request), has row checkboxes with a sticky bulk bar (`/api/plots/bulk`) and a chart card from `/api/stats` (by hour + last 7 days,
  inline SVG). Below 700 px the table turns into cards (`data-label` per cell). Dark mode: `<html data-theme>`, set from
  localStorage `theme` (or the system setting) by a small inline script in each page's `<head>`; the switch is in the
  status dropdown. Colors are CSS variables in shell.css with a `[data-theme=dark]` set; don't hard-code light colors.
- `check_dashboard.py`: read-only connection check (login + search, prints parsed rows, dumps `debug_page.html` if nothing parsed).
- Desktop launcher: `scripts/make_shortcut.ps1` draws `app/static/icon.ico` (also the tab icon) and creates the desktop
  shortcut "بيت الوطن – الحجوزات" -> `start.bat`, window minimized. Keep the script saved as UTF-8 with BOM, or
  PowerShell 5.1 garbles the Arabic. `run.py` opens the browser once the server answers; if the port is already
  taken (the panel is running), it only opens the browser and exits.
- `scripts/find_message.py N`: read-only. Finds today's channel message with daily counter N and says which
  `parse_reservation()` check rejects it. It uses a temp copy of `telegram.session`, so it's safe while the panel runs.
- `tests/`:
  - `test_parser.py`: plain asserts, run with `python -m tests.test_parser`.
  - `sample_messages.txt`: real channel messages.
  - `test_verify.py`: verify/worker flow against `fake_dashboard` served in-process (`httpx.ASGITransport`)
    with a temp DB. Run with `python -m tests.test_verify`.
  - `test_listener.py`: resync, refetch, unparsed logging, msg_id dedupe and the gap trigger, against a fake
    Telethon client with a temp DB. Run with `python -m tests.test_listener`.
  - `test_sources.py`: insert_event dedupe, the eltaiseer source against a fake feed (`httpx.MockTransport`), the registry.
  - `test_official.py`: the official check, fixes and alias suggestions against `fake_dashboard`.
  - `fake_dashboard.py`: mock of the Laravel dashboard. `POSTS` records every update-status call.
  - `seed_fake_messages.py`: pushes the samples through the listener with no Telegram account.

## Dashboard facts (from the user's DevTools captures)
- Base: `https://madinty.test-domain-devunity.com`. This is a test domain; production may differ (`DASHBOARD_BASE_URL`).
- Login: `/dashboard/login`. A form POST to the same URL with fields `_token` (hidden CSRF), `email`, `password`
  and `remember`. Verified from the live page.
- Search is a **server-rendered page**, not JSON:
  `GET /ar/dashboard/land_plots?q=<plot>&phase_id=&zone_id=<id>&district_id=&distinction=&status=&reserved_from=&reserved_to=&per_page=500`.
  - We send only `q`, `per_page=500` and `page`, then filter locally.
  - `q` is a substring search across all cities: `q=163` also returns `163A` and `163-5`.
  - **Results are paged.** A short number has many hits (`q=10` returns 655 rows). `search()` reads `page=1,2,…`
    until a page comes back short (at most `MAX_PAGES`). Reading only page 1 made السادات `C10` and الفيوم plots
    look "not found". `per_page` above 1000 silently falls back to 50.
    `reserve()` loads the CSRF token with one tiny page, not a full search.
  - Table columns: # | رقم القطعة | المرحلة | الموقع (city) | المنطقة (region) | المجاورة | المساحة (م²) | … | الحالة (dropdown button) | تاريخ الحجز | الإجراءات (تعديل).
  - `parse_plots_page()` maps columns by header text. It takes the id from a `land_plots/<id>` link in the row, falling back to the # column.
- Reserve: **POST** `/ar/dashboard/land_plots/{id}/update-status`, JSON `{"status":"reserved"}`.
  - Needs the session cookie plus an `X-CSRF-TOKEN` header (taken from `<meta name="csrf-token">` on any page).
  - Response: `{success:true, message:"تم التحديث بنجاح", plot:{id, plot_number, area, status:"reserved", land_zone_id, ...}}`.
- Matching: Telegram 🏙 = الموقع, 🏘 = المنطقة. Areas are rounded in Telegram (594 vs 594.20), so the tolerance is < 1 m².
  - **Confident needs the area too** (decided with the user): city, region, number+neighborhood and area within 1 m².
    A right-looking plot with a different area (#90: TI39 is 583.3 m², Telegram says 685) becomes `failed` with
    `suggest_id`. The note says what differs, and you confirm with "اربط وحدّث". Unknown area on either side doesn't block.
  - Some cities keep the neighborhood in the plot number, after it (السادات `163-5`, أسيوط الجديدة `163A`) or
    before it (العاشر من رمضان `CA23`, السادات المحور المركزى `D29`). Telegram
    sends the bare `163` and puts the neighborhood in المربع (`المجاورة 5`). `same_plot_number()` splits a number
    into (base, suffix) and matches when the bases agree and either the suffixes are equal or Telegram has none and
    the dashboard suffix equals the block's last token. A different neighborhood never matches.
  - Neighborhood code (`_code`): Latin letters or digits after منطقة/المجاورة anywhere in a block, region or
    المجاورة, with spaces dropped. Telegram writes some codes spaced: "منطقة ( T I)" -> `ti` (the dashboard has `TI38`).
    Arabic words may follow the code: "منطقة (CC) فيلات" -> `cc` (العاشر من رمضان `CC45`). A block can name two codes,
    "المجاورة 1- منطقة B" -> {1, b}; either may match. السادات الحى المتميز numbers plots `35-1-1` (number, المجاورة,
    sub-plot): the sub-plot is ignored and the area picks among `35-1-1/2/3`; a tie stays "أكتر من قطعة مطابقة".
    A candidate whose own code (from its plot number, المجاورة or region) contradicts Telegram's is dropped
    entirely, not even suggested. Before this, a bare `38` in district TJ was suggested for "( T I)".
    A number followed by فدان is a size, not a code (`CODE` lookahead): المنيا الجديدة region "منطقة 1360 فدان بالامتداد"
    otherwise contradicted block "المجاورة الرابعة" (code 4) and plot 157 was "not found".
  - Neighborhoods written as ordinal words: أسيوط الجديدة block "المجاورة الرابعة" + 🏘 "الحى السادس مجاورة (4-5)" is madinty
    `37-4` in "الحى السادس - المجاورة 4 - 5". `dashboard._key()` (normalize + drop ال before مجاورة/منطقة + ordinal word
    right after them -> digit) is used for codes and every region comparison, including `main.py`'s candidates/alias checks.
  - A digit code followed by a letter names both: أسيوط الجديدة block "المجاورة الرابعة A" ("مجاوره 4 a") is madinty `151A`
    with المجاورة A (`block_codes()` adds 4 and a to "4a"; spaced letters like "( T I)" stay one code).
  - Letter suffix Telegram never names: أكتوبر الجديدة has `154A` (743.9) / `154B` (500) while Telegram sends "154" with no
    code in the block. `same_number_loose()` lets any suffix through only when Telegram names no neighborhood at all;
    such a guessed suffix is confident only with both areas known and exactly one within 1 m².
  - Letter suffix only the block tells: أكتوبر الجديدة منطقة عمرانى 2 has `565A`/`565B` with the same area and region
    (المجاورة A / B). The channel writes A's block as "منطقة عمرانى 2 - الحى الثانى" and B's as the bare sector
    "منطقة عمرانى 2 جنوب طريق الواحات" (788 of 788 area-decided matches agreed, checked 2026-12-14). `dashboard.BLOCK_CODES`
    maps (city, block) to that implied code; `block_codes()` uses it only when the block names no code itself.
    Before it, every same-area pair landed in review, and manual picks linked 32 messages to the other letter.
  - `region_ok()` is the one region check (match, candidates window, review note, alias). It also accepts a region whose own
    " - " parts each equal 🏘 or a block run: "منطقة عمرانى 2 جنوب طريق الواحات - الحي الثاني" = 🏘 + block's "الحى الثانى".
  - A region of 🏘 (or a block run) plus a trailing code the block names matches too: القاهرة الجديدة "الحى الرابع منطقة
    بيت وطن E" for 🏘 "الحى الرابع منطقة بيت وطن" + block "الحى الرابع - منطقة (E)" (~130 backfilled rows, 2026-12-15).
    A leading منطقة may wrap them: دمياط الجديدة "منطقة غرب المدينة (E)" for block "غرب المدينة - منطقة ( E )".
  - The region matches if it equals 🏘 or any run of whole " - " parts of the block (first part, whole block, last two…).
    أسوان: block "منطقة 350 فدان - جنوب الحى السياحى - منطقة (2)" holds the region "جنوب الحى السياحى - منطقة (٢)". Example: السادات 🏘
    "المحور المركزى" with block "المحور المركزى الثانى - منطقة D" matches the region "المحور المركزى الثانى".
    These are exact (normalized) comparisons, never prefix guessing.
  - If the city and number match but the region name differs, the plot becomes `failed` with `suggest_id`.
  - The "اربط وحدّث" button stores a `region_aliases` row and reserves the plot.
    - It re-runs the match first. A saved suggestion can be stale after a matching fix (e.g. the TJ plot
      saved for "( T I)"). If today's suggestion differs, it updates the row, logs `link_region_stale`,
      returns 409 and acts on nothing.
    - It only stores an alias when the region name actually differs. An area-only difference teaches no alias.
    - Rows in review are re-matched read-only by `refresh_failed()` every `RECHECK_EVERY` and on "🔄 راجع مع الداشبورد",
      so their note/suggestion follow matching fixes (log `rematched`). It never reserves; a confident match already
      reserved in the dashboard becomes done (`auto_verified`).
    - When several candidates fit equally (السادات `56-1-1` 630.0 vs `56-1-2` 630.5, Telegram "630"), the row keeps them in
      `plots.choices` (JSON) and the panel shows one button per candidate, with its madinty status.
    - "🔎 اختار من مدينتي" (every pending/review row) opens a window listing every madinty plot for that number
      (`GET /api/plots/{id}/candidates?q=`, read-only, any other number can be searched). Each row shows which of
      city / number / region / area agree, the likeliest first. Picking one asks first, then
      `POST /api/plots/{id}/approve?dashboard_id=&q=` reserves it, or just links it if already reserved. The id must
      still exist in a fresh `dashboard.get_plot(id)`, else 409 (log `manual_pick`). No region alias is learned from a pick.
    - The window also searches by المنطقة (`region=`) and by #مدينتي (`dashboard_id=`, wins over the rest).
      - Region: madinty's own `zone_id` filter. `dashboard.zones()` reads the list page's `select[name=zone_id]`
        (~163 "region (city)" labels, cached 1 h, `GET /api/dashboard/zones` feeds a datalist). An exact label wins, else every
        label containing the text (10 at most). An empty number lists the whole region. Without it, a short number like "2"
        read 20 pages x 500 = the 10000-row cap.
      - Id: madinty can't search `q=<id>`. `dashboard.plot_ref(id)` reads `/land_plots/{id}/edit` (GET only): the
        `plot_number` input and the selected `land_zone_id`. `get_plot(id)` = search(number, zone_id) filtered by id: one exact,
        fresh row. `find_target(force_id=)` and `approve_one` use it too, because a check through `search(q)` could miss the
        plot past the 10000-row cap. (`/land_plots/{id}` itself answers 500.)

## Status (2026-10-28)
Done and tested locally: the parser on real messages, the panel UI, dedupe and gap detection, and the whole approve flow
against `tests/fake_dashboard.py` (auto re-login on expired session, CSRF, confident match, region alias, not found,
already reserved).

`check_dashboard.py 163` verified against the real dashboard: login and table parsing work. Its rows exposed the
neighborhood-in-plot-number case, now covered by `test_match_real_rows`.

A real reserve POST from the panel works, and ▶ catches up on the real channel over Telethon.
Catch-up exposed that most of the day's plots were already reserved by hand, which led to the read-only `verify()` flow.
That flow also works against the real dashboard: its first 5-minute recheck marked 47 plots done, with no `verify_error`.
Resync works against the real channel too. Its first run recovered counter 67 plus 7 unsynced messages from the evening before.

Next ideas, only if the user asks:
- Use `zone_id` in the search instead of local filtering.
- Handle cancellation messages, if the channel ever posts them.
- Run on a VPS.
- Desktop or sound notification on new plots.

## Run / test
```
python -m venv .venv && .venv\Scripts\pip install -r requirements.txt
.venv\Scripts\python -m tests.test_parser
.venv\Scripts\python -m tests.test_verify
.venv\Scripts\python -m tests.test_listener
.venv\Scripts\python -m tests.test_notify
.venv\Scripts\python -m tests.test_sources
.venv\Scripts\python -m tests.test_official
.venv\Scripts\python -m uvicorn tests.fake_dashboard:app --port 9900          # mock dashboard
.venv\Scripts\python -m tests.seed_fake_messages                             # fake channel messages
.venv\Scripts\python run.py                                                  # panel on :8800
```
Never commit `.env`, `telegram.session` or `data.sqlite3`. They hold credentials and live data.
