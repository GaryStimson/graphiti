"""Building, verifying, restoring and pruning backup archives.

An archive is a tar.gz holding exactly dump.rdb, export.json and manifest.json (sha256 and
size of the other two). When a passphrase is given it is wrapped in the age format
(passphrase mode), so it can be opened with the stock `age` tool as well as with this module.
Nothing here ever reads or stores the passphrase beyond the call.
"""

from __future__ import annotations

import hashlib
import io
import json
import os
import re
import secrets
import shutil
import tarfile
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

MARKER = '.memory-backup-marker'
MEMBERS = ('dump.rdb', 'export.json', 'manifest.json')
NAME_RE = re.compile(r'^memory-backup-(\d{8}-\d{6})\.tar\.gz(\.age)?$')
AGE_MAGIC = b'age-encryption.org/v1'
MAX_ENCRYPTED_BYTES = 1 << 30  # pyrage's passphrase mode is one-shot, so the archive is held in memory
STALE_TEMP_SECONDS = 24 * 3600


class BackupError(Exception):
    """A problem with a backup that the user can act on (the message is safe to show)."""


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open('rb') as handle:
        for chunk in iter(lambda: handle.read(1 << 20), b''):
            digest.update(chunk)
    return digest.hexdigest()


def backup_name(now: datetime, encrypted: bool) -> str:
    stamp = now.astimezone(timezone.utc).strftime('%Y%m%d-%H%M%S')
    return f'memory-backup-{stamp}.tar.gz' + ('.age' if encrypted else '')


def list_backups(directory: Path) -> list[Path]:
    """Backup archives in the folder, oldest first (names sort by their UTC timestamp)."""
    try:
        found = [p for p in directory.iterdir() if p.is_file() and NAME_RE.match(p.name)]
    except OSError:
        return []
    return sorted(found, key=lambda p: NAME_RE.match(p.name).group(1))  # type: ignore[union-attr]


def _encrypt(data: bytes, passphrase: str) -> bytes:
    if len(data) > MAX_ENCRYPTED_BYTES:
        raise BackupError(
            'The backup is too large to encrypt (over 1 GiB); turn encryption off or report this'
        )
    import pyrage

    return pyrage.passphrase.encrypt(data, passphrase)


def _decrypt(data: bytes, passphrase: str) -> bytes:
    if not passphrase:
        raise BackupError('This backup is encrypted: a passphrase is required')
    import pyrage

    try:
        return pyrage.passphrase.decrypt(data, passphrase)
    except pyrage.DecryptError as exc:
        raise BackupError('Could not decrypt the backup: wrong passphrase or damaged file') from exc


def create_archive(
    directory: Path,
    *,
    dump: Path,
    export: dict[str, Any],
    info: dict[str, Any],
    now: datetime,
    passphrase: str | None,
) -> tuple[Path, dict[str, Any]]:
    """Write a verified archive into `directory` and return (path, manifest).

    Everything is staged inside the destination folder, verified by reading it back, and only
    then renamed into place, so a sync client or a power cut never exposes a partial file.
    """
    name = backup_name(now, bool(passphrase))
    staging = directory / f'.staging-{secrets.token_hex(4)}'
    staging.mkdir()
    try:
        shutil.copyfile(dump, staging / 'dump.rdb')
        (staging / 'export.json').write_text(
            json.dumps(export, ensure_ascii=False, indent=1), encoding='utf-8'
        )
        manifest = {
            'format': 1,
            'created_at': now.astimezone(timezone.utc).isoformat(),
            'encrypted': bool(passphrase),
            'counts': {
                'notes': len(export.get('notes', [])),
                'facts': len(export.get('facts', [])),
                'entities': len(export.get('entities', [])),
            },
            'source': info,
            'files': {
                f: {'sha256': sha256_file(staging / f), 'size': (staging / f).stat().st_size}
                for f in ('dump.rdb', 'export.json')
            },
        }
        (staging / 'manifest.json').write_text(json.dumps(manifest, indent=1), encoding='utf-8')

        tar_path = staging / 'archive.tar.gz'
        with tarfile.open(tar_path, 'w:gz', compresslevel=6) as tar:
            for member in MEMBERS:
                tarinfo = tar.gettarinfo(str(staging / member), arcname=member)
                tarinfo.uid = tarinfo.gid = 0
                tarinfo.uname = tarinfo.gname = ''
                with (staging / member).open('rb') as handle:
                    tar.addfile(tarinfo, handle)

        part = directory / f'.{name}.part'
        payload = tar_path.read_bytes()
        with part.open('wb') as handle:
            handle.write(_encrypt(payload, passphrase) if passphrase else payload)
            handle.flush()
            os.fsync(handle.fileno())
        del payload
        try:
            verify_archive(part, passphrase or '')
        except BackupError:
            part.unlink(missing_ok=True)
            raise
        final = directory / name
        os.replace(part, final)
        return final, manifest
    finally:
        shutil.rmtree(staging, ignore_errors=True)


def _open_tar(path: Path, passphrase: str) -> tarfile.TarFile:
    with path.open('rb') as handle:
        head = handle.read(len(AGE_MAGIC))
    try:
        if head == AGE_MAGIC:
            data = _decrypt(path.read_bytes(), passphrase)
            return tarfile.open(fileobj=io.BytesIO(data), mode='r:gz')
        return tarfile.open(path, 'r:gz')
    except (tarfile.TarError, OSError) as exc:
        raise BackupError('Not a readable backup archive') from exc


def verify_archive(path: Path, passphrase: str = '') -> dict[str, Any]:
    """Check an archive end to end (decrypts, re-hashes every file) and return its manifest."""
    try:
        with _open_tar(path, passphrase) as tar:
            names = tar.getnames()
            if sorted(names) != sorted(MEMBERS):
                raise BackupError(f'Unexpected archive contents: {sorted(names)}')
            manifest_file = tar.extractfile('manifest.json')
            assert manifest_file is not None
            manifest = json.loads(manifest_file.read(1 << 20))
            for member, expected in manifest['files'].items():
                stream = tar.extractfile(member)
                assert stream is not None
                digest, size = hashlib.sha256(), 0
                for chunk in iter(lambda: stream.read(1 << 20), b''):
                    digest.update(chunk)
                    size += len(chunk)
                if digest.hexdigest() != expected['sha256'] or size != expected['size']:
                    raise BackupError(f'{member} does not match the checksum in the manifest')
            return manifest
    except (tarfile.TarError, EOFError, OSError, KeyError, ValueError) as exc:
        raise BackupError(f'Backup could not be read back: {exc}') from exc


def extract_archive(path: Path, destination: Path, passphrase: str = '') -> dict[str, Any]:
    """Verify an archive, then write its three files into an empty or new folder."""
    manifest = verify_archive(path, passphrase)
    destination.mkdir(parents=True, exist_ok=True)
    if any(destination.iterdir()):
        raise BackupError(f'{destination} is not empty; choose a new folder')
    with _open_tar(path, passphrase) as tar:
        for member in MEMBERS:
            stream = tar.extractfile(member)
            assert stream is not None
            with (destination / member).open('wb') as out:
                shutil.copyfileobj(stream, out)
    return manifest


def prune(directory: Path, newest: Path, keep: int, replace_previous: bool) -> list[str]:
    """Delete old backups (only files named like ours) and stale temp files; return names."""
    removed: list[str] = []
    backups = [p for p in list_backups(directory) if p != newest] + [newest]
    allowed = 1 if replace_previous else max(1, keep)
    for old in backups[: max(0, len(backups) - allowed)]:
        old.unlink(missing_ok=True)
        removed.append(old.name)
    cutoff = time.time() - STALE_TEMP_SECONDS
    try:
        for entry in directory.iterdir():
            stale = entry.name.startswith('.staging-') or (
                entry.name.startswith('.memory-backup-') and entry.name.endswith('.part')
            )
            if stale and entry.stat().st_mtime < cutoff:
                if entry.is_dir():
                    shutil.rmtree(entry, ignore_errors=True)
                else:
                    entry.unlink(missing_ok=True)
    except OSError:
        pass
    return removed
