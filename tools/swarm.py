#!/usr/bin/env python3
"""Run the advisory swarm unattended: keep every agent alive and say plainly when one is not.

    tools/swarm.py run                 # stay in the foreground; Ctrl-C stops everything it started
    tools/swarm.py status              # one screen: is each agent alive, is the recording current

Advisory only. Nothing started here sends a game action or calls a metered endpoint.

What it runs, all against one history database:

  always on (restarted with backoff if they exit)
    recorder   tools/history.py record          the stream plus free public feeds, every tick
    watch      tools/treasury.py watch          money warnings, adopted rules, market alerts

  on a timer (each run has a time limit; a failure is logged and the next run still happens)
    learn      tools/learn.py fit               re-measure our own numbers
    explore    tools/explore.py sweep --post    explorer agents, best probes into the proposal queue
    bets       tools/advise.py bets             sized, ranked expansion bets into the proposal queue
    postmortem tools/postmortem.py auto         on a new loss: investigate, replay the rules, adopt those that pass
    finance    tools/finance.py plan            risk posture and what to fund now
    durable    tools/di.py sync                 undertaking, rules and current facts into the Durable Intelligence project

Every 30 seconds it writes `swarm_status.json` next to the database: each agent's state, restart
count, last exit code, the newest recorded tick and how many seconds old it is. A recording more than
`--stale-seconds` old is the sign that something is wrong even if every process is alive, so the
recorder is restarted when that happens.
"""
from __future__ import annotations

import argparse
import calendar
import json
import os
import signal
import sqlite3
import subprocess
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional

ROOT = Path(__file__).resolve().parent.parent
PY = sys.executable
STATUS_EVERY_S = 30.0
MAX_BACKOFF_S = 60.0
LOG_MAX_BYTES = 20_000_000


@dataclass
class Service:
    """A process that should always be running."""
    name: str
    argv: List[str]
    proc: Optional[subprocess.Popen] = None
    starts: int = 0
    last_exit: Optional[int] = None
    started_at: float = 0.0
    next_start: float = 0.0
    backoff_s: float = 1.0

    @property
    def restarts(self) -> int:
        return max(0, self.starts - 1)


@dataclass
class Job:
    """A command run to completion on a timer."""
    name: str
    argv: List[str]
    every_s: float
    timeout_s: float
    first_after_s: float = 0.0
    proc: Optional[subprocess.Popen] = None
    started_at: float = 0.0
    next_run: float = 0.0
    runs: int = 0
    failures: int = 0
    last_exit: Optional[int] = None
    last_seconds: float = 0.0
    last_finished: float = 0.0
    history: List[int] = field(default_factory=list)


def _log_path(log_dir: Path, name: str) -> Path:
    path = log_dir / f"{name}.log"
    if path.exists() and path.stat().st_size > LOG_MAX_BYTES:       # keep one old copy, never fill the disk
        path.replace(log_dir / f"{name}.log.1")
    return path


def _spawn(argv: List[str], log_dir: Path, name: str, env: Dict[str, str]) -> subprocess.Popen:
    log = open(_log_path(log_dir, name), "ab", buffering=0)
    log.write(f"\n--- {time.strftime('%Y-%m-%d %H:%M:%S')} start: {' '.join(argv)}\n".encode())
    try:
        return subprocess.Popen(argv, cwd=str(ROOT), stdout=log, stderr=subprocess.STDOUT, env=env,
                                start_new_session=True)
    finally:
        log.close()


def _stop(proc: Optional[subprocess.Popen], grace_s: float = 5.0) -> None:
    if proc is None or proc.poll() is not None:
        return
    try:
        os.killpg(proc.pid, signal.SIGTERM)
        proc.wait(timeout=grace_s)
    except subprocess.TimeoutExpired:
        os.killpg(proc.pid, signal.SIGKILL)
        proc.wait(timeout=grace_s)
    except ProcessLookupError:
        pass


def recording(db_path: str) -> Dict[str, Any]:
    """Newest recorded tick and how old the newest packet is, read without blocking the recorder."""
    if not Path(db_path).exists():
        return {"last_tick": None, "age_s": None, "error": "no database yet"}
    try:
        conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=2.0)
        try:
            row = conn.execute("SELECT MAX(tick), MAX(received_at) FROM stream_packets").fetchone()
        finally:
            conn.close()
    except sqlite3.Error as e:
        return {"last_tick": None, "age_s": None, "error": str(e)}
    age: Optional[float] = None
    if row[1] is not None:
        try:    # SQLite CURRENT_TIMESTAMP is UTC, "YYYY-MM-DD HH:MM:SS"
            age = max(0.0, time.time() - calendar.timegm(time.strptime(str(row[1])[:19], "%Y-%m-%d %H:%M:%S")))
        except ValueError:
            age = None
    return {"last_tick": row[0], "age_s": age}


def read_env_file(path: Optional[str]) -> Dict[str, str]:
    """KEY=value lines, with or without `export` and quotes. Values are never printed or logged."""
    out: Dict[str, str] = {}
    if not path or not Path(path).exists():
        return out
    for line in Path(path).read_text().splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.removeprefix("export ").split("=", 1)
        out[key.strip()] = value.strip().strip('"').strip("'")
    return out


def build(args: argparse.Namespace) -> tuple:
    db = ["--db", args.db]
    services = [
        Service("recorder", [PY, "tools/history.py", *db, "record", "--every-ticks", str(args.sample_every_ticks)]),
        Service("watch", [PY, "tools/treasury.py", *db, "watch", "--interval", str(args.watch_interval)]),
    ]
    jobs = [
        Job("learn", [PY, "tools/learn.py", *db, "fit"], args.learn_every, 120.0, first_after_s=20.0),
        Job("explore", [PY, "tools/explore.py", *db, "sweep", "--post"], args.explore_every, 180.0, first_after_s=40.0),
        Job("bets", [PY, "tools/advise.py", *db, "bets"], args.bets_every, 240.0, first_after_s=60.0),
        Job("postmortem", [PY, "tools/postmortem.py", *db, "auto", "--adopt-passing",
                           "--max-model-calls", str(args.postmortem_model_calls)],
            args.postmortem_every, 300.0, first_after_s=90.0),
        Job("finance", [PY, "tools/finance.py", *db, "plan"], args.bets_every, 180.0, first_after_s=75.0),
        Job("durable", [PY, "tools/di.py", *db, "sync"], args.durable_every, 120.0, first_after_s=120.0),
    ]
    return services, [j for j in jobs if j.every_s > 0]


def write_status(path: Path, services: List[Service], jobs: List[Job], rec: Dict[str, Any], stale_s: float,
                 started: float) -> Dict[str, Any]:
    now = time.time()
    problems = [f"{s.name} is not running" for s in services if s.proc is None or s.proc.poll() is not None]
    if rec.get("age_s") is None or rec["age_s"] > stale_s:
        problems.append(f"recording is stale ({rec.get('age_s')} s old)" if rec.get("age_s") is not None
                        else f"recording unreadable: {rec.get('error', 'no packets yet')}")
    problems += [f"{j.name} failed its last {len(j.history)} runs" for j in jobs
                 if len(j.history) >= 3 and all(c != 0 for c in j.history[-3:])]
    status = {
        "updated": time.strftime("%Y-%m-%d %H:%M:%S"), "uptime_s": round(now - started), "pid": os.getpid(),
        "healthy": not problems, "problems": problems, "recording": rec,
        "services": {s.name: {"alive": s.proc is not None and s.proc.poll() is None, "pid": s.proc.pid if s.proc else None,
                              "restarts": s.restarts, "last_exit": s.last_exit,
                              "up_s": round(now - s.started_at) if s.started_at else 0} for s in services},
        "jobs": {j.name: {"runs": j.runs, "failures": j.failures, "last_exit": j.last_exit,
                          "last_seconds": round(j.last_seconds, 1), "running": j.proc is not None,
                          "next_in_s": max(0, round(j.next_run - now))} for j in jobs},
    }
    tmp = path.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(status, indent=2))
    os.replace(tmp, path)
    return status


def cmd_run(args: argparse.Namespace) -> int:
    log_dir = Path(args.log_dir)
    log_dir.mkdir(parents=True, exist_ok=True)
    status_path = Path(args.status_file or (Path(args.db).resolve().parent / "swarm_status.json"))
    env = dict(os.environ, PYTHONUNBUFFERED="1")
    env.update(read_env_file(args.env_file))     # the file wins over whatever the launching shell exported
    services, jobs = build(args)
    started = time.time()
    for j in jobs:
        j.next_run = started + j.first_after_s
    stopping = {"now": False}

    def on_signal(signum: int, _frame: Any) -> None:
        stopping["now"] = True

    signal.signal(signal.SIGTERM, on_signal)
    signal.signal(signal.SIGINT, on_signal)
    last_status, last_stale_restart = 0.0, 0.0
    print(f"swarm: {len(services)} services, {len(jobs)} timed jobs; status in {status_path}; logs in {log_dir}", flush=True)
    try:
        while not stopping["now"] and (not args.max_seconds or time.time() - started < args.max_seconds):
            now = time.time()
            for s in services:
                if s.proc is not None and s.proc.poll() is not None:
                    s.last_exit, s.proc = s.proc.returncode, None
                    ran_for = now - s.started_at
                    s.backoff_s = 1.0 if ran_for > 120 else min(MAX_BACKOFF_S, s.backoff_s * 2)   # a long run resets the backoff
                    s.next_start = now + s.backoff_s
                    print(f"swarm: {s.name} exited with {s.last_exit} after {ran_for:.0f}s; restart in {s.backoff_s:.0f}s", flush=True)
                if s.proc is None and now >= s.next_start:
                    s.proc, s.started_at = _spawn(s.argv, log_dir, s.name, env), now
                    s.starts += 1
            for j in jobs:
                if j.proc is not None:
                    code = j.proc.poll()
                    if code is None and now - j.started_at > j.timeout_s:
                        _stop(j.proc)
                        code = -9
                    if code is not None:
                        j.proc, j.last_exit, j.last_seconds, j.last_finished = None, code, now - j.started_at, now
                        j.runs += 1
                        j.failures += int(code != 0)
                        j.history = (j.history + [code])[-5:]
                        j.next_run = now + j.every_s
                        if code != 0:
                            print(f"swarm: job {j.name} exited with {code} after {j.last_seconds:.0f}s", flush=True)
                elif now >= j.next_run:
                    j.proc, j.started_at = _spawn(j.argv, log_dir, j.name, env), now
            if now - last_status >= STATUS_EVERY_S:
                rec = recording(args.db)
                status = write_status(status_path, services, jobs, rec, args.stale_seconds, started)
                last_status = now
                stale = rec.get("age_s") is not None and rec["age_s"] > args.stale_seconds
                recorder = services[0]
                if stale and recorder.proc is not None and now - recorder.started_at > args.stale_seconds \
                        and now - last_stale_restart > 2 * args.stale_seconds:
                    print(f"swarm: recording is {rec['age_s']:.0f}s old with the recorder alive; restarting it", flush=True)
                    _stop(recorder.proc)
                    last_stale_restart = now
                if status["problems"]:
                    print("swarm: " + "; ".join(status["problems"]), flush=True)
            time.sleep(1.0)
    finally:
        for s in services:
            _stop(s.proc)
        for j in jobs:
            _stop(j.proc)
        print("swarm: stopped everything it started", flush=True)
    return 0


def cmd_status(args: argparse.Namespace) -> int:
    path = Path(args.status_file or (Path(args.db).resolve().parent / "swarm_status.json"))
    if not path.exists():
        print(f"no status file at {path}: the swarm has not run here")
        return 2
    st = json.loads(path.read_text())
    try:
        age = time.time() - time.mktime(time.strptime(st["updated"], "%Y-%m-%d %H:%M:%S"))
    except (KeyError, ValueError):
        age = float("inf")
    if args.json:
        print(json.dumps(dict(st, status_age_s=round(age))))
    else:
        rec = st.get("recording", {})
        print(f"swarm {'HEALTHY' if st.get('healthy') and age < 120 else 'NOT HEALTHY'}  "
              f"(status written {age:.0f}s ago, up {st.get('uptime_s', 0) // 60} min)")
        print(f"  recording: tick {rec.get('last_tick')}, newest packet {rec.get('age_s') and round(rec['age_s'])}s old")
        for name, s in st.get("services", {}).items():
            print(f"  {name:<9} {'alive' if s['alive'] else 'DOWN '}  restarts {s['restarts']}  last exit {s['last_exit']}")
        for name, j in st.get("jobs", {}).items():
            print(f"  {name:<9} runs {j['runs']}  failures {j['failures']}  last {j['last_seconds']}s  next in {j['next_in_s']}s")
        for p in st.get("problems", []):
            print(f"  PROBLEM: {p}")
        if age >= 120:
            print("  PROBLEM: the status file is old, so the swarm runner itself is not running")
    return 0 if st.get("healthy") and age < 120 else 1


def main(argv: Optional[List[str]] = None) -> int:
    p = argparse.ArgumentParser(description="Run the advisory swarm unattended (advisory; never sends actions)")
    p.add_argument("--db", default=str(ROOT / "history.db"))
    p.add_argument("--status-file", default=None, help="Default: swarm_status.json next to the database")
    p.add_argument("--json", action="store_true")
    sub = p.add_subparsers(dest="cmd", required=True)
    r = sub.add_parser("run", help="Start every agent and keep it alive")
    r.add_argument("--log-dir", default=str(ROOT / "agent_logs" / "swarm"))
    r.add_argument("--sample-every-ticks", type=int, default=10)
    r.add_argument("--watch-interval", type=int, default=30)
    r.add_argument("--learn-every", type=float, default=900.0, help="Seconds between learner fits (0 = off)")
    r.add_argument("--explore-every", type=float, default=600.0, help="Seconds between explorer sweeps (0 = off)")
    r.add_argument("--bets-every", type=float, default=600.0, help="Seconds between bet rankings (0 = off)")
    r.add_argument("--postmortem-every", type=float, default=300.0,
                   help="Seconds between checks for a new loss to investigate (0 = off)")
    r.add_argument("--postmortem-model-calls", type=int, default=4, help="Automatic Claude calls allowed in total")
    r.add_argument("--durable-every", type=float, default=600.0,
                   help="Seconds between Durable Intelligence syncs (0 = off; skipped if no credentials)")
    r.add_argument("--stale-seconds", type=float, default=90.0, help="Recording older than this is a problem")
    r.add_argument("--env-file", default=str(ROOT / ".env"), help="Token and company id for the agents (never logged)")
    r.add_argument("--max-seconds", type=float, default=0.0, help="Stop after this long (0 = run until stopped)")
    r.set_defaults(fn=cmd_run)
    sub.add_parser("status", help="Is the swarm alive and the recording current").set_defaults(fn=cmd_status)
    args = p.parse_args(argv)
    return int(args.fn(args))


if __name__ == "__main__":
    raise SystemExit(main())
