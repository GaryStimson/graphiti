# Backups

The memory graph lives in one Docker volume on one PC. The Memory Manager (`memory-ui`) can back it
up once a week to a folder on **another disk**, so a dead drive, a corrupted Docker volume or a
Docker Desktop reinstall does not lose everything your agents have learned.

Backups are **off by default** and configured only through `.env` (there is no settings page).

## Turn it on

1. Choose a folder on a different physical disk (internal, USB, NAS share, or a folder that
   iCloud Drive / OneDrive / Dropbox syncs). Create it, for example `D:\MemoryBackups`.
   A second partition on the same drive does not protect against the drive failing.
2. Add to `mcp_server/.env`:

   ```
   BACKUP_ENABLED=true
   BACKUP_DIR=D:/MemoryBackups
   BACKUP_PASSPHRASE=<16 or more characters, keep a copy in your password manager>
   ```

3. Recreate the container (from `mcp_server`):

   ```bash
   docker compose --env-file .env -f docker/docker-compose-home.yml up -d memory-ui
   ```

The first backup runs about a minute after start; after that it runs every Sunday at 03:00. If the
PC was off or Docker was down at the time, the backup is made up as soon as it is back. The
Overview page shows the last backup, the next one and a **Back up now** button.

| Setting | Default | Meaning |
|---|---|---|
| `BACKUP_ENABLED` | `false` | Master switch |
| `BACKUP_DIR` | `../backups` | Host folder the backups are written to. The default is on the same disk as Docker, so it is not a real backup: set this |
| `BACKUP_ENCRYPT` | `true` | Encrypt each backup (age format, passphrase mode) |
| `BACKUP_PASSPHRASE` | empty | Required (16+ characters) while `BACKUP_ENCRYPT=true` |
| `BACKUP_DAY` / `BACKUP_TIME` | `sun` / `03:00` | Weekly slot, in `TZ` |
| `TZ` | `Europe/London` | Time zone for the slot |
| `BACKUP_REPLACE_PREVIOUS` | `false` | `true` keeps only the latest backup (the old one is deleted only after the new one is verified) |
| `BACKUP_KEEP` | `8` | Backups kept when not replacing |

Changing a value means editing `.env` and recreating the container as above.

## What a backup contains

One file per run, `memory-backup-YYYYMMDD-HHMMSS.tar.gz` (plus `.age` when encrypted; the time is UTC):

| File | |
|---|---|
| `dump.rdb` | The FalkorDB data: the exact graph including embeddings and history. This is what a restore uses |
| `export.json` | A readable copy of every note, fact (with validity dates) and entity, independent of database versions |
| `manifest.json` | Time, counts, versions and a SHA-256 for each file |

It never contains `.env`, API keys, the secret URL paths, the UI session key, or the UI audit log
and recovery copies.

Each backup is taken with `BGSAVE`, which is consistent while agents keep writing. It is written
to a temporary name, read back (decrypted and checksummed) and only then renamed into place, so a
sync client never uploads half a file.

## How you find out something is wrong

A red banner appears on every page of the Memory Manager, and the Overview card turns amber, when
backups are on and any of these is true:

- the last backup failed (the reason is shown);
- there has been no successful backup for more than 8 days;
- `BACKUP_DIR` is missing or not writable (disk unplugged, wrong path);
- the disk's marker file `.memory-backup-marker` has gone, which means a different or empty folder
  is now mounted there (backups pause rather than silently filling the wrong drive);
- the passphrase is missing or too short, or another setting is invalid.

Backups and failures are also listed on the History page. A failed run is retried after 15
minutes, then 1 hour, 4 hours and every 6 hours.

Note: if `BACKUP_DIR` points at a drive that is not connected when Docker starts the container,
Docker may refuse to start `memory-ui`. Keep the disk connected.

## Run a backup or check one by hand

```bash
docker compose --env-file .env -f docker/docker-compose-home.yml exec memory-ui python -m app.backup run
docker compose --env-file .env -f docker/docker-compose-home.yml exec memory-ui python -m app.backup verify /backups/memory-backup-YYYYMMDD-HHMMSS.tar.gz.age
```

`verify` decrypts the file, re-hashes everything and prints the counts. It asks for the passphrase
if `BACKUP_PASSPHRASE` is not set in that shell.

## Restoring

Do this on a clean or damaged install; it replaces the database. Do **not** use `down -v`, which
deletes the volumes.

1. Unpack the backup into a new folder (the UI image works as the tool; replace the paths and
   file name; it asks for the passphrase):

   ```bash
   docker run --rm -it -v D:/MemoryBackups:/backups:ro -v C:/restore:/out personal-memory-ui:local \
     python -m app.backup restore /backups/memory-backup-YYYYMMDD-HHMMSS.tar.gz.age --to /out/unpacked
   ```

   If the image is gone, `docker compose ... build memory-ui` recreates it. Without any of this
   project's code you can also decrypt with the stock [age](https://age-encryption.org) tool:
   `age -d -o backup.tar.gz memory-backup-....tar.gz.age` (it asks for the passphrase), then
   `tar xzf backup.tar.gz`.

2. Stop the stack: `docker compose --env-file .env -f docker/docker-compose-home.yml down`

3. Put `dump.rdb` into the data volume (keeping the old one aside):

   ```bash
   docker run --rm --entrypoint sh -v personal_memory_data:/data -v C:/restore/unpacked:/restore:ro \
     personal-memory-mcp:local -c "mv -f /data/dump.rdb /data/dump.rdb.before-restore 2>/dev/null; cp /restore/dump.rdb /data/dump.rdb && ls -l /data"
   ```

4. Start again (`docker compose ... up -d`) and compare the Overview counts with the numbers
   `verify` printed.

5. Last resort, if the database file cannot be loaded (for example after a big FalkorDB version
   change): `export.json` holds every note and fact in plain text. Re-adding the notes through
   `remember` rebuilds the graph, slowly, because it runs the extraction again.

Try a restore once on a spare machine or scratch containers before you need it.

## Limits

- Encryption is done in memory (the age library's passphrase mode is not streaming), so a backup
  over 1 GiB is refused with a clear message. A personal graph is far below that.
- Only the memory graph is backed up. Your `.env`, secret URL paths, the OpenAI key and the
  Cloudflare tunnel settings are not: keep those in your password manager.
- Losing `BACKUP_PASSPHRASE` makes encrypted backups unreadable. There is no recovery.
