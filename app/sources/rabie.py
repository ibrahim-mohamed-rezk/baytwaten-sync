"""Read-only reservation snapshots from Rabie's authenticated site."""
import asyncio
import math
import os
from datetime import datetime
from time import monotonic

import httpx

from .. import db
from ..notify import notify

POLL_EVERY = int(os.environ.get('RABIE_EVERY') or 180)
STALE_AFTER = 900
BASE = 'https://api.baytwaten4all.online'
MISSING_CREDENTIALS = 'اكتب RABIE_USER و RABIE_PASSWORD في .env'
BAD_LOGIN = 'م. ربيع رفض اسم المستخدم أو الباسورد؛ راجع RABIE_USER و RABIE_PASSWORD في .env'
FETCH_ERROR = 'مقدرتش أقرأ بيانات م. ربيع؛ راجع بيانات الدخول أو جرّب تاني'


def to_plot(item: dict) -> dict:
    return dict(city=item['cityName'].strip(), sector=item['sectorName'].strip(),
                block=item['square'], plot=item['plotNumber'], area=item['area'],
                features=' | '.join(label for field, label in [('corner', '🔷 ناصية'),
                                                               ('gardenView', '🌳 حديقة')]
                                    if (item[field] or 0) > 0) or None,
                down_payment=f"{round(item['downPayment'] / 1000)}K $" if item['downPayment'] else None,
                day_count=None, project_reserved=None, project_total=None, updated_at=None)


class RabieSource:
    name = 'rabie'
    label = 'م. ربيع'
    STALE_AFTER = STALE_AFTER

    def __init__(self, on_new_plot, on_old_plot, client: httpx.AsyncClient | None = None):
        self.on_new_plot, self.on_old_plot = on_new_plot, on_old_plot
        self.client = client
        self._owns_client = client is None
        self.running = False
        self.error = self.last_event_at = self.last_ok_at = self.detail = None
        self._failures = 0
        self._task = None
        self._lock = asyncio.Lock()
        self._access_token = self._refresh_token = None
        self._expires_at = 0

    def _credentials(self):
        user, password = os.environ.get('RABIE_USER'), os.environ.get('RABIE_PASSWORD')
        if not user or not password:
            raise RuntimeError(MISSING_CREDENTIALS)
        return user, password

    async def start(self) -> int:
        if self.running:
            return 0
        self._credentials()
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
        self._access_token = self._refresh_token = None
        self._expires_at = 0
        if self._owns_client and self.client:
            await self.client.aclose()
            self.client = None

    async def _loop(self):
        while self.running:
            await asyncio.sleep(STALE_AFTER if self._failures >= 3 else POLL_EVERY)
            await self.poll_once()

    async def _token(self, refresh=False):
        form = dict(client_id='NucaApp_App')
        if refresh:
            form.update(grant_type='refresh_token', refresh_token=self._refresh_token)
        else:
            user, password = self._credentials()
            form.update(grant_type='password', username=user, password=password,
                        scope='offline_access NucaApp')
        response = await self.client.post(BASE + '/connect/token', data=form,
                                          timeout=30, follow_redirects=False)
        if not refresh and response.status_code in (400, 401):  # invalid_grant: wrong user or password
            raise PermissionError(BAD_LOGIN)
        response.raise_for_status()
        data = response.json()
        access = data['access_token']
        renewed = data.get('refresh_token') or (self._refresh_token if refresh else None)
        lifetime = float(data['expires_in'])
        if not isinstance(access, str) or not access or not isinstance(renewed, str) or not renewed:
            raise ValueError
        if not math.isfinite(lifetime) or lifetime <= 0:
            raise ValueError
        self._access_token, self._refresh_token = access, renewed
        self._expires_at = monotonic() + lifetime - min(60, lifetime / 10)

    async def _authorize(self):
        if self._access_token and monotonic() < self._expires_at:
            return
        if self._refresh_token:
            try:
                await self._token(refresh=True)
                return
            except Exception:
                pass  # Never expose auth responses or exception text.
        await self._token()

    async def _fetch(self):
        """Validate every page before any snapshot or reservation is changed."""
        try:
            if self.client is None:
                self.client = httpx.AsyncClient(timeout=30)
            rows, keys, skipped, skip, total = [], set(), 0, 0, None
            while total is None or skip < total:
                await self._authorize()
                params = dict(onlyStarred='false', featuresMatchMode='any', skipCount=skip, maxResultCount=1000)
                response = await self.client.get(BASE + '/api/app/land-plot', params=params,
                    headers={'Authorization': f'Bearer {self._access_token}'}, timeout=30, follow_redirects=False)
                if response.status_code == 401:
                    await self._token()
                    response = await self.client.get(BASE + '/api/app/land-plot', params=params,
                        headers={'Authorization': f'Bearer {self._access_token}'}, timeout=30, follow_redirects=False)
                response.raise_for_status()
                data = response.json()
                count, items = data['totalCount'], data['items']
                if type(count) is not int or count <= 0 or not isinstance(items, list) or not items:
                    raise ValueError
                if (total is not None and count != total) or skip + len(items) > count:
                    raise ValueError
                total = count
                for item in items:
                    try:
                        item = dict(item)
                        external = item['externalPlotId']
                        key = external if external else 'u:' + item['id']
                        if not isinstance(key, str) or not key.strip() or key in keys:
                            raise ValueError
                        if type(item['isBooked']) is not bool:
                            raise ValueError
                        for field in ('cityName', 'sectorName', 'square', 'plotNumber'):
                            if not isinstance(item[field], str) or not item[field].strip():
                                raise ValueError
                        for field in ('area', 'corner', 'gardenView', 'downPayment'):
                            if item[field] is None and field != 'area':
                                continue
                            item[field] = float(item[field])
                            if not math.isfinite(item[field]):
                                raise ValueError
                        booking_date = item['bookingDate']
                        if item['isBooked']:
                            datetime.strptime(booking_date[:19], '%Y-%m-%dT%H:%M:%S')
                        elif booking_date is not None and not isinstance(booking_date, str):
                            raise ValueError
                        item['key'] = key
                    except (ValueError, TypeError, KeyError, OverflowError):
                        skipped += 1
                        continue
                    keys.add(key)
                    rows.append(item)
                # Advance by the actual response size, including skipped odd items.
                skip += len(items)
            stored = db.q('SELECT COUNT(*) n FROM rabie_plots')[0]['n']
            if not rows or skipped > max(10, 0.1 * total) or len(rows) < 0.9 * stored:
                raise ValueError
            return rows
        except PermissionError:
            raise RuntimeError(BAD_LOGIN) from None
        except Exception:
            raise RuntimeError(FETCH_ERROR) from None

    async def _reservation(self, item):
        plot = to_plot(item)
        posted = item['bookingDate'][:19]
        raw = (f"🛰 م. ربيع\n🏙 {plot['city']}\n• المربع: {plot['block']}\n• رقم القطعة: {plot['plot']}"
               f"\n• المساحة: {plot['area']:g} م²\n🕒 اتحجزت: {posted}")
        pid, outcome = db.insert_event(self.name, f"{item['key']}:{posted}", posted, plot, raw)
        if outcome == 'new' and pid:
            self.last_event_at = posted
            notify('new_plot', f"قطعة جديدة: {plot['city']} – رقم {plot['plot']}",
                   ' | '.join(filter(None, (plot['sector'], plot['block'],
                                           plot['area'] and f"{plot['area']:g} م²"))), plot_id=pid)
            callback = self.on_old_plot if posted[:10] < datetime.now(db.TZ).date().isoformat() else self.on_new_plot
            if callback:
                await callback(pid)
        return outcome

    async def _apply(self, rows):
        stored = {row['key']: row for row in db.q('SELECT * FROM rabie_plots')}
        today = datetime.now(db.TZ).date().isoformat()
        added = 0
        for item in rows:
            previous = stored.get(item['key'])
            if item['isBooked'] and (previous and not previous['booked'] or
                                    previous is None and item['bookingDate'][:10] == today):
                added += await self._reservation(item) == 'new'
            elif previous and previous['booked'] and not item['isBooked']:
                plot = to_plot(item)
                linked = db.q('SELECT id FROM plots WHERE ident=? ORDER BY id DESC LIMIT 1',
                              (db.ident(plot['city'], plot['block'], plot['plot']),))
                pid = linked[0]['id'] if linked else None
                notify('released', f"حجز اتلغى (م. ربيع): {plot['city']} – رقم {plot['plot']}",
                       level='warning', plot_id=pid, important=True)
                db.log('official_release', pid, f"rabie {item['key']}: {db.now()}")
        db.rabie_save(rows)
        return added

    async def poll_once(self) -> int:
        async with self._lock:
            try:
                rows = await self._fetch()
                added = await self._apply(rows)
                self.last_ok_at, self.detail = db.now(), None
                self.error, self._failures = None, 0
                return added
            except Exception:
                self.error = FETCH_ERROR
                self._failures += 1
                db.log('source_error', detail=f'{self.name}: {self.error}')
                return 0

    async def backfill_day(self, day: str) -> dict:
        datetime.strptime(day, '%Y-%m-%d')
        async with self._lock:
            rows = await self._fetch()
            result = dict(added=0, confirmed=0, read=0)
            for item in rows:
                if item['isBooked'] and item['bookingDate'][:10] == day:
                    result['read'] += 1
                    outcome = await self._reservation(item)
                    if outcome in ('new', 'confirmed'):
                        result['added' if outcome == 'new' else 'confirmed'] += 1
            return result

    def health(self) -> dict:
        return dict(running=self.running, error=self.error, last_event_at=self.last_event_at,
                    last_ok_at=self.last_ok_at, detail=self.detail)
