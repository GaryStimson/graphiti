"""Backup settings, read from environment variables (there is deliberately no settings page).

Invalid values never stop the UI from starting: they fall back to a default and are reported
as problems, which raise the backup alert in the UI instead.
"""

from __future__ import annotations

import os
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import time
from pathlib import Path
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

MIN_PASSPHRASE_LENGTH = 16
DAYS = ['mon', 'tue', 'wed', 'thu', 'fri', 'sat', 'sun']
DAY_NAMES = ['Monday', 'Tuesday', 'Wednesday', 'Thursday', 'Friday', 'Saturday', 'Sunday']


@dataclass(frozen=True)
class BackupSettings:
    enabled: bool = False
    directory: Path = Path('/backups')
    day: int = 6  # Monday = 0
    at: time = time(3, 0)
    timezone: str = 'Europe/London'
    replace_previous: bool = False
    keep: int = 8
    encrypt: bool = True
    passphrase: str = ''
    rdb_path: Path = Path('/falkordb-data/dump.rdb')
    config_problems: tuple[str, ...] = ()

    @property
    def tz(self) -> ZoneInfo:
        try:
            return ZoneInfo(self.timezone)
        except ZoneInfoNotFoundError:
            return ZoneInfo('UTC')

    @property
    def day_name(self) -> str:
        return DAY_NAMES[self.day]

    @property
    def retention_text(self) -> str:
        return 'replace the previous backup' if self.replace_previous else f'keep the last {self.keep}'


def _flag(env: Mapping[str, str], name: str, default: bool, problems: list[str]) -> bool:
    raw = env.get(name, '').strip().lower()
    if not raw:
        return default
    if raw in ('1', 'true', 'yes', 'on'):
        return True
    if raw in ('0', 'false', 'no', 'off'):
        return False
    problems.append(f'{name} must be true or false')
    return default


def load_backup_settings(env: Mapping[str, str] | None = None) -> BackupSettings:
    env = os.environ if env is None else env
    problems: list[str] = []
    defaults = BackupSettings()

    enabled = _flag(env, 'BACKUP_ENABLED', False, problems)
    replace = _flag(env, 'BACKUP_REPLACE_PREVIOUS', False, problems)
    encrypt = _flag(env, 'BACKUP_ENCRYPT', True, problems)

    day = defaults.day
    raw_day = env.get('BACKUP_DAY', '').strip().lower()[:3]
    if raw_day:
        if raw_day in DAYS:
            day = DAYS.index(raw_day)
        else:
            problems.append('BACKUP_DAY must be mon, tue, wed, thu, fri, sat or sun')

    at = defaults.at
    raw_time = env.get('BACKUP_TIME', '').strip()
    if raw_time:
        try:
            hours, _, minutes = raw_time.partition(':')
            at = time(int(hours), int(minutes))
        except ValueError:
            problems.append('BACKUP_TIME must look like 03:00 (24 hour clock)')

    keep = defaults.keep
    raw_keep = env.get('BACKUP_KEEP', '').strip()
    if raw_keep:
        if raw_keep.isdigit() and int(raw_keep) >= 1:
            keep = int(raw_keep)
        else:
            problems.append('BACKUP_KEEP must be a whole number of 1 or more')

    tz_name = env.get('TZ', '').strip() or defaults.timezone
    try:
        ZoneInfo(tz_name)
    except (ZoneInfoNotFoundError, ValueError):
        problems.append(f'TZ "{tz_name}" is not a known time zone')
        tz_name = 'UTC'

    passphrase = env.get('BACKUP_PASSPHRASE', '')
    if encrypt and len(passphrase) < MIN_PASSPHRASE_LENGTH:
        problems.append(
            f'BACKUP_PASSPHRASE must be at least {MIN_PASSPHRASE_LENGTH} characters '
            'while BACKUP_ENCRYPT=true'
        )

    return BackupSettings(
        enabled=enabled,
        directory=Path(env.get('BACKUP_PATH', '/backups')),
        day=day,
        at=at,
        timezone=tz_name,
        replace_previous=replace,
        keep=keep,
        encrypt=encrypt,
        passphrase=passphrase,
        rdb_path=Path(env.get('BACKUP_RDB_PATH', '/falkordb-data/dump.rdb')),
        config_problems=tuple(problems),
    )
