"""Disposable PostgreSQL and loopback HTTP benchmark for #87 (Windows Job Object)."""
import argparse
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
import ctypes
from ctypes import wintypes
import json
import logging
import multiprocessing
import os
from pathlib import Path
from urllib.parse import urlencode
import selectors
import socket
from socketserver import BaseRequestHandler, ThreadingTCPServer
import statistics
import sys
from threading import Lock, Thread
import time

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import requests
from sqlalchemy import event
from sqlalchemy.engine import make_url
from werkzeug.serving import WSGIRequestHandler, ThreadedWSGIServer

from app.extensions import db
from app.models import SortDateMission
from app.services.operational_snapshots import FileSnapshotStore
from tests import test_neoermac_snapshot_pilot as fixture


MIB = 1024 ** 2
WARM_VIEWER_TABLES = ("sort_date_missions", "master_flight_schedules", "sort_date_parking_assignments",
                      "sort_date_tail_states", "neoermac_building_lineups", "neoermac_door_pulls",
                      "neoermac_uld_requests", "neosektor_uld_on_the_way_events")


class QuietHandler(WSGIRequestHandler):
    def log_request(self, code="-", size="-"):
        pass


class BoundedServer(ThreadedWSGIServer):
    def __init__(self, app):
        self.pool = ThreadPoolExecutor(max_workers=4)
        super().__init__("127.0.0.1", 0, app, handler=QuietHandler)

    def process_request(self, request, client_address):
        self.pool.submit(self.process_request_thread, request, client_address)

    def server_close(self):
        self.pool.shutdown()
        super().server_close()


class WireRelay(BaseRequestHandler):
    def handle(self):
        with socket.create_connection(self.server.target, timeout=10) as upstream, selectors.DefaultSelector() as streams:
            upstream.settimeout(None)
            streams.register(self.request, selectors.EVENT_READ, upstream)
            streams.register(upstream, selectors.EVENT_READ, self.request)
            while True:
                for key, _ in streams.select():
                    try:
                        block = key.fileobj.recv(65536)
                        if not block:
                            return
                        key.data.sendall(block)
                    except OSError:
                        return
                    kind = "db_tx_bytes" if key.fileobj is self.request else "db_rx_bytes"
                    with self.server.guard:
                        self.server.counts[kind] += len(block)


def capped_job():
    """Limit only the HTTP server process. The local database and driver stay outside."""
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.CreateJobObjectW.restype = wintypes.HANDLE
    kernel.GetCurrentProcess.restype = wintypes.HANDLE
    kernel.SetInformationJobObject.argtypes = [wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD]
    kernel.AssignProcessToJobObject.argtypes = [wintypes.HANDLE, wintypes.HANDLE]

    class Basic(ctypes.Structure):
        _fields_ = [("process_time", ctypes.c_longlong), ("job_time", ctypes.c_longlong),
                    ("flags", wintypes.DWORD), ("min_working_set", ctypes.c_size_t),
                    ("max_working_set", ctypes.c_size_t), ("process_limit", wintypes.DWORD),
                    ("affinity", ctypes.c_size_t), ("priority", wintypes.DWORD), ("scheduling", wintypes.DWORD)]

    class Extended(ctypes.Structure):
        _fields_ = [("basic", Basic), ("io", ctypes.c_ulonglong * 6),
                    ("process_mem", ctypes.c_size_t), ("job_mem", ctypes.c_size_t),
                    ("process_peak", ctypes.c_size_t), ("job_peak", ctypes.c_size_t)]

    job = kernel.CreateJobObjectW(None, None)
    extended = Extended()
    extended.basic.flags = 0x200
    extended.job_mem = 512 * MIB
    rate = max(1, int(5000 / os.cpu_count()))
    cpu = (wintypes.DWORD * 2)(0x5, rate)

    def check(ok, step):
        if not ok:
            raise OSError(ctypes.get_last_error(), step)

    check(job, "CreateJobObjectW")
    check(kernel.SetInformationJobObject(job, 9, ctypes.byref(extended), ctypes.sizeof(extended)), "Job memory limit")
    check(kernel.SetInformationJobObject(job, 15, ctypes.byref(cpu), ctypes.sizeof(cpu)), "Job CPU limit")
    check(kernel.AssignProcessToJobObject(job, kernel.GetCurrentProcess()), "Attach capped benchmark process")
    return rate * os.cpu_count() / 10000


def working_set():
    class Counts(ctypes.Structure):
        _fields_ = [("size", wintypes.DWORD), ("faults", wintypes.DWORD), ("numbers", ctypes.c_size_t * 8)]

    stats = Counts()
    stats.size = ctypes.sizeof(Counts)
    process = ctypes.windll.kernel32
    process.GetCurrentProcess.restype = wintypes.HANDLE
    info = ctypes.windll.psapi.GetProcessMemoryInfo
    info.argtypes = [wintypes.HANDLE, ctypes.c_void_p, wintypes.DWORD]
    if not info(process.GetCurrentProcess(), ctypes.byref(stats), stats.size):
        raise OSError("GetProcessMemoryInfo failed.")
    return {"peak_rss": stats.numbers[0], "rss": stats.numbers[1]}


def serve(pipe, url, schema, pilot, uncapped):
    app = fixture.make_app(url, schema, pilot=pilot)
    logging.getLogger("werkzeug").setLevel(logging.ERROR)
    counts = Counter()
    guard = Lock()
    caps = {"cpu_limit": None, "memory_limit": None}
    if not uncapped:
        try:
            caps.update(cpu_limit=capped_job(), memory_limit=512 * MIB)
        except OSError as error:
            pipe.send({"error": str(error)})
            return
    server = BoundedServer(app)
    original_replace = FileSnapshotStore._atomic

    def measured_replace(store, path, data):
        original_replace(store, path, data)
        if path.suffix == ".snapshot":
            with guard:
                counts["publications"] += 1

    FileSnapshotStore._atomic = measured_replace

    with app.app_context():
        @event.listens_for(db.engine, "before_cursor_execute")
        def count_sql(conn, cursor, statement, parameters, context, many):
            sql = statement.lower()
            with guard:
                counts["sql"] += 1
                counts["projection_sql" if any(table in sql for table in WARM_VIEWER_TABLES) else "other_sql"] += 1

        @event.listens_for(db.engine, "checkout")
        def checkout(connection, record, proxy):
            with guard:
                counts["checkouts"] += 1

        @event.listens_for(db.engine, "connect")
        def connect(connection, record):
            with guard:
                counts["physical_connections"] += 1

    thread = Thread(target=server.serve_forever, daemon=True)
    thread.start()
    pipe.send({"port": server.server_port, **caps})
    try:
        while (command := pipe.recv()) != "stop":
            with guard:
                result = dict(counts)
            pipe.send({**result, **working_set(), "cpu_seconds": time.process_time()})
    finally:
        server.shutdown()
        server.server_close()
        thread.join(5)


def difference(after, before, key):
    return after.get(key, 0) - before.get(key, 0)


def load_trial(app, url, schema, directory, viewers, pilot, uncapped):
    relay = ThreadingTCPServer(("127.0.0.1", 0), WireRelay)
    relay.target = ("127.0.0.1", make_url(url).port or 5432)
    relay.counts, relay.guard = Counter(), Lock()
    relay.daemon_threads = True
    Thread(target=relay.serve_forever, daemon=True).start()
    proxied = make_url(url).set(port=relay.server_address[1]).render_as_string(hide_password=False)
    parent, child = multiprocessing.Pipe()
    process = multiprocessing.Process(target=serve, args=(child, proxied, schema, directory if pilot else None, uncapped))
    process.start()
    child.close()
    info = parent.recv()
    try:
        if "error" in info:
            raise RuntimeError(info["error"])
        base = f"http://127.0.0.1:{info['port']}"
        jar = []
        for index in range(viewers):
            client = app.test_client()
            fixture.set_session(app, client, index % 10)
            jar.append({app.config["SESSION_COOKIE_NAME"]: client.get_cookie(app.config["SESSION_COOKIE_NAME"]).value})

        revisions = ["initial"] * viewers
        options = [{} for _ in range(viewers)]
        stats, all_elapsed = [], []
        seen = []

        def send(index):
            screen = fixture.SCREENS[index % len(fixture.SCREENS)]
            start = time.perf_counter()
            path = fixture.state_path(screen, revisions[index])
            args = urlencode(options[index])
            if args and len(base + path + args) < 3500:
                path += "&" + args
            with requests.get(base + path, cookies=jar[index], timeout=45) as reply:
                finish = time.perf_counter()
                body = reply.json() if reply.ok else {}
                revisions[index] = body.get("revision", revisions[index])
                if body.get("row_manifest"):
                    options[index]["rows"] = json.dumps(body["row_manifest"], separators=(",", ":"))
                if body.get("common_version"):
                    options[index]["common"] = body["common_version"]
                return (finish - start, len(reply.content), reply.status_code, bool(body.get("changed")), finish)

        def sample():
            parent.send("stats")
            value = parent.recv()
            with relay.guard:
                return {**value, **relay.counts}

        with ThreadPoolExecutor(max_workers=viewers) as pool:
            initial = sample()
            origin = time.perf_counter()
            edit_at = None
            for tick in range(4):
                time.sleep(max(0, origin + tick * 5 - time.perf_counter()))
                if tick == 2:
                    with app.app_context():
                        row = SortDateMission.query.filter_by(flight_number="UPS8700").first()
                        if row is None:
                            row = SortDateMission.query.filter_by(flight_number="ALT8700").one()
                        row.flight_number = "ALT8700" if row.flight_number == "UPS8700" else "UPS8700"
                        db.session.commit()
                    edit_at = time.perf_counter()
                before = sample()
                results = list(pool.map(send, range(viewers)))
                after = sample()
                all_elapsed.extend(item[0] for item in results)
                if tick >= 2:
                    seen.extend(item[4] - edit_at for item in results if item[3])
                stats.append({
                    "tick": tick, "http": len(results), "http_body_bytes": sum(item[1] for item in results),
                    "http_status": dict(Counter(item[2] for item in results)),
                    "changed": sum(item[3] for item in results),
                    **{key: difference(after, before, key) for key in (
                        "sql", "projection_sql", "other_sql", "checkouts", "physical_connections",
                        "db_rx_bytes", "db_tx_bytes", "publications")},
                })
            final = sample()
            duration = time.perf_counter() - origin
        latencies = sorted(all_elapsed)
        files = list(Path(directory).glob("*.snapshot")) if pilot else []
        return {"mode": "pilot" if pilot else "baseline", "viewers": viewers,
                "cpu_limit": info["cpu_limit"], "memory_limit": info["memory_limit"],
                "wall_sec": duration, "cpu_sec": difference(final, initial, "cpu_seconds"),
                "working_set_mib": final["rss"] / MIB, "peak_working_set_mib": final["peak_rss"] / MIB,
                "snapshot_files": len(files), "snapshot_bytes": sum(path.stat().st_size for path in files),
                "p50_ms": 1000 * statistics.median(latencies),
                "p95_ms": 1000 * latencies[min(len(latencies) - 1, int(0.95 * len(latencies)))],
                "last_observed_revision_sec": max(seen, default=None), "rounds": stats}
    finally:
        if process.is_alive() and "error" not in info:
            parent.send("stop")
            process.join(15)
        if process.is_alive():
            process.terminate()
            process.join(5)
        relay.shutdown()
        relay.server_close()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--viewers", nargs="+", type=int, default=[1, 10, 25, 50, 100])
    parser.add_argument("--uncapped", action="store_true", help="Report without a Job Object if the host forbids one.")
    args = parser.parse_args()
    fixture.assert_disposable(fixture.URI)
    if not all(1 <= count <= 100 for count in args.viewers):
        parser.error("Viewer count must be between 1 and 100.")
    args.output.parent.mkdir(parents=True, exist_ok=True)
    results = []
    with fixture.disposable_fixture(missions=60, users=10) as (app, _, root, schema):
        for count in args.viewers:
            for pilot in (False, True):
                directory = str(Path(root) / str(count))
                # Use the same hint path for the independent writer and worker.
                app.config["NEOERMAC_SNAPSHOT_PILOT_DIR"] = directory if pilot else None
                app.extensions.pop("ermac_snapshot_store", None)
                results.append(load_trial(app, fixture.URI, schema, directory, count, pilot, args.uncapped))
                args.output.write_text(json.dumps(results, indent=2), encoding="utf-8")
                result = results[-1]
                print(f'{result["mode"]} {count} viewers, p95 {result["p95_ms"]:.1f} ms', flush=True)


if __name__ == "__main__":
    main()
