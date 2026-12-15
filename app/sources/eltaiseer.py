"""Read-only official status feed and reservation events from eltaiseer."""
import asyncio
import math
import os
from collections import Counter, defaultdict
from datetime import datetime
from time import monotonic

import httpx

from .. import db
from ..notify import notify
from ..parser import normalize

POLL_EVERY = int(os.environ.get('ELTAISEER_EVERY') or 60)
FULL_EVERY = 1800
FULL_AFTER = 6 * 3600
STALE_AFTER = 300
MIN_SHARE = 0.9
_sectors = {}
_sectors_at = float('-inf')


class UnknownZone(Exception):
    """A delta names a zone we have no metadata for: only a full fetch brings it."""


def sector_from_zone(zone_sector: str) -> str:
    body = zone_sector.split(' - ', 1)[-1]
    return body.rsplit('-', 1)[0].strip()


def telegram_sectors() -> dict[tuple[str, str], str]:
    global _sectors, _sectors_at
    if monotonic() - _sectors_at >= 3600:
        counts = defaultdict(Counter)
        for row in db.q("SELECT city,block,sector FROM plots WHERE msg_id>0 AND sector IS NOT NULL"):
            if row['sector']:
                counts[(normalize(row['city']), normalize(row['block']))][row['sector']] += 1
        _sectors = {key: c.most_common(1)[0][0] for key, c in counts.items()}
        _sectors_at = monotonic()
    return _sectors


def to_plot(row: dict, zone: dict, sectors: dict) -> dict:
    return dict(city=zone['city'], block=row['square'], plot=row.get('plot_number', row.get('plot')),
                area=row['area'], sector=sectors.get((normalize(zone['city']), normalize(row['square'])))
                or sector_from_zone(zone['sector']),
                features=' | '.join(s for field, s in [('corner', '🔷 ناصية'), ('garden', '🌳 حديقة')]
                                    if (row[field] or 0) > 0) or None,
                down_payment=f"{round(row['down'] / 1000)}K $" if row['down'] else None,
                day_count=None, project_reserved=None, project_total=None, updated_at=None)


def _age(value):
    if not value:
        return float('inf')
    stamp = datetime.fromisoformat(value)
    if stamp.tzinfo is None:
        stamp = stamp.replace(tzinfo=db.TZ)
    return (datetime.now(db.TZ) - stamp).total_seconds()


class EltaiseerSource:
    name = 'eltaiseer'
    label = 'التيسير'
    STALE_AFTER = STALE_AFTER

    def __init__(self, on_new_plot, on_old_plot, client: httpx.AsyncClient | None = None, on_release=None):
        self.on_new_plot, self.on_old_plot = on_new_plot, on_old_plot
        self.on_release = on_release
        self.client = client
        self._owns_client = client is None
        self.base = (os.environ.get('ELTAISEER_URL') or 'https://eltaiseer.com/baitelwatan').rstrip('/')
        self.running = False
        self.error = self.last_event_at = self.last_ok_at = self.detail = None
        self._failures = 0
        self._task = None
        self._lock = asyncio.Lock()

    async def start(self) -> int:
        if self.running:
            return 0
        self.running = True
        added = await self.poll_once()
        self._task = asyncio.create_task(self._loop())
        return added

    async def stop(self):
        self.running = False
        if self._task:
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass
            self._task = None
        if self._owns_client and self.client:
            await self.client.aclose()
            self.client = None

    async def _loop(self):
        while self.running:
            await asyncio.sleep(STALE_AFTER if self._failures >= 3 else POLL_EVERY)
            await self.poll_once()

    async def _fetch(self, full: bool):
        if self.client is None:
            self.client = httpx.AsyncClient(timeout=30)
        params = {'public': 1} if full else {
            'since': db.get_setting('eltaiseer_server_time', ''),
            'since_event': db.get_setting('eltaiseer_since_event', '0')}
        response = await self.client.get(self.base + ('/api/plots' if full else '/api/delta'),
            params=params, headers={'User-Agent': 'Mozilla/5.0', 'Accept-Encoding': 'gzip'}, timeout=30)
        response.raise_for_status()
        try:
            data = response.json()
            if not isinstance(data, dict) or not isinstance(data.get('rows'), list):
                raise ValueError
            columns = data['columns']
            required = {'pid', 'zone_id', 'plot_number', 'square', 'area', 'corner', 'garden', 'down', 'status', 'status_since'}
            if not isinstance(columns, list) or not required.issubset(columns) or len(set(columns)) != len(columns):
                raise ValueError
            if full:
                zones = data['zones']
                if not isinstance(zones, dict) or len(data['rows']) < MIN_SHARE * len(db.official_rows()):
                    raise ValueError
                for key, zone in zones.items():
                    int(key)
                    if not all(isinstance(zone.get(k), str) and zone[k] for k in ('city', 'name', 'sector')):
                        raise ValueError
            else:
                zones = db.official_zones()  # delta zones contain counts, not metadata
            server_time = data.get('generated_at') if full else data['server_time']
            datetime.fromisoformat(server_time)
            rows, pids, skipped = [], set(), 0
            for values in data['rows']:
                if not isinstance(values, list) or len(values) != len(columns):
                    raise ValueError
                row = dict(zip(columns, values))
                # 116 السادات/بنى سويف rows carry no pid; zone + number is unique, so it keys them instead
                row['pid'] = str(row['pid']) if row['pid'] else f"z{row['zone_id']}:{row['plot_number']}"
                if str(row['zone_id']) not in zones:
                    if not full:
                        raise UnknownZone
                    raise ValueError
                try:  # one odd row is skipped; a mostly odd payload is rejected below
                    if row['pid'] in pids or row['status'] not in ('available', 'reserved'):
                        raise ValueError
                    datetime.strptime(row['status_since'], '%Y-%m-%d %H:%M:%S')
                    if not all(isinstance(row[k], str) and row[k] for k in ('square', 'plot_number')):
                        raise ValueError
                    for key in ('area', 'corner', 'garden', 'down'):
                        if key == 'area' and row[key] is None:
                            raise ValueError
                        if row[key] is not None:
                            row[key] = float(row[key])
                            if not math.isfinite(row[key]):
                                raise ValueError
                except (ValueError, TypeError):
                    skipped += 1
                    continue
                pids.add(row['pid'])
                rows.append(row)
            if skipped > max(10, 0.1 * len(data['rows'])):  # a few odd rows are skipped, many mean a broken payload
                raise ValueError
            events = data.get('events', [])
            event_id = max([int(db.get_setting('eltaiseer_since_event', 0))] + [int(e['id']) for e in events])
            sync = data.get('sync') or {}
            age = float(sync.get('max_age_s', 0))
            detail = f'بيانات التيسير متأخرة {int(age // 60)} دقيقة' if sync.get('healthy') is False or age > 1800 else None  # max_age_s is its slowest zone; 15 min is normal
            return rows, zones, server_time, event_id, detail
        except UnknownZone:
            raise
        except (ValueError, TypeError, KeyError, AttributeError, OverflowError):
            raise ValueError('بيانات التيسير ناقصة') from None

    async def _reservation(self, row, zones):
        plot = to_plot(row, zones[str(row['zone_id'])], telegram_sectors())
        posted = row['status_since'].replace(' ', 'T')
        raw = (f"🌐 التيسير\n🏙 {plot['city']}\n• المربع: {row['square']}\n• رقم القطعة: {plot['plot']}"
               f"\n• المساحة: {row['area']:g} م²\n🕒 اتحجزت: {row['status_since']}")
        pid, outcome = db.insert_event(self.name, f"{row['pid']}:{row['status_since']}", posted, plot, raw)
        if outcome == 'new' and pid:
            self.last_event_at = posted
            notify('new_plot', f"قطعة جديدة: {plot['city']} – رقم {plot['plot']}",
                   ' | '.join(filter(None, (plot['sector'], plot['block'],
                                           plot['area'] and f"{plot['area']:g} م²"))), plot_id=pid)
            old = posted[:10] < datetime.now(db.TZ).date().isoformat()
            callback = self.on_old_plot if old else self.on_new_plot
            if callback:
                await callback(pid)
        return outcome

    async def _apply(self, rows, zones):
        stored = db.official_rows()
        today = datetime.now(db.TZ).date().isoformat()
        added = 0
        released = []
        for row in rows:
            previous = stored.get(row['pid'])
            if row['status'] == 'reserved' and (
                previous and previous['status'] == 'available' or
                previous is None and row['status_since'][:10] == today):
                added += await self._reservation(row, zones) == 'new'
            elif previous and previous['status'] == 'reserved' and row['status'] == 'available':
                released.append(row)
                plot = to_plot(row, zones[str(row['zone_id'])], telegram_sectors())
                linked = db.q('SELECT id FROM plots WHERE ident=? ORDER BY id DESC LIMIT 1',
                              (db.ident(plot['city'], plot['block'], plot['plot']),))
                pid = linked[0]['id'] if linked else None
                title = f"حجز اتلغى رسمياً: {plot['city']} – رقم {plot['plot']}"
                notify('released', title, row['status_since'], level='warning', plot_id=pid, important=True)
                db.log('official_release', pid, f"{row['pid']}: {row['status_since']}")
        db.official_save(rows)
        if released and self.on_release:
            await self.on_release(released)
        return added

    async def poll_once(self) -> int:
        async with self._lock:
            try:
                full = (not db.official_rows() or _age(db.get_setting('eltaiseer_full_at')) > FULL_EVERY
                        or _age(db.get_setting('eltaiseer_server_time')) > FULL_AFTER)
                try:
                    rows, zones, server, event_id, detail = await self._fetch(full)
                except UnknownZone:
                    full = True
                    rows, zones, server, event_id, detail = await self._fetch(full)
                added = await self._apply(rows, zones)
                if full:
                    db.official_zones_save(zones)
                    db.set_setting('eltaiseer_full_at', db.now())
                db.set_setting('eltaiseer_server_time', server)
                db.set_setting('eltaiseer_since_event', event_id)
                self.last_ok_at, self.detail = db.now(), detail
                self.error, self._failures = None, 0
                return added
            except Exception as exc:
                self.error = str(exc) or type(exc).__name__
                self._failures += 1
                db.log('source_error', detail=f'{self.name}: {self.error}')
                return 0

    async def backfill_day(self, day: str) -> dict:
        datetime.strptime(day, '%Y-%m-%d')
        async with self._lock:
            rows, zones, *_ = await self._fetch(True)
            result = dict(added=0, confirmed=0, read=0)
            for row in rows:
                if row['status'] == 'reserved' and row['status_since'][:10] == day:
                    result['read'] += 1
                    outcome = await self._reservation(row, zones)
                    if outcome in ('new', 'confirmed'):
                        result['added' if outcome == 'new' else 'confirmed'] += 1
            return result

    async def current_snapshot(self, max_age: int = 600) -> tuple[list[dict], dict]:
        async with self._lock:
            if self.last_ok_at and _age(self.last_ok_at) < max_age:
                return [dict(r, plot_number=r['plot']) for r in db.official_rows().values()], db.official_zones()
            rows, zones, *_ = await self._fetch(True)
            return rows, zones

    def health(self) -> dict:
        return dict(running=self.running, error=self.error, last_event_at=self.last_event_at,
                    last_ok_at=self.last_ok_at, detail=self.detail)
