"""Automatic backups: a timestamped zip of the SQLite database plus uploaded files.

- The database is copied with SQLite's online backup API (``sqlite3.Connection.backup``),
  which gives a consistent snapshot even while gunicorn workers are writing (WAL mode).
- Uploads: ``app/uploads`` (order files, job files, signed quotes, gallery, document
  versions) and ``app/static/uploads`` (logo). Stored in the zip under ``uploads/`` and
  ``static_uploads/``.
- Zips go into ``BACKUP_DIR`` (app config or environment variable), defaulting to
  ``instance/backups`` — inside the Docker bind mount ``./data/instance``.
- Only the newest N zips are kept (Settings → Data Export, default 14).

Encrypted settings (SMTP password, Stripe keys, 2FA secrets) stay encrypted in the
copy: restoring needs the same ``FIELD_ENCRYPTION_KEY`` / ``SECRET_KEY``.

Run with ``flask backup`` (nightly via cron — see README) or "Back up now" in Settings.
"""
import os
import re
import secrets
import sqlite3
import tempfile
import zipfile
from datetime import datetime

from flask import current_app

from app import db, instance_dir

BACKUP_PREFIX = '3dpms-backup-'
BACKUP_NAME_RE = re.compile(r'^3dpms-backup-\d{8}-\d{6}(?:-\d{1,3})?\.zip$')
DEFAULT_KEEP = 14


class BackupError(Exception):
    pass


def backups_dir(app=None):
    app = app or current_app
    path = app.config.get('BACKUP_DIR') or os.environ.get('BACKUP_DIR') or os.path.join(instance_dir, 'backups')
    os.makedirs(path, exist_ok=True)
    return path


def _upload_roots(app):
    return [
        ('uploads', app.config.get('BACKUP_UPLOADS_DIR') or os.path.join(app.root_path, 'uploads')),
        ('static_uploads', app.config.get('BACKUP_STATIC_UPLOADS_DIR') or os.path.join(app.root_path, 'static', 'uploads')),
    ]


def _sqlite_path():
    url = db.engine.url
    if url.get_backend_name() != 'sqlite' or not url.database or url.database == ':memory:':
        raise BackupError('Built-in backups only support the SQLite database. '
                          'For Postgres, use pg_dump instead.')
    return url.database


def _snapshot_sqlite(src_path, dest_path):
    src = sqlite3.connect(src_path)
    try:
        dest = sqlite3.connect(dest_path)
        try:
            src.backup(dest)
        finally:
            dest.close()
    finally:
        src.close()


def _unused_name(directory, now):
    base = f'{BACKUP_PREFIX}{now:%Y%m%d-%H%M%S}'
    name = f'{base}.zip'
    n = 1
    while os.path.exists(os.path.join(directory, name)):
        name = f'{base}-{n}.zip'
        n += 1
    return name


def create_backup(app=None, keep=None):
    """Write a new backup zip and prune old ones. Returns the new zip's file name."""
    app = app or current_app
    directory = backups_dir(app)
    db_path = _sqlite_path()

    fd, snapshot = tempfile.mkstemp(suffix='.db', dir=directory)
    os.close(fd)
    partial = os.path.join(directory, f'.partial-{secrets.token_hex(6)}.zip')
    try:
        _snapshot_sqlite(db_path, snapshot)
        with zipfile.ZipFile(partial, 'w', zipfile.ZIP_DEFLATED) as zf:
            zf.write(snapshot, 'app.db')
            for arc_root, root in _upload_roots(app):
                if not os.path.isdir(root):
                    continue
                for dirpath, dirnames, filenames in os.walk(root):
                    dirnames.sort()
                    for filename in sorted(filenames):
                        full = os.path.join(dirpath, filename)
                        rel = os.path.relpath(full, root)
                        zf.write(full, f'{arc_root}/{rel}'.replace(os.sep, '/'))
        name = _unused_name(directory, datetime.utcnow())
        os.replace(partial, os.path.join(directory, name))
    finally:
        for leftover in (snapshot, partial):
            if os.path.exists(leftover):
                os.remove(leftover)

    if keep is None:
        from app.helpers import get_business_settings
        keep = get_business_settings().backup_keep_count or DEFAULT_KEEP
    prune_backups(keep, app)
    return name


def list_backups(app=None):
    """[{name, size, created_at}] newest first. Only files named like our backups."""
    directory = backups_dir(app)
    out = []
    for name in os.listdir(directory):
        if not BACKUP_NAME_RE.match(name):
            continue
        full = os.path.join(directory, name)
        if os.path.isfile(full):
            out.append({'name': name, 'size': os.path.getsize(full),
                        'created_at': datetime.utcfromtimestamp(os.path.getmtime(full))})
    # Names sort chronologically (UTC timestamp, then collision suffix).
    out.sort(key=lambda b: _sort_key(b['name']), reverse=True)
    return out


def _sort_key(name):
    stem = name[len(BACKUP_PREFIX):-len('.zip')]
    parts = stem.split('-')
    return (parts[0], parts[1], int(parts[2]) if len(parts) > 2 else 0)


def prune_backups(keep, app=None):
    """Delete all but the newest ``keep`` backups. Returns the deleted names."""
    keep = max(int(keep), 1)
    directory = backups_dir(app)
    removed = []
    for b in list_backups(app)[keep:]:
        os.remove(os.path.join(directory, b['name']))
        removed.append(b['name'])
    return removed


def backup_path(name, app=None):
    """Absolute path of an existing backup, or None. Rejects anything that isn't a
    plain backup file name, so this can't be used to read other files."""
    if not name or not BACKUP_NAME_RE.match(name):
        return None
    directory = os.path.realpath(backups_dir(app))
    full = os.path.realpath(os.path.join(directory, name))
    if os.path.dirname(full) != directory or not os.path.isfile(full):
        return None
    return full
