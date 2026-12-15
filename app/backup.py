"""Daily online SQLite backups and retention."""
import asyncio
import sqlite3
from datetime import datetime
from pathlib import Path

from . import db
from .notify import notify


def backup_now(dest_dir: Path | None = None) -> Path:
    dest_dir = dest_dir if dest_dir is not None else db.DB_PATH.parent / 'backups'
    dest_dir.mkdir(parents=True, exist_ok=True)
    path = dest_dir / f"data-{datetime.now(db.TZ).date().isoformat()}.sqlite3"
    with db._lock:
        src = sqlite3.connect(db.DB_PATH)
        try:
            dst = sqlite3.connect(path)
            try:
                src.backup(dst)
            finally:
                dst.close()
        finally:
            src.close()
    return path


def prune(dest_dir: Path, keep: int = 14) -> None:
    for path in sorted(dest_dir.glob('data-*.sqlite3'), reverse=True)[max(0, keep):]:
        path.unlink()


async def backup_loop():
    await asyncio.sleep(120)
    while True:
        try:
            dest_dir = db.DB_PATH.parent / 'backups'
            today = datetime.now(db.TZ).date().isoformat()
            if not (dest_dir / f'data-{today}.sqlite3').exists():
                path = await asyncio.to_thread(backup_now)
                await asyncio.to_thread(prune, dest_dir)
                db.prune_notifications(days=90)
                db.log('backup', detail=path.name)
        except Exception as e:
            notify('error', 'مقدرتش أعمل نسخة احتياطية', str(e)[:200],
                   level='error', important=True, throttle='backup')
        await asyncio.sleep(3600)
