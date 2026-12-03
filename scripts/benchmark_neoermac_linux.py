"""Disposable #87 Gunicorn benchmark under a Linux cgroup v2 scope."""
import argparse
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
import json
from datetime import timezone
import os
from pathlib import Path
import socket
from socketserver import ThreadingTCPServer
import statistics
import subprocess
import sys
from threading import Lock, Thread
import time
from urllib.parse import urlencode
from uuid import uuid4

import requests
from flask import g, has_request_context
from sqlalchemy import event
from sqlalchemy.engine import make_url

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from scripts.benchmark_neoermac_snapshot import MIB, WireRelay, WARM_VIEWER_TABLES
from tests import test_neoermac_snapshot_pilot as fixture
from app.extensions import db
from app.models import SortDateMission
from app.services.operational_snapshots import FileSnapshotStore

KEYS = ("sql", "projection_sql", "other_sql", "checkouts", "physical_connections", "publications")
INTERVAL = 5


def application():
    app = fixture.make_app(os.environ["NEO87_BENCH_URL"], os.environ["NEO87_BENCH_SCHEMA"],
                           pilot=os.environ.get("NEO87_BENCH_DIRECTORY") or None)
    app.config["NEOERMAC_PILOT_REBUILD_INTERVAL"] = int(os.environ.get("NEO87_BENCH_REBUILD_INTERVAL", "0"))

    def count(name):
        if has_request_context():
            values = g.setdefault("bench", Counter())
            values[name] += 1

    with app.app_context():
        @event.listens_for(db.engine, "before_cursor_execute")
        def sql(conn, cursor, statement, parameters, context, many):
            count("sql")
            count("projection_sql" if any(table in statement.lower() for table in WARM_VIEWER_TABLES)
                  else "other_sql")

        @event.listens_for(db.engine, "checkout")
        def checkout(*args):
            count("checkouts")

        @event.listens_for(db.engine, "connect")
        def connect(*args):
            count("physical_connections")

    original = FileSnapshotStore._atomic

    def measured_replace(self, path, data):
        original(self, path, data)
        if path.suffix == ".snapshot":
            count("publications")

    FileSnapshotStore._atomic = measured_replace

    @app.after_request
    def instrument(response):
        for key, value in g.get("bench", {}).items():
            response.headers["X-Neo87-" + key.replace("_", "-")] = str(value)
        return response

    return app


def measure_cgroup(path):
    cpu = dict(line.split() for line in (path / "cpu.stat").read_text().splitlines())
    return int(cpu["usage_usec"]) / 1e6, int((path / "memory.current").read_text())


def free_port():
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        return listener.getsockname()[1]


def wait_started(process, base, unit):
    for _ in range(120):
        if process.poll() is not None:
            raise RuntimeError("Gunicorn failed to launch. Check its trial log.")
        try:
            with requests.get(base + "/robots.txt", timeout=0.5, allow_redirects=False):
                pass
        except requests.RequestException:
            time.sleep(0.25)
            continue
        group = subprocess.check_output(["systemctl", "show", "-p", "ControlGroup", "--value", unit],
                                        text=True).strip()
        if group:
            path = Path("/sys/fs/cgroup") / group.lstrip("/")
            if (path / "cpu.max").read_text().strip() != "50000 100000":
                raise RuntimeError("CPU cgroup quota must be 0.5 cores.")
            if int((path / "memory.max").read_text()) != 512 * MIB:
                raise RuntimeError("Memory cgroup quota must be 512 MiB.")
            return path
    raise TimeoutError("Gunicorn failed its loopback startup check.")


def exercise(app, base, path, relay, viewers, duration, burst, display_edit, burst_count):
    cookies = []
    for index in range(viewers):
        client = app.test_client()
        fixture.set_session(app, client, index % 10)
        name = app.config["SESSION_COOKIE_NAME"]
        cookies.append({name: client.get_cookie(name).value})
    revisions, options = ["initial"] * viewers, [{} for _ in range(viewers)]

    def send(index, scheduled):
        # Deterministic offsets avoid an unrealistic synchronized 100-viewer burst.
        time.sleep(max(0, scheduled + (index * 37 % 100) / 100 - time.monotonic()))
        screen = ("view-outbound" if display_edit and index == 0
                  else fixture.SCREENS[index % len(fixture.SCREENS)])
        url = base + fixture.state_path(screen, revisions[index])
        args = urlencode(options[index])
        if args and len(url + args) < 12000:
            url += "&" + args
        start = time.monotonic()
        with requests.get(url, cookies=cookies[index], timeout=15) as reply:
            finish = time.monotonic()
            body = reply.json() if reply.ok else {}
            revisions[index] = body.get("revision", revisions[index])
            if body.get("row_manifest"):
                options[index]["rows"] = json.dumps(body["row_manifest"], separators=(",", ":"))
            if body.get("common_version"):
                options[index]["common"] = body["common_version"]
            counts = {key: int(reply.headers.get("X-Neo87-" + key.replace("_", "-"), 0)) for key in KEYS}
            return (counts, finish - start, finish, len(reply.content), reply.status_code,
                    bool(body.get("changed")), probe is not None and probe.encode() in reply.content,
                    bool(body.get("publication_pending")))

    def wire():
        with relay.guard:
            return relay.counts.copy()

    def edit(*, last_burst_edit=False):
        with app.app_context():
            row = SortDateMission.query.filter(
                SortDateMission.flight_number.in_(("UPS8700", "ALT8700", "END8700"))).one()
            if display_edit:
                row.flight_number = ("END8700" if last_burst_edit else
                                     "ALT8700" if row.flight_number == "UPS8700" else "UPS8700")
                expected = row.flight_number
            else:
                row.ramp_load_completed_at_utc = (None if row.ramp_load_completed_at_utc else
                                                 fixture.OPEN.astimezone(timezone.utc).replace(tzinfo=None))
                expected = None
            db.session.commit()
        return time.monotonic(), expected

    def burst_edits():
        nonlocal edit_at
        for _ in range(burst_count - 1):
            time.sleep(1)
            edit()
        time.sleep(1)
        edit_at, _ = edit(last_burst_edit=True)

    rounds, latencies, freshness, memory = [], [], [], []
    with ThreadPoolExecutor(max_workers=viewers) as pool, ThreadPoolExecutor(max_workers=1) as writer:
        origin = time.monotonic()
        first_cpu, first_mem = measure_cgroup(path)
        first_wire = wire()
        memory.append(first_mem)
        edit_at, probe = None, "END8700" if burst and display_edit else None
        for tick in range(duration // INTERVAL):
            scheduled = origin + tick * INTERVAL
            time.sleep(max(0, scheduled - time.monotonic()))
            if burst and tick == 1:
                burst_work = writer.submit(burst_edits)
            elif not burst and tick == duration // (2 * INTERVAL):
                edit_at, probe = edit()
            before_wire = wire()
            round_cpu, observed = measure_cgroup(path)
            results = list(pool.map(send, range(viewers), [scheduled] * viewers))
            after_cpu, after_memory = measure_cgroup(path)
            memory.extend((observed, after_memory))
            counts = Counter()
            for counters, latency, finish, length, status, changed, observed, pending in results:
                counts.update(counters)
                latencies.append(latency)
                if edit_at is not None and changed and (observed or not display_edit):
                    freshness.append(finish - edit_at)
            rounds.append(dict(counts, tick=tick,
                http=len(results), body_bytes=sum(row[3] for row in results),
                status=dict(Counter(row[4] for row in results)), changed=sum(row[5] for row in results),
                publication_pending=sum(row[7] for row in results),
                round_cpu_sec=after_cpu - round_cpu,
                **(wire() - before_wire)))
        time.sleep(max(0, origin + duration - time.monotonic()))
        last_cpu, end_memory = measure_cgroup(path)
        delta_wire = wire() - first_wire
        elapsed = time.monotonic() - origin
        if burst:
            burst_work.result()
    memory.append(end_memory)
    latencies.sort()
    return dict(wall_sec=elapsed, cpu_sec=last_cpu-first_cpu,
                cpu_pct_of_quota=(last_cpu-first_cpu) / elapsed * 200,
                mean_memory_mib=statistics.mean(memory)/MIB, max_sampled_memory_mib=max(memory)/MIB,
                peak_cgroup_memory_mib=int((path / "memory.peak").read_text())/MIB,
                p50_ms=1000*statistics.median(latencies),
                p95_ms=1000*latencies[min(len(latencies)-1, int(len(latencies)*0.95))],
                last_changed_response_sec=max(freshness, default=None), changed_responses_after_edit=len(freshness),
                writer_edits=burst_count if burst else 1,
                rounds=rounds, **delta_wire)


def trial(app, schema, directory, viewers, pilot, duration, logs, rebuild_interval, burst, display_edit, burst_count):
    relay = ThreadingTCPServer(("127.0.0.1", 0), WireRelay)
    url = make_url(fixture.URI)
    relay.target = ("127.0.0.1", url.port)
    relay.counts, relay.guard = Counter(), Lock()
    relay.daemon_threads = True
    Thread(target=relay.serve_forever, daemon=True).start()
    proxied = url.set(port=relay.server_address[1]).render_as_string(hide_password=False)
    mode = "pilot" if pilot else "baseline"
    unit = f"neo87-er-{uuid4().hex[:8]}.scope"
    port = free_port()
    base = f"http://127.0.0.1:{port}"
    env = {**os.environ, "NEO87_BENCH_URL": proxied, "NEO87_BENCH_SCHEMA": schema,
           "NEO87_BENCH_DIRECTORY": str(directory) if pilot else "",
           "NEO87_BENCH_REBUILD_INTERVAL": str(rebuild_interval)}
    command = ["systemd-run", "--scope", "--quiet", "--unit", unit, "-p", "CPUQuota=50%", "-p", "MemoryMax=512M",
               sys.executable, "-m", "gunicorn", "-c", "/dev/null",
               "--workers", "2", "--threads", "2", "--bind", f"127.0.0.1:{port}",
               "scripts.benchmark_neoermac_linux:application()"]
    try:
        logs.mkdir(parents=True, exist_ok=True)
        with (logs / f"{mode}-{viewers}.log").open("w") as log:
            process = subprocess.Popen(command, env=env, stdout=log, stderr=log)
            try:
                path = wait_started(process, base, unit)
                result = exercise(app, base, path, relay, viewers, duration, burst, display_edit, burst_count)
                files = list(directory.glob("*.snapshot"))
                return dict(mode=mode, viewers=viewers, rebuild_interval=rebuild_interval, snapshot_files=len(files),
                            snapshot_bytes=sum(file.stat().st_size for file in files), **result)
            finally:
                subprocess.run(["systemctl", "stop", unit], timeout=25, check=False, capture_output=True)
                process.wait(timeout=20)
    finally:
        relay.shutdown()
        relay.server_close()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--viewers", nargs="+", type=int, default=[1, 10, 25, 50, 100])
    parser.add_argument("--seconds", type=int, default=60)
    parser.add_argument("--rebuild-intervals", nargs="+", type=int, choices=(0, 1, 5, 10, 15), default=[0])
    parser.add_argument("--pilot-only", action="store_true")
    parser.add_argument("--burst", action="store_true")
    parser.add_argument("--burst-edits", type=int, default=16)
    parser.add_argument("--display-edit", action="store_true",
                        help="Measure propagation of an actual visible flight-number change.")
    args = parser.parse_args()
    if args.burst and (args.burst_edits < 1 or args.seconds < args.burst_edits + 14):
        parser.error("Allow at least 14 seconds in addition to the commit burst.")
    if args.seconds < INTERVAL or args.seconds % INTERVAL or any(not 1 <= x <= 100 for x in args.viewers):
        parser.error("Use 1–100 viewers and seconds in multiples of five.")
    fixture.assert_disposable(fixture.URI)
    args.output.parent.mkdir(parents=True, exist_ok=True)
    results = []
    with fixture.disposable_fixture(missions=60, users=10, populated=True) as (app, _, root, schema):
        for count in args.viewers:
            trials = [(True, interval) for interval in args.rebuild_intervals]
            if not args.pilot_only:
                trials.insert(0, (False, 0))
            for pilot, interval in trials:
                directory = Path(root) / f"{count}-{interval}"
                app.config["NEOERMAC_SNAPSHOT_PILOT_DIR"] = str(directory) if pilot else None
                app.extensions.pop("ermac_snapshot_store", None)
                result = trial(app, schema, directory, count, pilot, args.seconds, args.output.parent / str(interval),
                               interval if pilot else 0, args.burst, args.display_edit, args.burst_edits)
                results.append(result)
                args.output.write_text(json.dumps(results, indent=2), encoding="utf-8")
                print(f"{result['mode']} {count}: p95 {result['p95_ms']:.1f} ms", flush=True)


if __name__ == "__main__":
    main()
