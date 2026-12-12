"""Make the ground-segment SQLite file survive container restarts.

On Azure the DB lives inside the container (``DB_PATH`` default), and no storage is mounted
(``/status`` reports ``storage_account: null``). Every new revision therefore boots with an empty
database: open workflows, asset leases, the stream cursor and the journal are all gone.

Fix in two parts:
1. Mount an Azure Files share into the Container App (see ``docs/DURABLE_SWARM.md``) and set
   ``DURABLE_CHECKPOINT_DIR`` to the mount path.
2. ``restore_if_missing`` runs once at boot; ``Checkpointer.maybe_checkpoint`` runs every tick and
   copies the live DB to the share every ``every_ticks`` ticks using SQLite's online backup API, which
   is safe while WAL writers are active. SQLite is not put directly on the SMB share because SMB file
   locking breaks WAL mode.
"""
from __future__ import annotations

import logging
import os
import shutil
import sqlite3
from pathlib import Path
from typing import Optional

log = logging.getLogger(__name__)

SNAPSHOT_NAME = "ground_segment.snapshot.db"


def restore_if_missing(db_path: str, checkpoint_dir: Optional[str]) -> bool:
    """Copy the last snapshot into place if the local DB does not exist yet. Returns True if restored."""
    if not checkpoint_dir:
        return False
    snap = Path(checkpoint_dir) / SNAPSHOT_NAME
    if Path(db_path).exists() or not snap.exists():
        return False
    Path(db_path).parent.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(snap, db_path)
    log.warning("Restored ground-segment DB from %s", snap)
    return True


class Checkpointer:
    def __init__(self, conn: sqlite3.Connection, checkpoint_dir: Optional[str], every_ticks: int = 8) -> None:
        self.conn = conn
        self.dir = Path(checkpoint_dir) if checkpoint_dir else None
        self.every = max(1, every_ticks)
        self.last_tick = -10**9

    @classmethod
    def from_env(cls, conn: sqlite3.Connection) -> "Checkpointer":
        return cls(conn, os.environ.get("DURABLE_CHECKPOINT_DIR") or None,
                   int(os.environ.get("DURABLE_CHECKPOINT_EVERY_TICKS", "8")))

    def maybe_checkpoint(self, tick: int) -> bool:
        """Periodic snapshot: at most one every ``every_ticks`` ticks."""
        if self.dir is None or tick - self.last_tick < self.every:
            return False
        return self.checkpoint(tick)

    def checkpoint(self, tick: int) -> bool:
        """Snapshot now. The engine calls this after every grant and every sent batch, so a restart
        never restores a database that has forgotten a workflow or a send."""
        if self.dir is None:
            return False
        self.dir.mkdir(parents=True, exist_ok=True)
        tmp = self.dir / (SNAPSHOT_NAME + ".tmp")
        dest = sqlite3.connect(str(tmp))
        try:
            self.conn.backup(dest)
        finally:
            dest.close()
        os.replace(tmp, self.dir / SNAPSHOT_NAME)  # atomic: a crash mid-copy never leaves a torn snapshot
        self.last_tick = tick
        return True
