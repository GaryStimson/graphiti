"""A consistent point-in-time copy of the FalkorDB data, taken while agents keep writing.

BGSAVE makes the server write dump.rdb to a temporary file and rename it into place, so the
file is always a complete snapshot. We wait for the save to finish and for the file to be newer
than our request before using it.
"""

from __future__ import annotations

import time
from pathlib import Path
from typing import Any

from .archive import BackupError

POLL_SECONDS = 0.5


def take_snapshot(client: Any, rdb_path: Path, timeout: float = 600.0) -> dict[str, Any]:
    """Trigger BGSAVE and wait for it; `rdb_path` is then current. Returns server info."""
    deadline = time.time() + timeout

    def persistence() -> dict[str, Any]:
        return client.info('persistence')

    # Let any save already running finish first, so ours starts after this request.
    while persistence().get('rdb_bgsave_in_progress'):
        if time.time() > deadline:
            raise BackupError('Timed out waiting for an earlier FalkorDB save to finish')
        time.sleep(POLL_SECONDS)

    started = time.time()
    client.bgsave()
    while True:
        state = persistence()
        if not state.get('rdb_bgsave_in_progress'):
            if state.get('rdb_last_bgsave_status') != 'ok':
                raise BackupError('FalkorDB reported that the snapshot (BGSAVE) failed')
            try:
                fresh = rdb_path.stat().st_mtime >= started - 2
            except OSError:
                raise BackupError(
                    f'Cannot read {rdb_path}: is the FalkorDB data volume mounted into memory-ui?'
                ) from None
            if fresh:
                break
        if time.time() > deadline:
            raise BackupError('Timed out waiting for the FalkorDB snapshot')
        time.sleep(POLL_SECONDS)

    try:
        return {'redis_version': client.info('server').get('redis_version')}
    except Exception:  # noqa: BLE001 - version info is best effort
        return {}
