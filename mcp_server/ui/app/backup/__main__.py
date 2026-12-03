"""Command line for backups: run one now, check an archive, or unpack one for a restore.

    python -m app.backup run [--out DIR]
    python -m app.backup verify FILE
    python -m app.backup restore FILE --to NEWDIR

The passphrase for encrypted archives comes from BACKUP_PASSPHRASE or a prompt.
"""

from __future__ import annotations

import argparse
import dataclasses
import getpass
import os
import sys
from pathlib import Path

from .. import ops
from ..config import load_settings
from ..graph import GraphStore
from .archive import AGE_MAGIC, BackupError, extract_archive, verify_archive
from .service import BackupService, human_size
from .settings import load_backup_settings


def _passphrase_for(path: Path) -> str:
    with path.open('rb') as handle:
        if handle.read(len(AGE_MAGIC)) != AGE_MAGIC:
            return ''
    return os.environ.get('BACKUP_PASSPHRASE') or getpass.getpass('Backup passphrase: ')


def _describe(manifest: dict) -> str:
    counts = manifest.get('counts', {})
    return (
        f'created {manifest.get("created_at")}: {counts.get("notes")} notes, '
        f'{counts.get("facts")} facts, {counts.get("entities")} entities'
    )


def cmd_run(args: argparse.Namespace) -> int:
    ui = load_settings()
    backup = load_backup_settings()
    backup = dataclasses.replace(
        backup, enabled=True, directory=Path(args.out) if args.out else backup.directory
    )
    store = GraphStore(ui.falkordb_host, ui.falkordb_port, ui.falkordb_password, ui.graph_name)
    result = BackupService(backup, store, ops.Audit(ui.data_dir), ui.data_dir).run('cli')
    if not result['ok']:
        print(f'Backup failed: {result["error"]}', file=sys.stderr)
        return 1
    print(f'Backup written: {result["file"]} ({human_size(result["size"])}) in {backup.directory}')
    return 0


def cmd_verify(args: argparse.Namespace) -> int:
    path = Path(args.file)
    print('OK, ' + _describe(verify_archive(path, _passphrase_for(path))))
    return 0


def cmd_restore(args: argparse.Namespace) -> int:
    path = Path(args.file)
    manifest = extract_archive(path, Path(args.to), _passphrase_for(path))
    print(f'Unpacked to {args.to} ({_describe(manifest)}).')
    print('dump.rdb is the database; export.json is a readable copy. See "Restoring" in the docs.')
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog='python -m app.backup', description=__doc__)
    commands = parser.add_subparsers(dest='command', required=True)
    run = commands.add_parser('run', help='take a backup now')
    run.add_argument('--out', help='folder to write to (default: BACKUP_PATH, /backups)')
    verify = commands.add_parser('verify', help='check an archive (decrypts and re-hashes it)')
    verify.add_argument('file')
    restore = commands.add_parser('restore', help='unpack an archive into a new folder')
    restore.add_argument('file')
    restore.add_argument('--to', required=True, help='new or empty folder to unpack into')
    args = parser.parse_args(argv)
    handler = {'run': cmd_run, 'verify': cmd_verify, 'restore': cmd_restore}[args.command]
    try:
        return handler(args)
    except (BackupError, OSError) as exc:
        print(f'Error: {exc}', file=sys.stderr)
        return 1


if __name__ == '__main__':
    sys.exit(main())
