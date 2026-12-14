"""Source adapters and shared lifecycle and health reporting."""
import asyncio

from .. import db
from ..notify import notify
from .eltaiseer import _age


class TelegramSource:
    name = 'telegram'
    label = 'التليجرام'
    STALE_AFTER = 600

    def __init__(self, listener):
        self.listener = listener

    async def start(self) -> int:
        return await self.listener.start()

    async def stop(self):
        await self.listener.stop()

    def health(self) -> dict:
        return dict(running=self.listener.running, error=self.listener.error,
                    last_event_at=self.listener.last_message_at,
                    last_ok_at=self.listener.last_ok_at, detail=None)


class Sources:
    def __init__(self, items: list):
        self.items = items
        self.running = False
        self._errors = {}
        self._bad = set()
        self._all_bad = False
        self._lock = asyncio.Lock()

    def enabled(self, name) -> bool:
        return db.get_setting(f'source_off:{name}') != '1'

    def _item(self, name):
        for item in self.items:
            if item.name == name:
                return item
        raise KeyError(name)

    async def _start(self, item) -> int:
        try:
            added = await item.start()
        except Exception as exc:
            self._errors[item.name] = str(exc)
            raise
        self._errors.pop(item.name, None)
        return added

    async def start_all(self) -> dict:
        async with self._lock:
            self.running = True
            db.set_setting('listener_enabled', 1)
            result = dict(caught_up=0, errors={})
            for item in self.items:
                if self.enabled(item.name):
                    try:
                        result['caught_up'] += await self._start(item)
                    except Exception as exc:
                        result['errors'][item.name] = str(exc)
            return result

    async def stop_all(self):
        async with self._lock:
            self.running = False
            db.set_setting('listener_enabled', 0)
            self._errors.clear()  # a stopped source has nothing to report until it is started again
            # Attempt every stop even if one source's cleanup fails.
            errors = []
            for item in self.items:
                try:
                    await item.stop()
                except Exception as exc:
                    errors.append(exc)
            if errors:
                raise errors[0]

    async def set_enabled(self, name, on: bool):
        async with self._lock:
            item = self._item(name)
            db.set_setting(f'source_off:{name}', 0 if on else 1)
            if self.running:
                if on:
                    await self._start(item)
                else:
                    await item.stop()

    def states(self) -> list[dict]:
        states = []
        for item in self.items:
            health = item.health()
            if not health['last_event_at']:  # in memory only: after a restart, read it back from the rows
                last = db.q('SELECT MAX(posted_at) t FROM plots WHERE source=?', (item.name,))
                health = dict(health, last_event_at=last[0]['t'] if last else None)
            error = self._errors.get(item.name) or health['error']
            enabled = self.enabled(item.name)
            if not enabled:
                state = 'off'
            elif error or health['running'] and _age(health['last_ok_at']) > item.STALE_AFTER:
                state = 'bad'
            elif not health['running'] or health['detail']:
                state = 'warn'
            else:
                state = 'ok'
            states.append(dict(health, name=item.name, label=item.label, enabled=enabled,
                               state=state, error=error))
        return states

    def check_health(self):
        if not self.running:  # stopped on purpose: nothing to warn about
            self._bad, self._all_bad = set(), False
            return
        states = self.states()
        bad = {s['name'] for s in states if s['state'] == 'bad'}
        for state in states:
            if state['name'] in bad - self._bad:
                notify('source', f"فيه مشكلة في {state['label']}", state['error'] or '',
                       level='error', important=True, throttle=f"source:{state['name']}", every=600)
        enabled = [s for s in states if s['enabled']]
        all_bad = bool(enabled) and all(s['state'] == 'bad' for s in enabled)
        if all_bad and not self._all_bad:
            notify('source', 'كل المصادر واقفة', level='error', important=True,
                   throttle='source:all', every=600)
        self._bad, self._all_bad = bad, all_bad

    async def watch(self):
        while True:
            self.check_health()
            await asyncio.sleep(60)
