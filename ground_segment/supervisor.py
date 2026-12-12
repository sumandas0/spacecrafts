"""Single-Process Async Supervisor: WS Ingestor + 1 Hz Reflex Loop + Mission Control Dashboard."""
from __future__ import annotations

import asyncio
import logging
import os
import signal

import uvicorn

from .safety_net import SafetyNetClient
from .config import GroundConfig
from .dashboard import create_dashboard_app
from . import persistence
from .db import GroundDB
from .fast_loop import DeterministicFastLoop
from .ingestor import StreamIngestor

logging.basicConfig(
    level=logging.INFO,
    format='{"ts":"%(asctime)s","level":"%(levelname)s","logger":"%(name)s","msg":"%(message)s"}',
)
log = logging.getLogger("spacerace.supervisor")


async def run_supervisor(config: GroundConfig) -> None:
    await persistence.restore_snapshot(config)
    # No-op unless DURABLE_CHECKPOINT_DIR is set: put the last snapshot back if this container has no database yet.
    from .durable.checkpoint import restore_if_missing
    restore_if_missing(config.db_path, os.environ.get("DURABLE_CHECKPOINT_DIR") or None)
    db = GroundDB(config.db_path)
    client = SafetyNetClient(config, db)
    ingestor = StreamIngestor(config, db, client)
    fast_loop = DeterministicFastLoop(config, db, client)
    app = create_dashboard_app(db, ingestor, config=config)

    # Bootstrap Day-0 plan (retried cleanly if match server is still booting)
    for attempt in range(5):
        try:
            await fast_loop.bootstrap()
            break
        except Exception as exc:
            log.warning("Bootstrap attempt %d failed (%s); retrying in 2s", attempt + 1, exc)
            await asyncio.sleep(2.0)

    uv_config = uvicorn.Config(
        app, host=config.dashboard_host, port=config.dashboard_port, log_level="warning"
    )
    server = uvicorn.Server(uv_config)

    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            loop.add_signal_handler(sig, lambda: (ingestor.stop(), fast_loop.stop(), setattr(server, "should_exit", True)))
        except NotImplementedError:
            pass

    tasks = [
        asyncio.create_task(ingestor.run_forever(), name="ingestor"),
        asyncio.create_task(fast_loop.run_forever(), name="fast_loop"),
        asyncio.create_task(server.serve(), name="dashboard"),
    ]
    snapshot_task = asyncio.create_task(persistence.run_snapshot_loop(config), name="db_snapshot") if persistence.enabled(config) else None
    try:
        await asyncio.gather(*tasks)
    finally:
        if snapshot_task is not None:
            snapshot_task.cancel()
            try:
                await persistence.upload_snapshot(config)  # final state for the next revision
            except Exception as exc:
                log.warning("Final DB snapshot upload failed: %s", exc)
        await client.close()
        db.close()


def main() -> None:
    asyncio.run(run_supervisor(GroundConfig.from_env()))


if __name__ == "__main__":
    main()
