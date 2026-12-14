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


def summary() -> dict | None:
    result = last_result()
    if result is None:
        return None
    return dict(checked_at=result['checked_at'], reserve=len(result['reserve']),
                release=len(result['release']), unmatched=result['unmatched'])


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
            pool, confident = dashboard.match(plot, candidates, db.get_region_alias(plot['city'], plot['sector']))
            # السادات الحى المتميز: madinty splits a number into sub-plots (36-1-1, 36-1-2) that the official
            # feed shows as one row with one status, so that status can't be pinned on either of them
            subplot = len(pool) == 1 and pool[0]['plot'].count('-') >= 2
            if not confident or len(pool) != 1 or subplot:
                result['unmatched'] += 1
                if len(result['unmatched_examples']) < 200:
                    result['unmatched_examples'].append({k: plot[k] for k in ('city', 'sector', 'block', 'plot', 'area')})
                if pool:
                    unmatched.append((plot, pool))
                continue
            result['matched'] += 1
            c = pool[0]
            action = ('reserve' if row['status'] == 'reserved' and c['status'] == 'available' else
                      'release' if row['status'] == 'available' and c['status'] == 'reserved' else None)
            if action:
                result[action].append(dict(dashboard_id=c['id'], plot=c['plot'], city=c['city'],
                                           region=c['region'], area=c['area'], madinty_status=c['status'],
                                           official_plot=str(row['pid']), square=row['square'],
                                           official_status=row['status'], status_since=row['status_since']))
        result['aliases'] = alias_suggestions(unmatched)
        _save(result)
        pairs = {f"{action}:{p['dashboard_id']}:{p['official_plot']}": p
                 for action in ('reserve', 'release') for p in result[action]}
        new = db.new_today('official_notified', result['checked_at'][:10], pairs)
        if new:
            notify('official', f"مدينتي مختلفة عن الموقع الرسمي في {len(new)} قطعة",
                   '\n'.join(f"{pairs[k]['city']} – رقم {pairs[k]['plot']}" for k in sorted(new)[:10]),
                   level='warning', important=True)
        return result


async def fix(source, dashboard_id: str, action: str) -> dict:
    if action not in ('reserve', 'release'):
        raise ValueError('Unsupported fix action')
    async with _lock:
        result = last_result()
        pair = next((p for p in (result or {}).get(action, []) if p['dashboard_id'] == dashboard_id), None)
        if pair is None:
            raise LookupError('مبقاش فيه اختلاف')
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
