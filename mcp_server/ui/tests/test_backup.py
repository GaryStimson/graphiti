from __future__ import annotations

import json
import os
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest
from fastapi.testclient import TestClient

from app import ops
from app.backup import BackupError, BackupService, extract_archive, verify_archive
from app.backup.archive import MARKER, create_archive, list_backups, prune
from app.backup.settings import BackupSettings, load_backup_settings
from app.backup.snapshot import take_snapshot
from app.main import create_app

from .conftest import PASSWORD, FakeStore

CSRF = {'X-Requested-With': 'memory-ui'}
PASS = 'correct-horse-battery-staple'
LONDON = ZoneInfo('Europe/London')


class FakeRedis:
    """Behaves like the bits of Redis a backup uses; BGSAVE rewrites the dump file."""

    def __init__(self, rdb: Path, status: str = 'ok'):
        self.rdb, self.status, self.saves, self.busy_polls = rdb, status, 0, 0

    def info(self, section: str) -> dict:
        if section == 'server':
            return {'redis_version': '7.4.0'}
        busy = self.busy_polls > 0
        self.busy_polls = max(0, self.busy_polls - 1)
        return {'rdb_bgsave_in_progress': int(busy), 'rdb_last_bgsave_status': self.status}

    def bgsave(self) -> None:
        self.saves += 1
        self.rdb.write_bytes(b'REDIS0011-graph-data-%d' % self.saves)


class BackupStore(FakeStore):
    def __init__(self, snapshot, redis: FakeRedis):
        super().__init__(snapshot)
        self._redis = redis

    def redis(self) -> FakeRedis:
        return self._redis


@pytest.fixture
def env(tmp_path: Path, snap):
    rdb = tmp_path / 'falkordb' / 'dump.rdb'
    rdb.parent.mkdir()
    rdb.write_bytes(b'old')
    target = tmp_path / 'backups'
    target.mkdir()
    data = tmp_path / 'ui-data'
    data.mkdir()
    return {'rdb': rdb, 'target': target, 'data': data, 'redis': FakeRedis(rdb), 'snap': snap}


def make_service(env, now: datetime | None = None, **overrides):
    values = dict(
        enabled=True, directory=env['target'], rdb_path=env['rdb'], encrypt=True, passphrase=PASS,
        keep=3,
    )
    values.update(overrides)
    clock = {'now': now or datetime(2026, 12, 7, 12, 0, tzinfo=timezone.utc)}
    service = BackupService(
        BackupSettings(**values),
        BackupStore(env['snap'], env['redis']),
        ops.Audit(env['data']),
        env['data'],
        clock=lambda: clock['now'],
    )
    service.clock = clock  # tests move time forward through this
    return service


# ---------------------------------------------------------------- settings


class TestSettings:
    def test_defaults_are_off_and_encrypted(self):
        s = load_backup_settings({})
        assert not s.enabled and s.encrypt and s.keep == 8 and s.day_name == 'Sunday'
        assert (s.at.hour, s.at.minute) == (3, 0)
        # Encryption is on by default but there is no passphrase: reported as a problem.
        assert any('BACKUP_PASSPHRASE' in p for p in s.config_problems)

    def test_valid_values(self):
        s = load_backup_settings({
            'BACKUP_ENABLED': 'true', 'BACKUP_DAY': 'Wednesday', 'BACKUP_TIME': '04:30',
            'BACKUP_KEEP': '5', 'BACKUP_REPLACE_PREVIOUS': 'yes', 'BACKUP_ENCRYPT': 'false',
            'TZ': 'Europe/London',
        })
        assert s.enabled and s.day == 2 and (s.at.hour, s.at.minute) == (4, 30)
        assert s.keep == 5 and s.replace_previous and not s.encrypt
        assert s.config_problems == ()

    def test_bad_values_become_problems_not_crashes(self):
        s = load_backup_settings({
            'BACKUP_ENABLED': 'maybe', 'BACKUP_DAY': 'someday', 'BACKUP_TIME': '25:99',
            'BACKUP_KEEP': '0', 'TZ': 'Nowhere/Land', 'BACKUP_ENCRYPT': 'false',
        })
        text = ' '.join(s.config_problems)
        for word in ('BACKUP_ENABLED', 'BACKUP_DAY', 'BACKUP_TIME', 'BACKUP_KEEP', 'TZ'):
            assert word in text
        assert not s.enabled and s.keep == 8

    def test_short_passphrase_is_a_problem_only_when_encrypting(self):
        assert load_backup_settings({'BACKUP_PASSPHRASE': 'short'}).config_problems
        assert not load_backup_settings({'BACKUP_PASSPHRASE': 'short', 'BACKUP_ENCRYPT': 'false'}).config_problems
        assert not load_backup_settings({'BACKUP_PASSPHRASE': PASS}).config_problems


# ---------------------------------------------------------------- archive


class TestArchive:
    def _make(self, env, passphrase):
        return create_archive(
            env['target'], dump=env['rdb'], export={'notes': [1, 2], 'facts': [1], 'entities': []},
            info={'redis_version': '7'}, now=datetime(2026, 12, 6, 3, 0, tzinfo=timezone.utc),
            passphrase=passphrase,
        )

    def test_plain_archive_round_trip(self, env, tmp_path):
        path, manifest = self._make(env, None)
        assert path.name == 'memory-backup-20261206-030000.tar.gz'
        assert manifest['counts'] == {'notes': 2, 'facts': 1, 'entities': 0}
        assert verify_archive(path)['files']['dump.rdb']['size'] == 3
        out = tmp_path / 'restored'
        extract_archive(path, out)
        assert (out / 'dump.rdb').read_bytes() == b'old'
        assert json.loads((out / 'export.json').read_text())['notes'] == [1, 2]
        assert not list(env['target'].glob('.staging-*')) and not list(env['target'].glob('*.part'))

    def test_encrypted_archive_needs_the_passphrase(self, env, tmp_path):
        path, _ = self._make(env, PASS)
        assert path.name.endswith('.tar.gz.age')
        assert path.read_bytes().startswith(b'age-encryption.org/v1')
        assert b'REDIS' not in path.read_bytes() and b'old' not in path.read_bytes()[:21]
        with pytest.raises(BackupError, match='passphrase'):
            verify_archive(path, '')
        with pytest.raises(BackupError, match='wrong passphrase'):
            verify_archive(path, 'not-the-passphrase-at-all')
        assert verify_archive(path, PASS)['encrypted'] is True
        extract_archive(path, tmp_path / 'r', PASS)
        assert (tmp_path / 'r' / 'dump.rdb').read_bytes() == b'old'

    def test_extract_refuses_a_non_empty_folder(self, env, tmp_path):
        path, _ = self._make(env, None)
        (tmp_path / 'busy').mkdir()
        (tmp_path / 'busy' / 'x').write_text('x')
        with pytest.raises(BackupError, match='not empty'):
            extract_archive(path, tmp_path / 'busy')

    def test_corrupt_archive_is_rejected(self, env):
        path, _ = self._make(env, None)
        raw = bytearray(path.read_bytes())
        raw[len(raw) // 2] ^= 0xFF
        path.write_bytes(bytes(raw))
        with pytest.raises(BackupError):
            verify_archive(path)

    def test_archive_contains_nothing_but_the_three_files(self, env):
        import tarfile

        path, _ = self._make(env, None)
        with tarfile.open(path) as tar:
            assert sorted(tar.getnames()) == ['dump.rdb', 'export.json', 'manifest.json']


class TestPrune:
    def _files(self, directory, stamps):
        files = []
        for stamp in stamps:
            f = directory / f'memory-backup-{stamp}.tar.gz.age'
            f.write_bytes(b'x')
            files.append(f)
        return files

    def test_keep_mode_keeps_newest_n_and_only_our_files(self, tmp_path):
        files = self._files(tmp_path, ['20261101-030000', '20261108-030000', '20261115-030000', '20261122-030000'])
        other = tmp_path / 'holiday-photos.zip'
        other.write_bytes(b'precious')
        removed = prune(tmp_path, files[-1], keep=2, replace_previous=False)
        assert removed == [files[0].name, files[1].name]
        assert [p.name for p in list_backups(tmp_path)] == [files[2].name, files[3].name]
        assert other.exists()

    def test_replace_mode_leaves_only_the_newest(self, tmp_path):
        files = self._files(tmp_path, ['20261101-030000', '20261108-030000'])
        prune(tmp_path, files[-1], keep=8, replace_previous=True)
        assert [p.name for p in list_backups(tmp_path)] == [files[1].name]

    def test_stale_temp_files_are_removed_but_fresh_ones_kept(self, tmp_path):
        newest = self._files(tmp_path, ['20261122-030000'])[0]
        old, fresh = tmp_path / '.staging-aaaa', tmp_path / '.staging-bbbb'
        old.mkdir()
        fresh.mkdir()
        past = time.time() - 3 * 24 * 3600
        os.utime(old, (past, past))
        prune(tmp_path, newest, keep=8, replace_previous=False)
        assert not old.exists() and fresh.exists()


# ---------------------------------------------------------------- snapshot


class TestSnapshot:
    def test_waits_for_running_save_then_saves(self, env, monkeypatch):
        monkeypatch.setattr('app.backup.snapshot.POLL_SECONDS', 0)
        redis = env['redis']
        redis.busy_polls = 2
        info = take_snapshot(redis, env['rdb'], timeout=5)
        assert redis.saves == 1 and info == {'redis_version': '7.4.0'}
        assert env['rdb'].read_bytes().startswith(b'REDIS0011')

    def test_failed_save_is_an_error(self, env, monkeypatch):
        monkeypatch.setattr('app.backup.snapshot.POLL_SECONDS', 0)
        env['redis'].status = 'err'
        with pytest.raises(BackupError, match='failed'):
            take_snapshot(env['redis'], env['rdb'], timeout=5)

    def test_missing_dump_file_is_explained(self, env, monkeypatch):
        monkeypatch.setattr('app.backup.snapshot.POLL_SECONDS', 0)
        redis = FakeRedis(env['rdb'].parent / 'elsewhere.rdb')
        with pytest.raises(BackupError, match='mounted'):
            take_snapshot(redis, env['rdb'].parent / 'nope.rdb', timeout=5)


# ---------------------------------------------------------------- schedule


class TestSchedule:
    def test_most_recent_slot_and_next_run(self, env):
        service = make_service(env)  # Sunday 03:00 Europe/London
        wednesday = datetime(2026, 12, 9, 10, 0, tzinfo=timezone.utc)
        slot = service.most_recent_slot(wednesday)
        assert slot == datetime(2026, 12, 6, 3, 0, tzinfo=LONDON)
        assert service.next_run(wednesday) == datetime(2026, 12, 13, 3, 0, tzinfo=LONDON)
        # Sunday 02:00 is before the slot, so the previous Sunday is still the latest.
        early = datetime(2026, 12, 13, 2, 0, tzinfo=timezone.utc)
        assert service.most_recent_slot(early) == datetime(2026, 12, 6, 3, 0, tzinfo=LONDON)

    def test_due_when_never_backed_up_then_not_until_next_slot(self, env):
        service = make_service(env)
        assert service.due()  # first backup after enabling
        assert service.run('schedule')['ok']
        assert not service.due()
        service.clock['now'] += timedelta(days=3)
        assert not service.due()
        service.clock['now'] = datetime(2026, 12, 14, 12, 0, tzinfo=timezone.utc)  # Sunday slot passed
        assert service.due()

    def test_catch_up_after_missed_week(self, env):
        service = make_service(env, now=datetime(2026, 12, 7, 12, 0, tzinfo=timezone.utc))
        service.run('schedule')
        service.clock['now'] = datetime(2026, 12, 25, 12, 0, tzinfo=timezone.utc)  # PC was off
        assert service.due()

    def test_never_due_when_disabled_or_misconfigured(self, env):
        assert not make_service(env, enabled=False).due()
        assert not make_service(env, config_problems=('bad',)).due()

    def test_failed_run_retries_with_backoff(self, env):
        service = make_service(env)
        env['redis'].status = 'err'
        service.run('schedule')
        assert not service.due()  # inside the 15 minute backoff
        service.clock['now'] += timedelta(minutes=16)
        assert service.due()
        service.run('schedule')  # second failure: wait 1 hour
        service.clock['now'] += timedelta(minutes=30)
        assert not service.due()
        service.clock['now'] += timedelta(minutes=31)
        assert service.due()


# ---------------------------------------------------------------- running


class TestRun:
    def test_successful_backup_writes_status_audit_and_marker(self, env):
        service = make_service(env)
        result = service.run('manual')
        assert result['ok'] and result['file'].endswith('.tar.gz.age')
        assert (env['target'] / MARKER).exists()
        assert verify_archive(env['target'] / result['file'], PASS)['counts']['notes'] == 3
        status = service.status()
        assert status['last_success']['file'] == result['file'] and status['alerts'] == []
        assert 'backup' in [e['action'] for e in ops.Audit(env['data']).entries()]
        assert PASS not in json.dumps(status)

    def test_plain_backup_when_encryption_is_off(self, env):
        service = make_service(env, encrypt=False, passphrase='')
        result = service.run('manual')
        assert result['file'].endswith('.tar.gz') and not result['file'].endswith('.age')
        assert verify_archive(env['target'] / result['file'])['encrypted'] is False

    def test_retention_keeps_n_versions(self, env):
        service = make_service(env, keep=2)
        for day in range(4):
            service.clock['now'] = datetime(2026, 12, 7, 12, 0, tzinfo=timezone.utc) + timedelta(days=day)
            assert service.run('manual')['ok']
        assert len(list_backups(env['target'])) == 2

    def test_replace_mode_keeps_only_latest(self, env):
        service = make_service(env, replace_previous=True)
        for day in range(3):
            service.clock['now'] = datetime(2026, 12, 7, 12, 0, tzinfo=timezone.utc) + timedelta(days=day)
            service.run('manual')
        assert len(list_backups(env['target'])) == 1

    def test_failed_verification_never_replaces_the_old_backup(self, env, monkeypatch):
        service = make_service(env, replace_previous=True)
        first = service.run('manual')
        service.clock['now'] += timedelta(days=1)

        def boom(*args, **kwargs):
            raise BackupError('read-back failed')

        monkeypatch.setattr('app.backup.archive.verify_archive', boom)
        second = service.run('manual')
        assert not second['ok'] and 'read-back failed' in second['error']
        assert [p.name for p in list_backups(env['target'])] == [first['file']]
        assert not list(env['target'].glob('*.part'))

    def test_missing_marker_pauses_backups(self, env):
        service = make_service(env)
        service.run('manual')
        (env['target'] / MARKER).unlink()  # the disk was swapped for an empty folder
        service.clock['now'] += timedelta(days=8)
        result = service.run('schedule')
        assert not result['ok'] and 'marker' in result['error'].lower()
        assert len(list_backups(env['target'])) == 1
        assert any(a['code'] == 'marker' for a in service.alerts())

    def test_missing_folder_is_an_alert_and_a_failure(self, env):
        service = make_service(env, directory=env['target'] / 'gone')
        assert any(a['code'] == 'directory' for a in service.alerts())
        assert not service.run('manual')['ok']

    def test_bad_passphrase_config_blocks_backup(self, env):
        service = make_service(env, passphrase='short', config_problems=('BACKUP_PASSPHRASE too short',))
        result = service.run('manual')
        assert not result['ok'] and 'BACKUP_PASSPHRASE' in result['error']
        assert not list_backups(env['target'])
        assert any(a['code'] == 'config' for a in service.alerts())

    def test_error_text_never_contains_the_passphrase(self, env, monkeypatch):
        service = make_service(env)

        def leak(*args, **kwargs):
            raise RuntimeError(f'oops {PASS} oops')

        monkeypatch.setattr('app.backup.service.create_archive', leak)
        result = service.run('manual')
        assert PASS not in result['error'] and '***' in result['error']

    def test_concurrent_run_is_refused(self, env):
        from app.backup import BackupBusy

        service = make_service(env)
        assert service._lock.acquire(blocking=False)
        try:
            with pytest.raises(BackupBusy):
                service.run('manual')
            assert not service.start_background('manual')
        finally:
            service._lock.release()


class TestAlerts:
    def test_no_alerts_when_disabled(self, env):
        assert make_service(env, enabled=False, config_problems=('x',)).alerts() == []

    def test_stale_backup_alert_after_eight_days(self, env):
        service = make_service(env)
        service.run('manual')
        service.clock['now'] += timedelta(days=7)
        assert not any(a['code'] == 'stale' for a in service.alerts())
        service.clock['now'] += timedelta(days=2)
        assert any(a['code'] == 'stale' for a in service.alerts())

    def test_never_backed_up_alerts_only_after_eight_days_enabled(self, env):
        service = make_service(env)
        service.note_enabled()
        assert service.alerts() == []
        service.clock['now'] += timedelta(days=9)
        assert any(a['code'] == 'stale' for a in service.alerts())

    def test_failure_alert_clears_after_success(self, env):
        service = make_service(env)
        env['redis'].status = 'err'
        service.run('manual')
        assert any(a['code'] == 'last_failed' for a in service.alerts())
        env['redis'].status = 'ok'
        service.clock['now'] += timedelta(minutes=1)
        service.run('manual')
        assert service.alerts() == []


# ---------------------------------------------------------------- API


class TestApi:
    @pytest.fixture
    def client(self, env, settings):
        service = make_service(env)
        app = create_app(settings, BackupStore(env['snap'], env['redis']), backup=service, run_scheduler=False)
        c = TestClient(app, base_url='http://localhost')
        assert c.post('/auth/login', json={'password': PASSWORD}, headers=CSRF).status_code == 200
        c.service = service
        return c

    def test_status_requires_sign_in(self, env, settings):
        app = create_app(settings, BackupStore(env['snap'], env['redis']), backup=make_service(env), run_scheduler=False)
        assert TestClient(app, base_url='http://localhost').get('/api/backup/status').status_code == 401

    def test_status_shape_has_no_secrets(self, client):
        body = client.get('/api/backup/status').json()
        assert body['enabled'] and body['encrypted'] and body['can_run']
        assert 'Sunday 03:00' in body['schedule'] and body['retention'] == 'keep the last 3'
        assert PASS not in json.dumps(body)

    def test_run_needs_csrf_header_and_starts_a_backup(self, client, env):
        assert client.post('/api/backup/run').status_code == 403
        res = client.post('/api/backup/run', headers=CSRF)
        assert res.status_code == 202
        for _ in range(100):
            if client.get('/api/backup/status').json()['last_success']:
                break
            time.sleep(0.05)
        assert client.get('/api/backup/status').json()['last_success']
        assert len(list_backups(env['target'])) == 1

    def test_run_refused_while_running(self, client):
        assert client.service._lock.acquire(blocking=False)
        client.service._running_since = datetime.now(timezone.utc)
        try:
            res = client.post('/api/backup/run', headers=CSRF)
            assert res.status_code == 409 and 'already running' in res.json()['detail']
        finally:
            client.service._running_since = None
            client.service._lock.release()

    def test_run_refused_when_disabled(self, env, settings):
        app = create_app(settings, BackupStore(env['snap'], env['redis']), backup=make_service(env, enabled=False), run_scheduler=False)
        c = TestClient(app, base_url='http://localhost')
        c.post('/auth/login', json={'password': PASSWORD}, headers=CSRF)
        res = c.post('/api/backup/run', headers=CSRF)
        assert res.status_code == 409 and 'turned off' in res.json()['detail']
        assert c.get('/api/backup/status').json()['alerts'] == []
