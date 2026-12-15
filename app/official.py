"""Compare the official snapshot with madinty; fixes always recheck both sides."""
import asyncio
import json
from collections import defaultdict

from . import dashboard, db
from .notify import notify
from .parser import normalize
from .sources.eltaiseer import EltaiseerSource, telegram_sectors, to_plot

OFFICIAL_EVERY = 3600
_lock = asyncio.Lock()


def last_result() -> dict | None:
    raw = db.get_setting('official_check')
    return json.loads(raw) if raw else None


def _save(result):
    db.set_setting('official_check', json.dumps(result, ensure_ascii=False))


def backed(pair) -> dict | None:
    """A reservation one of our sources reported after the official site's last change of that plot.

    The official site lags (2026-12-15: 454B and 506B booked that day on Telegram and Rabie, still
    'available' officially since 09-21), so such a release is not a real difference."""
    since = (pair.get('status_since') or '').replace(' ', 'T')
    rows = db.q("SELECT posted_at, COALESCE(NULLIF(sources, ''), source) AS sources FROM plots "
                "WHERE dashboard_id = ? AND status = 'done' AND posted_at > ? ORDER BY posted_at DESC LIMIT 1",
                (str(pair['dashboard_id']), since))
    return rows[0] if rows else None


def view(result: dict | None) -> dict | None:
    """The stored result with each release marked as `backed` (computed fresh, never stored)."""
    if not result or 'release' not in result:
        return result
    return {**result, 'release': [{**p, 'backed': backed(p)} for p in result['release']]}


def summary() -> dict | None:
    result = last_result()
    if result is None:
        return None
    return dict(checked_at=result['checked_at'], reserve=len(result['reserve']),
                release=sum(1 for p in result['release'] if not backed(p)), unmatched=result['unmatched'])


def alias_suggestions(unmatched: list[tuple[dict, list[dict]]]) -> list[dict]:
    groups = defaultdict(list)
    for plot, pool in unmatched:
        groups[(plot['city'], plot['sector'])].append((plot, pool))
    out = []
    for (city, sector), group in groups.items():
        regions = []
        for plot, pool in group:
            fits = [c for c in pool if c.get('area') and plot.get('area')
                    and abs(c['area'] - plot['area']) < 1]
            if len(fits) == 1:
                regions.append(fits[0]['region'])
        if len(regions) >= max(10, .8 * len(group)) and len(set(regions)) == 1:
            out.append(dict(city=city, sector=sector, region=regions[0], plots=len(regions)))
    return out


def _index_key(city, number):
    split = dashboard._split_plot(number)
    return normalize(city), split[0] if split else normalize(number)


async def run_check(source: EltaiseerSource) -> dict:
    async with _lock:
        rows, zones = await source.current_snapshot()
        index = defaultdict(list)
        for candidate in await dashboard.all_plots():
            index[_index_key(candidate['city'], candidate['plot'])].append(candidate)
        sectors = telegram_sectors()
        result = dict(checked_at=db.now(), official=len(rows), matched=0, unmatched=0,
                      unmatched_examples=[], reserve=[], release=[], aliases=[])
        unmatched = []
        for row in rows:
            plot = to_plot(row, zones[str(row['zone_id'])], sectors)
            candidates = index.get(_index_key(plot['city'], plot['plot']), [])
            pool, pair = _match_pair(row, plot, candidates)
            if pair is None:
                result['unmatched'] += 1
                if len(result['unmatched_examples']) < 200:
                    result['unmatched_examples'].append({k: plot[k] for k in ('city', 'sector', 'block', 'plot', 'area')})
                if pool:
                    unmatched.append((plot, pool))
                continue
            result['matched'] += 1
            action = _action(pair)
            if action:
                result[action].append(pair)
        result['aliases'] = alias_suggestions(unmatched)
        _save(result)
        _notify_result(result)
        return result


def _match_pair(row, plot, candidates):
    pool, confident = dashboard.match(plot, candidates, db.get_region_alias(plot['city'], plot['sector']))
    # The official feed cannot identify an individual madinty sub-plot.
    if not confident or len(pool) != 1 or pool[0]['plot'].count('-') >= 2:
        return pool, None
    c = pool[0]
    return pool, dict(dashboard_id=c['id'], plot=c['plot'], city=c['city'],
                      region=c['region'], area=c['area'], madinty_status=c['status'],
                      official_plot=str(row['pid']), square=row['square'],
                      official_status=row['status'], status_since=row['status_since'])


def _action(pair):
    return ('reserve' if pair['official_status'] == 'reserved' and pair['madinty_status'] == 'available' else
            'release' if pair['official_status'] == 'available' and pair['madinty_status'] == 'reserved' else None)


def _notify_result(result):
    pairs = {f"{action}:{p['dashboard_id']}:{p['official_plot']}": p
             for action in ('reserve', 'release') for p in result[action]
             if action == 'reserve' or not backed(p)}
    new = db.new_today('official_notified', result['checked_at'][:10], pairs)
    if new:
        notify('official', f"مدينتي مختلفة عن الموقع الرسمي في {len(new)} قطعة",
               '\n'.join(f"{pairs[k]['city']} – رقم {pairs[k]['plot']}" for k in sorted(new)[:10]),
               level='warning', important=True)


async def check_rows(source, rows) -> list[dict]:
    """Read-only targeted checks of official cancellations."""
    async with _lock:
        zones, sectors = db.official_zones(), telegram_sectors()
        result = last_result() or dict(checked_at=db.now(), official=len(db.official_rows()), matched=0,
                                      unmatched=0, unmatched_examples=[], reserve=[], release=[], aliases=[])
        added = []
        for row in rows:
            zone = zones.get(str(row['zone_id']))  # a brand-new zone is saved after this poll; the hourly check covers it
            if row['status'] != 'available' or zone is None:
                continue
            plot = to_plot(row, zone, sectors)
            key = _index_key(plot['city'], plot['plot'])
            candidates = [c for c in await dashboard.search_in_city(plot['plot'], plot['city'])
                          if _index_key(c['city'], c['plot']) == key]
            _, pair = _match_pair(row, plot, candidates)
            if pair and _action(pair) == 'release':
                for action in ('reserve', 'release'):
                    result[action] = [p for p in result[action] if p['official_plot'] != pair['official_plot']]
                result['release'].append(pair)
                added.append(pair)
        if added:  # checked_at stays the full check's time ("آخر فحص" on the compare page)
            _save(result)
            _notify_result(result)
        return added


async def fix(source, dashboard_id: str, action: str) -> dict:
    if action not in ('reserve', 'release'):
        raise ValueError('Unsupported fix action')
    async with _lock:
        result = last_result()
        pair = next((p for p in (result or {}).get(action, []) if p['dashboard_id'] == dashboard_id), None)
        if pair is None:
            raise LookupError('مبقاش فيه اختلاف')
        if action == 'release' and backed(pair):
            raise LookupError('القطعة دي اتحجزت بعد آخر تغيير في الموقع الرسمي، الرسمي هو اللي متأخر')
        rows, _ = await source.current_snapshot(max_age=120)
        row = next((r for r in rows if str(r['pid']) == pair['official_plot']), None)
        current = await dashboard.get_plot(dashboard_id)
        target, previous = ('reserved', 'available') if action == 'reserve' else ('available', 'reserved')
        if row is None or current is None or row['status'] != target or current['status'] != previous:
            raise LookupError('مبقاش فيه اختلاف')
        updated = await dashboard.set_status(dashboard_id, target)
        db.log('official_fix', detail=f"{action} -> dashboard #{dashboard_id}, official #{pair['official_plot']}")
        result[action].remove(pair)
        _save(result)
        return updated
