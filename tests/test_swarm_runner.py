"""The unattended runner: restarts a dead service, runs timed jobs, reports stale recordings."""
from __future__ import annotations

import json
import sqlite3
import sys
import time
from pathlib import Path
from typing import Any

from tools import swarm


def test_runner_restarts_services_runs_jobs_and_writes_status(tmp_path: Path, monkeypatch: Any) -> None:
    db = tmp_path / "history.db"
    conn = sqlite3.connect(str(db))
    conn.execute("CREATE TABLE stream_packets (tick INTEGER, received_at TEXT DEFAULT CURRENT_TIMESTAMP)")
    conn.execute("INSERT INTO stream_packets (tick) VALUES (4000)")
    conn.commit()
    conn.close()
    (tmp_path / ".env").write_text('export SWARM_TEST_VALUE="from-file"\n# comment\n')
    marker = tmp_path / "job-ran"

    def build(args: Any) -> tuple:
        return ([swarm.Service("dies", [sys.executable, "-c", "import sys; sys.exit(3)"]),
                 swarm.Service("lives", [sys.executable, "-c", "import time; time.sleep(60)"])],
                [swarm.Job("job", [sys.executable, "-c",
                                   f"import os, pathlib; pathlib.Path({str(marker)!r}).write_text(os.environ['SWARM_TEST_VALUE'])"],
                           every_s=100.0, timeout_s=20.0)])

    monkeypatch.setattr(swarm, "build", build)
    monkeypatch.setattr(swarm, "STATUS_EVERY_S", 1.0)
    monkeypatch.setenv("SWARM_TEST_VALUE", "from-shell")
    status_file = tmp_path / "status.json"
    assert swarm.main(["--db", str(db), "--status-file", str(status_file), "run", "--log-dir", str(tmp_path / "logs"),
                       "--env-file", str(tmp_path / ".env"), "--max-seconds", "5"]) == 0
    st = json.loads(status_file.read_text())
    assert st["services"]["dies"]["restarts"] >= 1 and st["services"]["dies"]["last_exit"] == 3
    assert st["services"]["lives"]["restarts"] == 0
    assert st["jobs"]["job"]["runs"] == 1 and st["jobs"]["job"]["failures"] == 0
    assert marker.read_text() == "from-file"                      # the env file wins over the shell
    assert st["recording"]["last_tick"] == 4000 and st["recording"]["age_s"] < 60
    assert (tmp_path / "logs" / "dies.log").exists()


def test_stale_or_missing_recording_is_a_problem(tmp_path: Path, capsys: Any) -> None:
    assert swarm.recording(str(tmp_path / "none.db"))["error"] == "no database yet"
    db = tmp_path / "history.db"
    conn = sqlite3.connect(str(db))
    conn.execute("CREATE TABLE stream_packets (tick INTEGER, received_at TEXT)")
    conn.execute("INSERT INTO stream_packets VALUES (10, '2020-01-01 00:00:00')")
    conn.commit()
    conn.close()
    rec = swarm.recording(str(db))
    assert rec["last_tick"] == 10 and rec["age_s"] > 1e6
    st = swarm.write_status(tmp_path / "s.json", [], [], rec, 90.0, time.time())
    assert not st["healthy"] and "stale" in st["problems"][0]
    assert swarm.main(["--db", str(db), "--status-file", str(tmp_path / "s.json"), "status"]) == 1
    assert "NOT HEALTHY" in capsys.readouterr().out
    assert swarm.main(["--db", str(db), "--status-file", str(tmp_path / "missing.json"), "status"]) == 2
