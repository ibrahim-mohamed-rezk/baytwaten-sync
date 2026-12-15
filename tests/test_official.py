"""Official comparison against an in-process dashboard; no network or real database."""
import asyncio
import inspect
import os
import tempfile
import time
from pathlib import Path
from unittest.mock import AsyncMock, patch

from app.console import utf8_console

utf8_console()
os.environ.update(SYNC_DB_PATH=str(Path(tempfile.mkdtemp()) / 'official.sqlite3'),
                  DASHBOARD_BASE_URL='http://fake', DASHBOARD_LOGIN_PATH='/login', DASHBOARD_LOCALE='ar',
                  DASHBOARD_EMAIL='any', DASHBOARD_PASSWORD='pw', DASHBOARD_COOKIE='', DASHBOARD_UPDATE_METHOD='POST')
import httpx
from app import dashboard, db, official, main
from tests import fake_dashboard as fake

db.set_setting('win_notify', 0)


class Stub:
    def __init__(self):
        self.rows, self.zones, self.ages = [], {}, []
        for pid, status in [('9414', 'reserved'), ('7002', 'available')]:
            p = fake.PLOTS[pid]
            self.zones[pid] = dict(city=p['city'], sector=f"phase - {p['region']}-{p['city']}")
            self.rows.append(dict(pid=pid, zone_id=pid, plot_number=p['plot'], square=p['region'],
                                  area=p['area'], corner=0, garden=0, down=0, status=status,
                                  status_since='2026-12-14 10:00:00'))

    async def current_snapshot(self, max_age=600):
        self.ages.append(max_age)
        return self.rows, self.zones

    def set_status(self, pid, status):
        next(r for r in self.rows if r['pid'] == pid)['status'] = status


stub = Stub()


def plot(city, sector, number, area):
    return dict(city=city, sector=sector, block='', plot=number, area=area)


def mad(number, region, area):
    return dict(plot=number, region=region, area=area)


async def test_check_finds_both_directions():
    res = await official.run_check(stub)
    assert [p['dashboard_id'] for p in res['reserve']] == ['9414']
    assert [p['dashboard_id'] for p in res['release']] == ['7002']
    assert official.summary()['reserve'] == 1 and fake.POSTS == []
    await official.run_check(stub)
    assert len(db.q("SELECT * FROM notifications WHERE kind='official'")) == 1


async def test_release_backed_by_a_later_source_row():
    # 454B / 506B (2026-12-15): booked on Telegram and Rabie, still 'available' officially since 09-21.
    p = fake.PLOTS['7002']
    r = dict(city=p['city'], sector='', block='b', plot=p['plot'], area=p['area'], features='', down_payment=None,
             day_count=None, project_reserved=None, project_total=None)
    old, _ = db.insert_event('telegram', 'backed-old', '2026-12-13T09:00:00', r, 'raw')
    db.update_plot(old, status='done', dashboard_id='7002')
    view = official.view(official.last_result())
    assert view['release'][0]['backed'] is None and official.summary()['release'] == 1  # older than the official change
    new, _ = db.insert_event('rabie', 'backed-new', '2026-12-14T12:00:00', dict(r, block='c'), 'raw')
    db.update_plot(new, status='done', dashboard_id='7002')
    backed = official.view(official.last_result())['release'][0]['backed']
    assert backed['posted_at'] == '2026-12-14T12:00:00' and backed['sources'] == 'rabie'
    assert official.summary()['release'] == 0
    assert 'backed' not in official.last_result()['release'][0]  # never stored
    try:
        await official.fix(stub, '7002', 'release')
        raise AssertionError('must refuse a backed release')
    except LookupError:
        pass
    assert '7002' not in fake.POSTS
    db.update_plot(new, status='rejected')
    db.update_plot(old, status='rejected')


async def test_fix_rechecks_fresh():
    await official.fix(stub, '9414', 'reserve')
    assert fake.POSTS == ['9414'] and stub.ages[-1] == 120
    assert official.summary()['reserve'] == 0
    stub.set_status('7002', 'reserved')
    try:
        await official.fix(stub, '7002', 'release')
        raise AssertionError('must refuse')
    except LookupError:
        pass
    assert fake.POSTS == ['9414']
    stub.set_status('7002', 'available')
    fake.PLOTS['7002']['status'] = 'available'
    try:
        await official.fix(stub, '7002', 'release')
        raise AssertionError('must refuse stale madinty')
    except LookupError:
        pass
    fake.PLOTS['7002']['status'] = 'reserved'
    await official.fix(stub, '7002', 'release')
    assert fake.PLOTS['7002']['status'] == 'available'
    assert official.summary()['release'] == 0
    assert len(db.q("SELECT * FROM log WHERE action='official_fix'")) == 2


def test_alias_suggestions():
    grp = [(plot('سوهاج الجديدة', 'التوسعات الجنوبية - الحى الثامن', str(n), 500),
            [mad(str(n), 'التوسعات الجنوبية - الحى الثامن ب', 500)]) for n in range(12)]
    assert official.alias_suggestions(grp) == [dict(city='سوهاج الجديدة', sector='التوسعات الجنوبية - الحى الثامن',
                                                   region='التوسعات الجنوبية - الحى الثامن ب', plots=12)]
    assert official.alias_suggestions(grp[:9]) == []
    grp[0] = (grp[0][0], [mad('0', 'منطقة تانية', 500)])
    assert official.alias_suggestions(grp) == []


async def test_all_plots_reads_zones_and_pages():
    with patch.object(dashboard, 'PER_PAGE', 1):
        rows = await dashboard.all_plots()
    assert {r['id'] for r in rows} == {i for i, p in fake.PLOTS.items() if p.get('zone')}
    assert len(rows) == len({r['id'] for r in rows})


async def test_endpoints_guard_and_confirmation():
    entered, finish = asyncio.Event(), asyncio.Event()

    async def slow(source):
        assert source is main.eltaiseer
        entered.set()
        await finish.wait()
        return {'ok': True}

    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=main.app), base_url='http://panel') as client:
        with patch.object(official, 'run_check', slow):
            task = asyncio.create_task(client.post('/api/official/check'))
            await entered.wait()
            try:
                assert (await client.post('/api/official/check')).status_code == 409
            finally:
                finish.set()
                assert (await task).status_code == 200
        posts = list(fake.POSTS)
        assert (await client.post('/api/official/fix?dashboard_id=7002&action=release')).status_code == 400
        assert (await client.post('/api/official/fix?dashboard_id=7002&action=invalid')).status_code == 400
        assert fake.POSTS == posts
        assert (await client.get('/api/official')).json() == official.view(official.last_result())
        assert main.state()['official'] == official.summary()


async def test_matching_uses_sectors_aliases_and_small_pools():
    source = Stub()
    source.rows = []
    source.zones = {'1': dict(city='Test City', sector='phase - wrong-city')}
    candidates = []
    for n in range(212):
        source.rows.append(dict(pid=str(n), zone_id=1, plot_number=str(n), square='block', area=500,
                                corner=0, garden=0, down=0, status='reserved', status_since=db.now()))
        candidates.append(dict(id=str(n), city='test city', plot=f'{n}A', area=500,
                               region='different region', status='available'))
    db.set_region_alias('Test City', 'Telegram sector', 'different region')
    from app.parser import normalize
    sectors = {(normalize('Test City'), normalize('block')): 'Telegram sector'}
    with patch.object(dashboard, 'all_plots', AsyncMock(return_value=candidates)) as read, \
            patch.object(official, 'telegram_sectors', return_value=sectors), \
            patch.object(dashboard, 'search', AsyncMock(side_effect=AssertionError('per-row search'))), \
            patch.object(dashboard, 'match', wraps=dashboard.match) as match:
        res = await official.run_check(source)
        assert res['matched'] == 212 and res['unmatched'] == 0
        read.assert_awaited_once()
        assert all(len(call.args[1]) == 1 for call in match.call_args_list)
        assert all(call.args[0]['sector'] == 'Telegram sector' for call in match.call_args_list)
    # One uncertain candidate must remain unmatched; empty pools count too.
    candidates[0]['area'] = 800
    candidates.append(dict(candidates[1], id='duplicate'))
    with patch.object(dashboard, 'all_plots', AsyncMock(return_value=candidates)), \
            patch.object(official, 'telegram_sectors', return_value={}):
        res = await official.run_check(source)
    assert res['matched'] == 0 and res['unmatched'] == 212
    assert len(res['unmatched_examples']) == 200
    assert set(res['unmatched_examples'][0]) == {'city', 'sector', 'block', 'plot', 'area'}
    assert res['reserve'] == res['release'] == []
    assert res['aliases'] == [dict(city='Test City', sector='wrong', region='different region', plots=210)]


async def test_check_at_live_scale():
    source = Stub()
    source.zones = {'1': dict(city='Scale City', sector='phase - region-city')}
    template = dict(zone_id=1, square='region', area=500, corner=0, garden=0, down=0,
                    status='available', status_since=db.now())
    source.rows = [dict(template, pid=str(n), plot_number=str(n)) for n in range(15558)]
    candidates = [dict(id=str(n), city='Scale City', plot=str(n), area=500, region='region', status='available')
                  for n in range(34000)]
    original = dashboard.match
    examined = 0

    def bounded_match(plot, pool, alias):
        nonlocal examined
        assert len(pool) == 1
        examined += len(pool)
        return original(plot, pool, alias)

    with patch.object(dashboard, 'all_plots', AsyncMock(return_value=candidates)) as read, \
            patch.object(dashboard, 'match', bounded_match), \
            patch.object(dashboard, 'search', AsyncMock(side_effect=AssertionError('per-row search'))):
        started = time.process_time()
        res = await official.run_check(source)
        elapsed = time.process_time() - started
    assert res['matched'] == examined == 15558 and res['unmatched'] == 0
    assert elapsed < 30, elapsed
    read.assert_awaited_once()
    print(f'✓ live-scale CPU: {elapsed:.2f}s (15,558 official / 34,000 madinty)')


async def test_fix_all_only_reserves_and_learns_alias():
    pairs = dict(checked_at=db.now(), official=2, matched=2, unmatched=0,
                 reserve=[dict(dashboard_id='9414')], release=[dict(dashboard_id='7002')], aliases=[])
    db.set_setting('official_check', main.json.dumps(pairs))
    with patch.object(official, 'fix', AsyncMock(return_value={})) as fix, patch.object(main, 'JOB_DELAY', 0):
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=main.app), base_url='http://panel') as client:
            r = await client.post('/api/official/fix-all')
            assert r.json() == {'fixed': 1, 'skipped': 0, 'errors': {}}
            fix.assert_awaited_once_with(main.eltaiseer, '9414', 'reserve')
            r = await client.post('/api/official/alias', params=dict(city='city', sector='sector', region='region'))
            assert r.status_code == 200 and db.get_region_alias('city', 'sector') == 'region'


async def test_subplots_are_never_listed():
    """السادات الحى المتميز: official '36' is one row for madinty 36-1-1 and 36-1-2; its status fits neither."""
    class Sub(Stub):
        def __init__(self):
            self.ages = []
            self.zones = {'1': dict(city='السادات', sector='المرحلة الحادية عشر - الحى المتميز - السادات')}
            self.rows = [dict(pid='z1:36', zone_id='1', plot_number='36', square='المجاورة 1- منطقة c', area=660.2,
                              corner=0, garden=0, down=0, status='available', status_since='2026-11-09 18:37:20')]
    madinty = [dict(id='17331', plot='36-1-1', city='السادات', region='الحى المتميز', neighborhood='المجاورة 1',
                    area=629.0, status='reserved'),
               dict(id='17332', plot='36-1-2', city='السادات', region='الحى المتميز', neighborhood='المجاورة 1',
                    area=660.2, status='reserved')]
    with patch.object(dashboard, 'all_plots', AsyncMock(return_value=madinty)):
        res = await official.run_check(Sub())
    assert res['release'] == [] and res['reserve'] == [] and res['unmatched'] == 1


async def test_check_rows_releases_only_and_replaces():
    source = Stub()
    db.official_zones_save({k: dict(z, name='test') for k, z in source.zones.items()})
    db.x("DELETE FROM settings WHERE key='official_check'")
    candidate = dict(fake.PLOTS['7002'], id='7002', status='reserved')
    row = source.rows[1]
    posts = list(fake.POSTS)
    with patch.object(dashboard, 'search_in_city', AsyncMock(return_value=[candidate])) as search:
        pairs = await official.check_rows(source, [row])
        assert len(pairs) == 1 and pairs[0]['official_plot'] == '7002'
        assert pairs[0]['madinty_status'] == 'reserved' and pairs[0]['official_status'] == 'available'
        search.assert_awaited_once_with(row['plot_number'], fake.PLOTS['7002']['city'])
        row['status_since'] = '2026-12-15 15:00:00'
        again = await official.check_rows(source, [row])
        assert len(again) == 1 and len(official.last_result()['release']) == 1
        assert official.last_result()['release'][0]['status_since'] == row['status_since']
        assert await official.check_rows(source, [source.rows[0]]) == []
        assert search.await_count == 2
    db.x("DELETE FROM settings WHERE key='official_check'")
    with patch.object(dashboard, 'search_in_city', AsyncMock(return_value=[dict(candidate, status='available')])):
        assert await official.check_rows(source, [row]) == []
        assert official.last_result() is None  # nothing to add: nothing saved
    # Same number in another city, ambiguity, uncertain areas and sub-plots never produce a release.
    for pool in ([dict(candidate, city='another city')], [candidate, dict(candidate, id='other')],
                 [dict(candidate, area=99999)], [dict(candidate, plot='38-1-1')]):
        with patch.object(dashboard, 'search_in_city', AsyncMock(return_value=pool)):
            assert await official.check_rows(source, [row]) == []
    assert fake.POSTS == posts


async def test_zone_concurrency_and_retries():
    active = peak = 0
    attempts = {}

    async def read(q, zone_id):
        nonlocal active, peak
        attempts[zone_id] = attempts.get(zone_id, 0) + 1
        active += 1
        peak = max(peak, active)
        try:
            await asyncio.sleep(0)
            if zone_id == '0' and attempts[zone_id] < 3:
                raise httpx.ConnectError('fake failure')
            return [dict(id=zone_id), dict(id='shared')]
        finally:
            active -= 1

    sleep = asyncio.sleep

    async def tick(_):
        await sleep(0)

    with patch.object(dashboard, 'zones', AsyncMock(return_value=[dict(id=str(n)) for n in range(7)])), \
         patch.object(dashboard, '_all_pages', read), patch.object(dashboard.asyncio, 'sleep', tick):
        rows = await dashboard.all_plots()
    assert peak == dashboard.ZONE_CONCURRENCY == 3 and attempts['0'] == 3
    assert {r['id'] for r in rows} == {'shared', *(str(n) for n in range(7))}
    assert len(rows) == 8


async def run():
    dashboard._client = httpx.AsyncClient(transport=httpx.ASGITransport(app=fake.app),
                                         base_url='http://fake', follow_redirects=True)
    dashboard._csrf = dashboard._zones = None
    try:
        for name, fn in list(globals().items()):
            if name.startswith('test_'):
                result = fn()
                if inspect.isawaitable(result):
                    await result
                print('✓', name)
    finally:
        await dashboard._client.aclose()


if __name__ == '__main__':
    asyncio.run(run())
