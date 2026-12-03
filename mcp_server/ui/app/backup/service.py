"""The backup job, its schedule and its status (read by the UI to show alerts).

Schedule rule: a backup is due when a weekly slot (BACKUP_DAY at BACKUP_TIME) has passed with
no successful backup since. That one rule covers the normal weekly run, the first backup after
enabling, and catching up after the PC was off or Docker was down. A failed run is retried
with a growing delay (15 minutes, 1 hour, 4 hours, then every 6 hours).
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import threading
import time as time_module
from collections.abc import Callable
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from .. import domain
from .archive import MARKER, BackupError, create_archive, prune
from .settings import BackupSettings
from .snapshot import take_snapshot

logger = logging.getLogger('memory_ui.backup')

STALE_AFTER = timedelta(days=8)
BACKOFF_MINUTES = (15, 60, 240, 360)
HISTORY_LIMIT = 30


class BackupBusy(Exception):
    """A backup is already running."""


def human_size(size: int) -> str:
    value = float(size)
    for unit in ('B', 'KB', 'MB', 'GB'):
        if value < 1024 or unit == 'GB':
            return f'{value:.0f} {unit}' if unit == 'B' else f'{value:.1f} {unit}'
        value /= 1024
    return f'{size} B'


def _parse(value: str | None) -> datetime | None:
    try:
        return datetime.fromisoformat(value) if value else None
    except ValueError:
        return None


class BackupService:
    def __init__(
        self,
        settings: BackupSettings,
        store: Any,
        audit: Any,
        data_dir: Path,
        clock: Callable[[], datetime] | None = None,
    ):
        self.settings = settings
        self.store = store  # needs redis() and snapshot(fresh=True)
        self.audit = audit
        self.status_path = data_dir / 'backup-status.json'
        self._clock = clock or (lambda: datetime.now(timezone.utc))
        self._lock = threading.Lock()
        self._file_lock = threading.Lock()

    # ------------------------------------------------------------------ status file

    def _read(self) -> dict[str, Any]:
        try:
            return json.loads(self.status_path.read_text(encoding='utf-8'))
        except (OSError, ValueError):
            return {}

    def _update(self, **changes: Any) -> dict[str, Any]:
        with self._file_lock:
            data = self._read()
            data.update(changes)
            try:
                self.status_path.parent.mkdir(parents=True, exist_ok=True)
                tmp = self.status_path.with_suffix('.tmp')
                tmp.write_text(json.dumps(data, indent=1), encoding='utf-8')
                os.replace(tmp, self.status_path)
            except OSError:
                logger.warning('Could not write %s', self.status_path)
            return data

    # ------------------------------------------------------------------ schedule

    def most_recent_slot(self, now: datetime) -> datetime:
        s = self.settings
        local = now.astimezone(s.tz)
        day = local.date() - timedelta(days=(local.weekday() - s.day) % 7)
        slot = datetime.combine(day, s.at, tzinfo=s.tz)
        if slot > local:
            slot = datetime.combine(day - timedelta(days=7), s.at, tzinfo=s.tz)
        return slot

    def next_run(self, now: datetime) -> datetime:
        slot = self.most_recent_slot(now)
        return datetime.combine(
            slot.date() + timedelta(days=7), self.settings.at, tzinfo=self.settings.tz
        )

    def due(self, now: datetime | None = None) -> bool:
        now = now or self._clock()
        if not self.settings.enabled or self.settings.config_problems or self._lock.locked():
            return False
        data = self._read()
        last_ok = _parse((data.get('last_success') or {}).get('at'))
        if last_ok is not None and last_ok >= self.most_recent_slot(now):
            return False
        attempt = data.get('last_attempt') or {}
        failures = int(data.get('consecutive_failures') or 0)
        tried = _parse(attempt.get('at'))
        if failures and tried is not None:
            wait = BACKOFF_MINUTES[min(failures, len(BACKOFF_MINUTES)) - 1]
            if now < tried + timedelta(minutes=wait):
                return False
        return True

    # ------------------------------------------------------------------ alerts / status

    def alerts(self, now: datetime | None = None) -> list[dict[str, str]]:
        """Reasons to warn the user; empty when backups are off or healthy."""
        s = self.settings
        if not s.enabled:
            return []
        now = now or self._clock()
        data = self._read()
        out = [{'code': 'config', 'message': problem} for problem in s.config_problems]
        directory = s.directory
        if not directory.is_dir() or not os.access(directory, os.W_OK):
            out.append({
                'code': 'directory',
                'message': 'The backup folder is not available. Is the backup disk connected and '
                           'shared with Docker, and is BACKUP_DIR correct?',
            })
        elif data.get('marker_created') and not (directory / MARKER).exists():
            out.append({
                'code': 'marker',
                'message': 'The backup disk looks unmounted (its marker file is missing), so '
                           'backups are paused to avoid filling the wrong drive.',
            })
        attempt = data.get('last_attempt') or {}
        if attempt and not attempt.get('ok'):
            out.append({'code': 'last_failed', 'message': f'The last backup failed: {attempt.get("error", "unknown error")}'})
        reference = _parse((data.get('last_success') or {}).get('at')) or _parse(data.get('first_enabled_at'))
        if reference is not None and now - reference > STALE_AFTER:
            days = (now - reference).days
            out.append({'code': 'stale', 'message': f'No successful backup for {days} days.'})
        return out

    def note_enabled(self) -> dict[str, Any]:
        """Remember when backups were first seen enabled (the reference for 'no backup yet')."""
        data = self._read()
        if self.settings.enabled and not data.get('first_enabled_at'):
            data = self._update(first_enabled_at=self._clock().isoformat())
        return data

    def status(self) -> dict[str, Any]:
        s = self.settings
        now = self._clock()
        data = self.note_enabled()
        return {
            'enabled': s.enabled,
            'running': self._lock.locked(),
            'encrypted': s.encrypt,
            'directory': str(s.directory),
            'retention': s.retention_text,
            'schedule': f'{s.day_name} {s.at.strftime("%H:%M")} ({s.timezone})',
            'next_run': self.next_run(now).isoformat() if s.enabled else None,
            'last_attempt': data.get('last_attempt'),
            'last_success': data.get('last_success'),
            'history': (data.get('history') or [])[-10:][::-1],
            'alerts': self.alerts(now),
            'can_run': s.enabled and not s.config_problems and not self._lock.locked(),
        }

    # ------------------------------------------------------------------ running

    def _check_ready(self, data: dict[str, Any]) -> None:
        s = self.settings
        if s.config_problems:
            raise BackupError('; '.join(s.config_problems))
        if not s.directory.is_dir() or not os.access(s.directory, os.W_OK):
            raise BackupError(f'Backup folder {s.directory} is missing or not writable')
        marker = s.directory / MARKER
        if not marker.exists():
            if data.get('marker_created'):
                raise BackupError('Backup disk marker file is missing: the disk may not be mounted')
            marker.write_text('Created by the Memory Manager; backups refuse to run without it.\n', encoding='utf-8')
            self._update(marker_created=True)

    def run(self, trigger: str = 'schedule') -> dict[str, Any]:
        """Run one backup now (blocking). Raises BackupBusy if one is already running."""
        if not self._lock.acquire(blocking=False):
            raise BackupBusy()
        return self._run_locked(trigger)

    def _run_locked(self, trigger: str) -> dict[str, Any]:
        """Do the work; the caller already holds the lock, which is released here."""
        started = self._clock()
        attempt: dict[str, Any] = {'at': started.isoformat(), 'trigger': trigger, 'ok': False}
        began = time_module.monotonic()
        try:
            try:
                attempt.update(self._backup(started))
                attempt['ok'] = True
            except Exception as exc:  # noqa: BLE001 - recorded, surfaced in the UI
                if not isinstance(exc, BackupError):
                    logger.exception('Backup failed')
                message = str(exc) if isinstance(exc, BackupError) else f'{type(exc).__name__}: {exc}'
                if self.settings.passphrase:
                    message = message.replace(self.settings.passphrase, '***')
                attempt['error'] = message
            attempt['seconds'] = round(time_module.monotonic() - began, 1)
            data = self._read()
            history = (data.get('history') or [])[-(HISTORY_LIMIT - 1):] + [attempt]
            failures = 0 if attempt['ok'] else int(data.get('consecutive_failures') or 0) + 1
            changes: dict[str, Any] = {
                'last_attempt': attempt,
                'history': history,
                'consecutive_failures': failures,
            }
            if attempt['ok']:
                changes['last_success'] = attempt
            self._update(**changes)
            if attempt['ok']:
                self.audit.record('backup', attempt['file'], f'Backup written: {attempt["file"]} ({human_size(attempt["size"])})')
            else:
                self.audit.record('backup_failed', trigger, f'Backup failed: {attempt["error"]}')
            return attempt
        finally:
            self._lock.release()

    def _backup(self, now: datetime) -> dict[str, Any]:
        s = self.settings
        self._check_ready(self._read())
        info = take_snapshot(self.store.redis(), s.rdb_path)
        export = domain.export(self.store.snapshot(fresh=True))
        path, manifest = create_archive(
            s.directory,
            dump=s.rdb_path,
            export=export,
            info=info,
            now=now,
            passphrase=s.passphrase if s.encrypt else None,
        )
        removed = prune(s.directory, path, s.keep, s.replace_previous)
        return {
            'file': path.name,
            'size': path.stat().st_size,
            'counts': manifest['counts'],
            'removed': removed,
        }

    def start_background(self, trigger: str) -> bool:
        """Start a backup in a thread; False if one is already running."""
        if not self._lock.acquire(blocking=False):
            return False
        threading.Thread(
            target=self._run_locked, args=(trigger,), name='memory-backup', daemon=True
        ).start()
        return True

    async def scheduler(self, poll_seconds: float = 30.0, startup_delay: float = 60.0) -> None:
        """Check the schedule forever; started by the app when backups are enabled."""
        self.note_enabled()
        await asyncio.sleep(startup_delay)
        while True:
            try:
                if self.due():
                    await asyncio.to_thread(self.run, 'schedule')
            except BackupBusy:
                pass
            except Exception:  # noqa: BLE001 - never let the loop die
                logger.exception('Backup scheduler error')
            await asyncio.sleep(poll_seconds)
