# Multi-source reservations: design

Date: 2026-12-14. Status: waiting for the user's approval.

## Why
The Telegram channel is the only input. When it went down for about two days (Thursday/Friday, 2026-12-10/11),
reservations stopped reaching the panel and the team entered them in madinty by hand from another site. The user wants
several sources feeding the panel at once, so that one source going down stops nothing, and wants madinty to end up
exactly right ("even a mixed-up plot gets fixed").

## Goals
- Every enabled source feeds the same plots table and the same approve/verify flow. One source down changes nothing
  as long as another source is up.
- The panel shows each source's health and lets the user turn each one on or off.
- One reservation is one row, whichever and however many sources report it.
- madinty is checked against the official status and every mismatch is surfaced, so it can be fixed.

## Non-goals
- No changes to the madinty backend or dashboard pages (unchanged hard constraint).
- No booking or reservation on the official/NUCA site itself. We only read.

## Anti-goals (a failure even if it "works")
- A plot reserved in madinty twice, or on the wrong A/B twin, because two sources disagreed.
- A flood of thousands of "new" rows on a source's first run.
- Auto mode reserving on anything less certain than it does today.

## Sources
| Source | How we read it | What it gives |
|---|---|---|
| `telegram` (existing) | Telethon, unchanged | one message per reservation, with the daily counter |
| `eltaiseer` | `GET https://eltaiseer.com/baitelwatan/api/plots?public=1`, public, ~3 MB, refreshed by them about once a minute (`/api/sync/status`) | all ~15,558 phase-11 plots: zone, square (= Telegram's المربع), number, area, corner/garden, status, `status_since` |
| `rabie` (baytwaten4all.online) | needs a login (account in `.env`); still to explore once the user has logged in | probably the same data the channel posts |
| a third site | the user will send the link | to explore |

## Approaches
1. **All sources run together, deduped (chosen by the user).** Every enabled source runs all the time. Events are
   normalized into the parser's plot dict and inserted through one path that dedupes across sources. No switch-over
   delay, and the sources double-check each other.
2. **One active source, the others on standby.** Fail over when the active source goes silent. Simpler, but loses
   reservations during the detection window, and "silent" is hard to tell apart from "a quiet hour".
3. **Official snapshot only, dropping Telegram.** The most accurate, but it puts everything on one third-party site:
   the same single point of failure as today.

## Design
- **One event shape.** Each source yields `{source, ref, posted_at, city, sector, block, plot, area, features, ...}`,
  the same fields `parse_reservation()` returns plus where it came from. `plots` gains `source`, `source_ref` and
  `sources` (every source that reported it). Telegram rows keep `msg_id`; other sources get a negative or NULL
  `msg_id`. The builder picks whichever keeps the existing UNIQUE dedupe simplest.
- **Cross-source dedupe.** Identity is `city | block | plot` (normalized); the sector wording differs between sources.
  A new event whose identity matches a row from the last N days that isn't rejected or duplicate is not a new row:
  it adds its source to `sources` and is logged `confirmed_by`. If two sources disagree on area or block, that goes
  to review.
- **eltaiseer poller.** Fetches every `ELTAISEER_EVERY` (60 s) and keeps the last status per `pid` in a table.
  `available -> reserved` is a reservation event (`posted_at = status_since`). `reserved -> available` is a release:
  an important notification, never an automatic change in madinty (it may be a cancellation, or the official site
  flickering). The first run only stores a baseline. After downtime, the diff against the stored snapshot recovers
  everything that changed meanwhile. An event whose `status_since` is before today (Cairo) follows the existing
  `old=True` rule: verify only, never reserved, even in auto mode.
- **Source health.** Every source records `last_ok`, `last_event`, `last_error` and enabled/disabled in settings.
  The header shows a pill per source, and an important notification fires when a source has failed or been silent
  for too long (eltaiseer: its own `/api/sync/status` says `healthy`). The listener's ▶/⏸ becomes start/stop for all
  enabled sources, with a per-source on/off in a new "المصادر" section.
- **Official check of madinty.** A read-only job, and a section on the compare page, matches every madinty plot to the
  eltaiseer snapshot with `dashboard.match()` and lists status mismatches: officially reserved but available in
  madinty, and the reverse. It sends a notification for new ones. Fixing stays a button per row, or "fix all" for the
  safe direction (reserve). Setting a plot back to available always asks first.
- **Matching coverage.** Today only 8,831 of 15,558 official plots match madinty with certainty. The 6,727 that don't
  are mostly a single candidate whose region wording differs. Raising that coverage, through region aliases learned
  from confident pairs and city-specific rules like `BLOCK_CODES`, is part of this work, because both the eltaiseer
  source and the official check depend on it.

## Decided by the user
- Approach 1: all sources at once.
- The user has an account on Rabie's site and is fine with it being stored (in `.env`, like the madinty account).

## Left to the builder (my calls, open to correction)
- The dedupe window N (proposal: 30 days) and how `msg_id` is kept for non-Telegram rows.
- eltaiseer's poll interval and backoff (proposal: 60 s, then back off to 5 min after errors).
- Whether `status_since` is Cairo time or UTC. Check it against madinty's `reserved_at` and Telegram's "وقت الحجز"
  before using it for `posted_at` or day boundaries.
- Rabie's site and the third site: their adapters are designed once they have been explored.
