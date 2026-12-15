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


from datetime import datetime, timedelta
import httpx
import logging
from app import dashboard
from app.sources import eltaiseer as el

logging.getLogger('httpx').setLevel(logging.WARNING)

COLS = 'zone_id plot_number square area base_ppm corner garden sea ppm total down status status_since last_seen first_seen pid'.split()
ZONES = {'3795': dict(zone_id=3795, city='أكتوبر الجديدة', name='منطقة عمرانى 2 - الحى الثانى',
                      sector='المرحلة الحادية عشر - منطقة عمرانى 2 جنوب طريق الواحات - أكتوبر الجديدة')}
today = datetime.now(db.TZ).date().isoformat()
yesterday = (datetime.now(db.TZ).date() - timedelta(days=1)).isoformat()


def orow(zone_id, plot, area, status, since, pid, corner=0, garden=0, down=18750.0):
    return [zone_id, plot, ZONES[str(zone_id)]['name'], area, 150, corner, garden, 0, 150,
            area * 150, down, status, since, since, since, pid]


class FakeEltaiseer:
    def __init__(self):
        self.rows = [orow(3795, str(900 + i), 500., status, since, str(i)) for i, (status, since) in enumerate([
            ('reserved', f'{today} 10:00:00'), ('reserved', f'{yesterday} 10:00:00'),
            ('reserved', '2026-12-01 10:00:00'), ('available', f'{today} 09:00:00'),
            ('available', f'{today} 09:00:00')])]
        self.zones, self.mode, self.changed = ZONES, 'ok', []
        self.server_time = db.now().replace('T', ' ')
        self.calls = {'/api/plots': 0, '/api/delta': 0}
        self.requests = []

    def change(self, pid, status, since):
        row = next(r for r in self.rows if r[-1] == pid)
        row[11:13] = [status, since]
        self.changed.append(row)

    def handler(self, request):
        path = request.url.path.removeprefix('/baitelwatan')
        assert request.method == 'GET' and request.headers['user-agent'] == 'Mozilla/5.0'
        self.calls[path] += 1
        self.requests.append(request)
        if self.mode == 'html':
            return httpx.Response(200, text='<html>maintenance</html>')
        if self.mode == 'empty':
            return httpx.Response(200, json={})
        delta = path == '/api/delta'
        rows = self.changed[:] if delta else self.rows
        self.changed.clear()
        return httpx.Response(200, json=dict(rows=rows, columns=COLS, zones={} if delta else self.zones,
            generated_at=self.server_time, server_time=self.server_time,
            events=[{'id': 812}] if delta else [], sync={'healthy': True, 'max_age_s': 10}))


fake = FakeEltaiseer()
calls = {'new': [], 'old': []}


async def new_callback(pid):
    calls['new'].append(pid)


async def old_callback(pid):
    calls['old'].append(pid)


src = el.EltaiseerSource(new_callback, old_callback,
    client=httpx.AsyncClient(transport=httpx.MockTransport(fake.handler)))


def to_plot_of(pid):
    return el.to_plot(dict(zip(COLS, next(r for r in fake.rows if r[-1] == pid))), ZONES['3795'], {})


def row_id_of(pid):
    return db.q("SELECT plot_id FROM source_refs WHERE source='eltaiseer' AND ref LIKE ?", (pid + ':%',))[0]['plot_id']


def test_sector_from_zone():
    for zone, expected in [
        ('الاسكان المتميز - التوسعات الجنوبية الشرقية- أسيوط الجديدة', 'الاسكان المتميز - التوسعات الجنوبية الشرقية'),
        ('منطقة الحزام الاخضر حوض 21-22 - السادس من اكتوبر', 'منطقة الحزام الاخضر حوض 21-22'),
        ('الحى 24 -منطقة TJ- العبور الجديدة', 'الحى 24 -منطقة TJ'),
        ('مركز المال و الاعمال (فيلات)- العاشر من رمضان', 'مركز المال و الاعمال (فيلات)')]:
        assert el.sector_from_zone('المرحلة الحادية عشر - ' + zone) == expected


def test_to_plot_matches_madinty_like_telegram():
    row = dict(zip(COLS, orow(3795, '565', 500., 'reserved', '2026-12-11 11:35:02', '79766', corner=8, down=19750)))
    p = el.to_plot(row, ZONES['3795'], {})
    assert (p['sector'], p['block'], p['features'], p['down_payment']) == (
        'منطقة عمرانى 2 جنوب طريق الواحات', 'منطقة عمرانى 2 - الحى الثانى', '🔷 ناصية', '20K $')
    mad = [dict(id=pid, plot='565' + letter, city='اكتوبر الجديدة',
                region='منطقة عمرانى 2 جنوب طريق الواحات - الحي الثاني', neighborhood='المجاورة ' + letter,
                area=500., status='reserved') for pid, letter in [('18641', 'A'), ('19278', 'B')]]
    pool, sure = dashboard.match(p, mad)
    assert [r['id'] for r in pool] == ['18641'] and sure


async def test_first_run_baseline_only_today():
    try:
        assert await src.start() == 1
        assert len(db.official_rows()) == 5 and calls == {'new': [row_id_of('0')], 'old': []}
    finally:
        await src.stop()


async def test_delta_reservation_and_release():
    before = one(row_id_of('0'))['status']
    fake.change('3', 'reserved', f'{today} 12:59:12')
    fake.change('0', 'available', f'{today} 13:00:00')
    released = []

    async def on_release(rows):
        assert db.official_rows()['0']['status'] == 'available'
        released.extend(rows)

    src.on_release = on_release
    try:
        assert await src.poll_once() == 1 and fake.calls['/api/delta'] == 1
        assert [r['pid'] for r in released] == ['0']
        assert released[0]['status'] == 'available'
        await src.poll_once()
        assert len(released) == 1
    finally:
        src.on_release = None
    assert db.q("SELECT 1 FROM notifications WHERE kind='released' AND important=1")
    assert one(row_id_of('0'))['status'] == before
    assert db.get_setting('eltaiseer_since_event') == '812'


async def test_old_event_is_verify_only():
    fake.change('4', 'reserved', f'{yesterday} 23:50:00')
    await src.poll_once()
    assert calls['old'] == [row_id_of('4')] and row_id_of('4') not in calls['new']


async def test_bad_payload_changes_nothing():
    before = db.official_rows()
    for bad in ('html', 'empty'):
        fake.mode = bad
        db.set_setting('eltaiseer_full_at', '')
        assert await src.poll_once() == 0
        assert db.official_rows() == before and src.health()['error']
    fake.mode = 'ok'
    saved = fake.rows
    fake.rows = saved[:1]
    assert await src.poll_once() == 0 and db.official_rows() == before
    fake.rows = saved
    await src.poll_once()
    assert src.health()['error'] is None


async def test_long_gap_uses_full_snapshot():
    db.set_setting('eltaiseer_server_time', '2026-12-01 00:00:00')
    fake.change('1', 'available', f'{today} 07:00:00')
    await src.poll_once()
    db.set_setting('eltaiseer_server_time', '2026-12-01 00:00:00')
    fake.change('1', 'reserved', f'{today} 08:00:00')
    assert await src.poll_once() == 1 and fake.calls['/api/plots'] >= 2


async def test_backfill_day_and_telegram_confirm():
    assert db.insert_plot(5001, f'{today}T08:01:00', to_plot_of('1'), 'k', 'msg') is None
    assert one(row_id_of('1'))['sources'] == 'eltaiseer,telegram'
    fake.rows.extend(orow(3795, str(990 + i), 500., 'reserved', '2026-12-10 10:00:00', str(90 + i)) for i in range(2))
    res = await src.backfill_day('2026-12-10')
    assert res == {'read': 2, 'added': 2, 'confirmed': 0}
    assert all(row_id_of(str(90 + i)) in calls['old'] for i in range(2))
    assert (await src.backfill_day('2026-12-10'))['added'] == 0


async def test_current_snapshot_does_not_apply_events():
    before = db.official_rows()
    fake.change('2', 'available', f'{today} 14:00:00')
    rows, zones = await src.current_snapshot(max_age=0)
    assert next(r for r in rows if r['pid'] == '2')['status'] == 'available'
    assert zones == ZONES and db.official_rows() == before
    await src.client.aclose()


async def test_delta_validation_and_stale_health():
    before = db.official_rows()
    settings = {key: db.get_setting(key) for key in (
        'eltaiseer_server_time', 'eltaiseer_since_event', 'eltaiseer_full_at')}
    valid = dict(rows=[orow(3795, '902', 500., 'available', f'{today} 14:00:00', '2')],
                 columns=COLS, server_time=db.now().replace('T', ' '),
                 events=[{'id': 999}], zones={'3795': {'counts': 100}},
                 sync={'healthy': False, 'max_age_s': 1200})
    payload = {}

    def handler(request):
        assert request.method == 'GET' and request.url.path.endswith('/api/delta')
        return httpx.Response(200, json=payload)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        source = el.EltaiseerSource(new_callback, old_callback, client)
        missing_area = [orow(3795, str(990 + i), 500., 'reserved', f'{today} 14:00:00', str(990 + i)) for i in range(11)]
        for r in missing_area:
            r[3] = None
        for bad in ({}, dict(valid, server_time=None), dict(valid, rows=valid['rows'] + [[1]]),
                    dict(valid, rows=valid['rows'] + missing_area)):  # many odd rows: the payload is broken
            payload = bad
            assert await source.poll_once() == 0 and source.health()['error'] == 'بيانات التيسير ناقصة'
            assert db.official_rows() == before
            assert all(db.get_setting(k) == v for k, v in settings.items())
        assert source._failures == 4
        payload = valid
        assert await source.poll_once() == 0
        assert source.health()['detail'] == 'بيانات التيسير متأخرة 20 دقيقة'
        assert source.health()['error'] is None and source._failures == 0
        rows, zones = await source.current_snapshot()
        assert len(rows) == len(before) and zones == ZONES


def test_telegram_sector_preference():
    r = ev('أكتوبر الجديدة', ZONES['3795']['name'], '8888', 500., 'قطاع من التليجرام')
    db.insert_plot(6001, f'{today}T10:00:00', r, 'k', 'msg')
    el._sectors_at = float('-inf')
    sectors = el.telegram_sectors()
    assert el.to_plot(dict(zip(COLS, fake.rows[0])), ZONES['3795'], sectors)['sector'] == 'قطاع من التليجرام'


async def test_new_zone_pidless_and_odd_rows():
    """Real payload: 116 rows have no pid; a delta can name a zone the last full fetch didn't have."""
    fake.zones = dict(ZONES, **{'4808': dict(zone_id=4808, city='السادات', name='شمال الحى العاشر',
                                              sector='المرحلة الحادية عشر - شمال الحى العاشر - السادات')})
    ZONES.update(fake.zones)
    row = orow(4808, '107', 483., 'reserved', f'{today} 14:22:19', None)
    odd = orow(4808, '108', 483., 'hold', f'{today} 14:22:19', '99')
    fake.rows += [row, odd]
    fake.changed += [row, odd]
    plots_before = fake.calls['/api/plots']
    async with httpx.AsyncClient(transport=httpx.MockTransport(fake.handler)) as client:
        source = el.EltaiseerSource(new_callback, old_callback, client)
        assert await source.poll_once() == 1 and source.health()['error'] is None
    assert fake.calls['/api/plots'] == plots_before + 1                      # unknown zone -> full fetch
    assert 'z4808:107' in db.official_rows() and '99' not in db.official_rows()
    assert one(row_id_of('z4808:107'))['city'] == 'السادات'


from unittest.mock import AsyncMock, patch
from app.sources import Sources, TelegramSource
from app.listener import Listener


class FakeSource:
    STALE_AFTER = 300

    def __init__(self, name, broken=False):
        self.name = self.label = name
        self.broken = broken
        self.running = False
        self.error = self.detail = None
        self.last_ok_at = db.now()

    async def start(self):
        if self.broken:
            raise RuntimeError('down')
        self.running = True
        return 2

    async def stop(self):
        self.running = False

    def health(self):
        return dict(running=self.running, error=self.error, last_event_at=None,
                    last_ok_at=self.last_ok_at, detail=self.detail)


good, broken = FakeSource('good'), FakeSource('broken', broken=True)
s = Sources([good, broken])


async def test_registry_start_stop_enable():
    res = await s.start_all()
    assert res == {'caught_up': 2, 'errors': {'broken': 'down'}}
    assert s.running and good.running and db.get_setting('listener_enabled') == '1'
    st = {x['name']: x for x in s.states()}
    assert (st['good']['state'], st['broken']['state'], st['broken']['error']) == ('ok', 'bad', 'down')
    await s.set_enabled('good', False)
    assert not good.running and db.get_setting('source_off:good') == '1' and s.states()[0]['state'] == 'off'
    await s.stop_all()
    await s.set_enabled('good', True)
    assert not good.running and not s.running and db.get_setting('listener_enabled') == '0'


async def test_check_health_notifies_once():
    # The preceding test re-enabled good; disable it to exercise all-enabled-sources failing.
    await s.set_enabled('good', False)
    s.check_health()                                      # stopped on purpose: no warning
    assert not db.q("SELECT 1 FROM notifications WHERE kind='source'")
    await s.start_all()                                   # broken fails again, good stays off
    s.check_health()
    s.check_health()
    assert len(db.q("SELECT * FROM notifications WHERE kind='source' AND important=1 AND title LIKE '%broken%'")) == 1
    assert len(db.q("SELECT 1 FROM notifications WHERE title='كل المصادر واقفة'")) == 1


async def test_registry_health_and_retry():
    a, b = FakeSource('fresh'), FakeSource('stale')
    registry = Sources([a, b])
    await registry.start_all()
    a.detail = 'delayed'
    b.last_ok_at = (datetime.now(db.TZ) - timedelta(seconds=301)).replace(tzinfo=None).isoformat()
    assert [x['state'] for x in registry.states()] == ['warn', 'bad']
    b.last_ok_at = None
    assert registry.states()[1]['state'] == 'bad'
    b.last_ok_at = datetime.now(db.TZ).isoformat()
    a.detail = None
    assert [x['state'] for x in registry.states()] == ['ok', 'ok']
    await registry.set_enabled('fresh', False)
    await registry.set_enabled('fresh', True)
    assert a.running
    await registry.stop_all()
    assert [x['state'] for x in registry.states()] == ['warn', 'warn']
    broken.broken = False
    await s.start_all()
    assert s.states()[1]['state'] == 'ok'
    await s.stop_all()


async def test_telegram_adapter_and_listener_health():
    listener = Listener()
    adapter = TelegramSource(listener)
    assert (adapter.name, adapter.label, adapter.STALE_AFTER) == ('telegram', 'التليجرام', 600)
    client = AsyncMock()
    client.add_event_handler = lambda *args: None
    client.remove_event_handler = lambda *args: None
    listener.client = client
    db.set_setting('listener_enabled', 1)
    with patch.object(listener, '_ensure_connected', AsyncMock()), patch.object(listener, 'catch_up', AsyncMock(return_value=3)):
        assert await adapter.start() == 3
    assert adapter.health() == dict(running=True, error=None, last_event_at=None,
                                    last_ok_at=listener.last_ok_at, detail=None)
    assert listener.last_ok_at
    await adapter.stop()
    assert db.get_setting('listener_enabled') == '1' and not listener.running
    listener.last_ok_at = None
    listener.error = 'down'
    client.iter_messages = lambda *args, **kwargs: empty_messages()
    with patch.object(listener, '_ensure_connected', AsyncMock()):
        assert await listener.resync() == 0
    assert listener.last_ok_at and listener.error is None
    await listener.shutdown()


async def empty_messages():
    for msg in ():
        yield msg


async def test_sources_api():
    a, b = FakeSource('api-good'), FakeSource('api-broken', broken=True)
    registry = Sources([a, b])
    backfill = AsyncMock(return_value={'read': 2, 'added': 1, 'confirmed': 1})
    with patch.object(main, 'sources', registry), patch.object(main.eltaiseer, 'backfill_day', backfill):
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=main.app), base_url='http://test') as client:
            res = await client.post('/api/listener/start')
            assert res.status_code == 200 and res.json()['errors'] == {'api-broken': 'down'}
            assert (await client.get('/api/sources')).json() == {'running': True, 'items': registry.states()}
            state = (await client.get('/api/state')).json()
            assert state['sources'] == registry.states() and state['sources_running']
            assert state['listener'] == dict(running=main.listener.running, error=main.listener.error,
                                             last_message_at=main.listener.last_message_at)
            assert (await client.post('/api/sources/api-good/off')).status_code == 200
            res = await client.post('/api/listener/start')
            assert res.status_code == 400 and 'down' in res.json()['detail']
            assert (await client.post('/api/sources/missing/on')).status_code == 404
            assert (await client.post('/api/sources/api-good/nope')).status_code == 404
            assert (await client.post('/api/sources/eltaiseer/backfill?day=2026-02-30')).status_code == 404
            assert (await client.post('/api/sources/eltaiseer/backfill?day=20261210')).status_code == 404
            backfill.assert_not_awaited()
            res = await client.post('/api/sources/eltaiseer/backfill?day=2026-12-10')
            assert res.status_code == 200 and res.json()['added'] == 1
            backfill.assert_awaited_once_with('2026-12-10')
            assert (await client.post('/api/listener/stop')).status_code == 200
            await registry.set_enabled('api-broken', False)
            assert (await client.post('/api/listener/start')).status_code == 200  # no enabled sources
            await registry.stop_all()


async def test_resync_loop_failure_and_recovery():
    from app import listener as module

    listener = Listener()
    listener.client = AsyncMock()
    listener.client.iter_messages = lambda *args, **kwargs: empty_messages()
    ticks = 0

    async def tick(_):
        nonlocal ticks
        ticks += 1
        if ticks == 2:
            assert listener.error == 'offline' and listener.last_ok_at is None
        if ticks == 3:
            assert listener.error is None and listener.last_ok_at
            raise asyncio.CancelledError

    with patch.object(module, 'RESYNC_EVERY', 0), patch.object(module.asyncio, 'sleep', tick), \
         patch.object(module.log, 'exception'), \
         patch.object(listener, '_ensure_connected', AsyncMock(side_effect=[RuntimeError('offline'), None])):
        try:
            await listener._resync_loop()
        except asyncio.CancelledError:
            pass
    assert ticks == 3


async def test_listener_failed_start_can_retry():
    listener = Listener()
    listener.client = AsyncMock()
    listener.client.add_event_handler = lambda *args: None
    listener.client.remove_event_handler = lambda *args: None
    db.set_setting('listener_enabled', 0)
    with patch.object(listener, '_ensure_connected', AsyncMock()), \
         patch.object(listener, 'catch_up', AsyncMock(side_effect=[RuntimeError('offline'), 0])):
        try:
            await listener.start()
            raise AssertionError('must fail')
        except RuntimeError:
            pass
        assert not listener.running and listener.error == 'offline' and listener.last_ok_at is None
        assert await listener.start() == 0
        assert listener.running and listener.error is None and listener.last_ok_at
    await listener.stop()
    assert db.get_setting('listener_enabled') == '0'


async def test_lifespan_source_start_errors_and_cleanup():
    registry = Sources([FakeSource('boot-good'), FakeSource('boot-broken', broken=True)])
    watched = asyncio.Event()

    async def idle():
        await asyncio.Event().wait()

    async def watch():
        watched.set()
        await idle()

    db.set_setting('listener_enabled', 1)
    with patch.object(main, 'sources', registry), patch.object(registry, 'watch', watch), \
         patch.object(main, 'worker', idle), patch.object(main, 'recheck_loop', idle), \
         patch.object(main, 'compare_loop', idle), patch.object(main.logging, 'error'), \
         patch.object(main.eltaiseer, 'stop', AsyncMock()) as close_source, \
         patch.object(main.rabie, 'stop', AsyncMock()) as close_rabie, \
         patch.object(main.listener, 'shutdown', AsyncMock()) as close_listener:
        async with main.lifespan(main.app):
            await watched.wait()
            assert registry.running and registry.items[0].running
            assert db.q("SELECT 1 FROM notifications WHERE title='مقدرتش أبدأ boot-broken' AND important=1")
        close_source.assert_awaited_once()
        close_rabie.assert_awaited_once()
        close_listener.assert_awaited_once()
    assert db.get_setting('listener_enabled') == '1'


class FakeRabie:
    def __init__(self):
        self.items = [self.item('r0', True, today), self.item('r1', True, yesterday),
                      self.item('r2'), self.item('r3'), self.item('r4')]
        self.passwords = self.refreshes = 0
        self.token = None
        self.cap = 2
        self.skips = []
        self.mode = 'ok'
        self.fail_refresh = self.unauthorized = False

    @staticmethod
    def item(key, booked=False, day=None):
        return dict(externalPlotId=key, id='uuid-' + key, cityName=' بدر', sectorName='قطاع ربيع ',
                    square='مربع ربيع', plotNumber=key, area=500, corner=1, gardenView=1,
                    downPayment=18750, isBooked=booked,
                    bookingDate=f'{day}T10:00:00.6328681' if day else None, zoneName='zone')

    def handler(self, request):
        from urllib.parse import parse_qs
        assert request.url.host == 'api.baytwaten4all.online'
        if request.url.path == '/connect/token':
            assert request.method == 'POST'
            form = parse_qs(request.content.decode())
            assert form['client_id'] == ['NucaApp_App']
            if form['grant_type'] == ['password']:
                self.passwords += 1
                assert form['username'] == ['rabie-test'] and form['password'] == ['secret-rabie-password']
                assert form['scope'] == ['offline_access NucaApp']
            else:
                assert form['grant_type'] == ['refresh_token'] and form['refresh_token'] == ['secret-refresh']
                self.refreshes += 1
                if self.fail_refresh:
                    return httpx.Response(400, text='secret-rabie-password secret-refresh')
            self.token = f'secret-access-{self.passwords}-{self.refreshes}'
            return httpx.Response(200, json=dict(access_token=self.token, refresh_token='secret-refresh', expires_in=3600))
        assert request.method == 'GET' and request.url.path == '/api/app/land-plot'
        if self.unauthorized:
            self.unauthorized = False
            return httpx.Response(401)
        if request.headers.get('authorization') != f'Bearer {self.token}':
            return httpx.Response(302, headers={'location': '/login'}, text='<html>login</html>')
        if self.mode == 'exception':
            raise RuntimeError('secret-rabie-password secret-refresh ' + self.token)
        if self.mode == 'html':
            return httpx.Response(200, text='<html>secret-rabie-password</html>')
        if self.mode == 'empty':
            return httpx.Response(200, json={})
        params = request.url.params
        assert params['onlyStarred'] == 'false' and params['featuresMatchMode'] == 'any'
        assert params['maxResultCount'] == '1000'
        skip = int(params['skipCount'])
        self.skips.append(skip)
        return httpx.Response(200, json=dict(totalCount=len(self.items), items=self.items[skip:skip + self.cap]))


async def test_rabie_events_paging_and_backfill():
    from app.sources.rabie import RabieSource, to_plot
    fake = FakeRabie()
    new, old = [], []

    async def on_new(pid):
        new.append(pid)

    async def on_old(pid):
        old.append(pid)

    with patch.dict(os.environ, RABIE_USER='rabie-test', RABIE_PASSWORD='secret-rabie-password'):
        async with httpx.AsyncClient(transport=httpx.MockTransport(fake.handler)) as client:
            source = RabieSource(on_new, on_old, client)
            assert await source.start() == 1
            await source.stop()
            assert fake.skips == [0, 2, 4] and len(new) == 1 and not old
            assert len(db.q('SELECT * FROM rabie_plots')) == 5
            row = one(new[0])
            assert row['city'] == 'بدر' and row['sector'] == 'قطاع ربيع'
            assert row['block'] == 'مربع ربيع' and row['features'] == '🔷 ناصية | 🌳 حديقة'
            assert row['down_payment'] == '19K $' and row['posted_at'] == f'{today}T10:00:00'
            assert row['raw'].startswith('🛰 م. ربيع')
            assert await source.poll_once() == 0 and len(new) == 1
            fake.items[2].update(isBooked=True, bookingDate=f'{today}T11:00:00.1234567')
            existing, _ = db.insert_event('eltaiseer', 'rabie-confirm', f'{today}T11:00:00',
                                          to_plot(fake.items[2]), 'official')
            assert await source.poll_once() == 0
            assert one(existing)['sources'] == 'eltaiseer,rabie' and len(new) == 1
            assert len(db.q("SELECT * FROM source_refs WHERE source='rabie' AND ref=?",
                            (f'r2:{today}T11:00:00',))) == 1
            fake.items[3].update(isBooked=True, bookingDate=f'{today}T12:00:00')
            assert await source.poll_once() == 1 and len(new) == 2
            count = len(db.q('SELECT * FROM plots'))
            fake.items[3].update(isBooked=False, bookingDate=None)
            assert await source.poll_once() == 0 and len(db.q('SELECT * FROM plots')) == count
            assert db.q("SELECT * FROM notifications WHERE kind='released' AND important=1 AND title LIKE 'حجز اتلغى (م. ربيع):%'")
            assert db.q("SELECT * FROM log WHERE action='official_release' AND detail LIKE 'rabie%'")
            fake.items[4].update(isBooked=True, bookingDate=f'{yesterday}T13:00:00')
            assert await source.poll_once() == 1 and len(old) == 1
            assert await source.backfill_day(yesterday) == dict(read=2, added=1, confirmed=0)
            assert len(old) == 2
            assert await source.backfill_day(yesterday) == dict(read=2, added=0, confirmed=0)


async def test_rabie_auth_validation_and_secrets():
    from app.sources.rabie import RabieSource
    fake = FakeRabie()
    with patch.dict(os.environ, RABIE_USER='rabie-test', RABIE_PASSWORD='secret-rabie-password'):
        async with httpx.AsyncClient(transport=httpx.MockTransport(fake.handler)) as client:
            source = RabieSource(None, None, client)
            await source.poll_once()
            assert fake.passwords == 1
            with patch('app.sources.rabie.monotonic', return_value=source._expires_at + 1):
                await source.poll_once()
                assert fake.refreshes == 1 and fake.passwords == 1
            with patch('app.sources.rabie.monotonic', return_value=source._expires_at + 1):
                fake.fail_refresh = True
                await source.poll_once()
                assert fake.refreshes == 2 and fake.passwords == 2
            fake.unauthorized = True
            await source.poll_once()
            assert fake.passwords == 3 and source.health()['error'] is None
            before = db.q('SELECT * FROM rabie_plots ORDER BY key')
            refs = db.q('SELECT * FROM source_refs')
            for mode in ('html', 'empty', 'exception'):
                fake.mode = mode
                assert await source.poll_once() == 0 and source.health()['error']
                assert db.q('SELECT * FROM rabie_plots ORDER BY key') == before
                assert db.q('SELECT * FROM source_refs') == refs
                public = str(source.health()) + str(db.q('SELECT * FROM log')) + str(db.q('SELECT * FROM notifications'))
                assert all(secret not in public for secret in ('secret-rabie-password', 'secret-refresh', fake.token))
            fake.mode = 'ok'
            saved = fake.items
            for items in ([], saved[:1], saved + [dict(saved[0], externalPlotId=f'bad{i}', area=None) for i in range(11)]):
                fake.items = items
                assert await source.poll_once() == 0 and source.health()['error']
                assert db.q('SELECT * FROM rabie_plots ORDER BY key') == before
            fake.items = saved + [dict(saved[0], externalPlotId='odd', isBooked='false')]
            await source.poll_once()
            assert source.health()['error'] is None
            assert not db.q("SELECT * FROM rabie_plots WHERE key='odd'")
            fake.items = saved + [dict(fake.item('fallback'), externalPlotId=None)]
            await source.poll_once()
            assert db.q("SELECT * FROM rabie_plots WHERE key='u:uuid-fallback'")
            await source.stop()
    for user, password in (('', 'pw'), ('user', ''), ('', '')):
        with patch.dict(os.environ, RABIE_USER=user, RABIE_PASSWORD=password):
            source = RabieSource(None, None)
            try:
                await source.start()
                raise AssertionError('missing credentials must fail')
            except RuntimeError as exc:
                assert str(exc) == 'اكتب RABIE_USER و RABIE_PASSWORD في .env'
            assert not source.running


async def test_rabie_api():
    with patch.object(main.rabie, 'backfill_day', AsyncMock(return_value=dict(read=1, added=1, confirmed=0))) as backfill:
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=main.app), base_url='http://test') as client:
            for day in ('2026-02-30', '20261210'):
                assert (await client.post('/api/sources/rabie/backfill', params={'day': day})).status_code == 404
            backfill.assert_not_awaited()
            response = await client.post('/api/sources/rabie/backfill?day=2026-12-10')
            assert response.status_code == 200 and response.json()['added'] == 1
            backfill.assert_awaited_once_with('2026-12-10')


async def test_rabie_rejects_broken_later_page():
    from app.sources.rabie import RabieSource
    fake = FakeRabie()
    fake.items[0].update(isBooked=False, bookingDate=None)
    before = db.q('SELECT * FROM rabie_plots ORDER BY key')
    refs = db.q('SELECT * FROM source_refs')
    notices = db.q('SELECT * FROM notifications')

    def handler(request):
        if request.url.params.get('skipCount') == '2':
            return httpx.Response(200, text='<html>broken second page</html>')
        return fake.handler(request)

    with patch.dict(os.environ, RABIE_USER='rabie-test', RABIE_PASSWORD='secret-rabie-password'):
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            source = RabieSource(None, None, client)
            assert await source.poll_once() == 0 and source.health()['error']
            assert db.q('SELECT * FROM rabie_plots ORDER BY key') == before
            assert db.q('SELECT * FROM source_refs') == refs
            assert db.q('SELECT * FROM notifications') == notices
            try:
                await source.backfill_day(today)
                raise AssertionError('broken backfill must fail')
            except RuntimeError as exc:
                assert 'secret' not in str(exc)


async def test_failed_source_is_retried():
    """At Windows sign-in the network may not be up yet: a source that failed to start is started again later."""
    flaky, fine, off = FakeSource('retry-flaky', broken=True), FakeSource('retry-fine'), FakeSource('retry-off', broken=True)
    registry = Sources([flaky, fine, off])
    db.set_setting('source_off:retry-off', 1)
    await registry.start_all()
    assert not flaky.running and fine.running and registry.states()[0]['state'] == 'bad'
    assert await registry.retry_failed() == ['retry-flaky']  # still down: tried, stays bad
    flaky.broken = False
    assert await registry.retry_failed() == ['retry-flaky'] and flaky.running
    assert registry.states()[0]['state'] == 'ok' and not off.running
    assert await registry.retry_failed() == []  # nothing down any more
    await registry.stop_all()
    flaky.running, flaky.broken = False, True
    assert await registry.retry_failed() == []  # stopped on purpose: never restarted
    db.set_setting('source_off:retry-off', 0)


async def run():
    for name, fn in list(globals().items()):
        if name.startswith("test_"):
            result = fn()
            if inspect.isawaitable(result):
                await result
            print("✓", name)


if __name__ == "__main__":
    asyncio.run(run())
