"""Manual Linux replay. Only run against a private disposable PostgreSQL cluster."""
import argparse
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, contextmanager
from datetime import datetime
from http.client import HTTPConnection, HTTPException
import json
import math
import os
from pathlib import Path
import socket
from statistics import median
import subprocess
import sys
import tempfile
from threading import Event
import time

import psycopg2
from sqlalchemy.engine import make_url

from tests.test_database_release_postgres import ReleaseSequence, URI

NOW = datetime(2026, 4, 12, 23)
PATHS = {
    "Dispatch": "/neoscorpion/fuel-dispatch/revision",
    "Raiden": "/neoraiden/state?gateway=RFD",
    "Ermac": "/neoermac/door-view/state?door=D1",
}
READS = {
    "missions": "SELECT flight_number, departure_status FROM sort_date_missions WHERE sort_date_operation_id=2",
    "ULD": "SELECT door, a2_count FROM neoermac_uld_requests WHERE sort_date_operation_id=2",
}


def application(url):
    from app import create_app

    config = type("Fixture", (), dict(SECRET_KEY="isolated-replay-only", TESTING=True,
                                      DEFAULT_GATEWAY_CODE="RFD", SQLALCHEMY_DATABASE_URI=url,
                                      CURRENT_GATEWAY_LOCAL_DATETIME_OVERRIDE=NOW))
    return create_app(config, auto_bootstrap=False)


def populate(case):
    from app.extensions import db
    from app.models import Gateway, User, NeoErmacUldRequest
    from app.services.password_policy import set_user_password
    from app.services.neoermac_publication_fence import install
    from scripts.neoermac_database_roles import prepare
    from tests import neoraiden_fixtures as fixtures
    from tests.test_neorain_sort_refresh import configure_sort_window

    app = application(case.migrator)
    with app.app_context():
        gateway = Gateway.query.one()
        user = User.query.one()
        set_user_password(user, "TestPassword123!")
        op = fixtures.busy_sort(gateway, extra_arrivals=29, extra_departures=29)
        assert op.id == 2
        fixtures.record_pull_roster(op)
        configure_sort_window(gateway, op.sort_date)
        db.session.add(NeoErmacUldRequest(gateway_id=gateway.id, sort_date_operation_id=op.id,
                                         door="D1", a2_count=4, requested_by_user_id=user.id))
        db.session.commit()
        db.session.remove()
        with db.engine.begin() as connection:
            install(connection)
            prepare(connection, case.env["RELEASE_WRITER"], case.env["RELEASE_ARCHIVER"],
                    case.env["RELEASE_COORDINATOR"], apply=True)
        db.engine.dispose()
    runtime = application(case.runtime)
    client = runtime.test_client()
    response = client.post("/login", data={"username": "disposable", "password": "TestPassword123!"})
    assert response.status_code == 302, response.status_code
    with runtime.app_context():
        db.engine.dispose()
    return client.get_cookie("session").value


@contextmanager
def worker(case):
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
        sock.listen()
        args = [sys.executable, "-m", "gunicorn", "-w", "1", "-k", "sync", "--timeout", "30",
                "-b", f"fd://{sock.fileno()}", "-c", "/dev/null",
                "tests.release_replay:serve()"]
        with tempfile.TemporaryFile() as log, subprocess.Popen(
                args, env=case.env | {"REPLAY_DSN": case.runtime}, stderr=log,
                pass_fds=(sock.fileno(),)) as proc:
            try:
                yield port, log
            finally:
                proc.terminate()
                proc.wait(timeout=10)
                if proc.returncode:
                    log.seek(0)
                    print(log.read()[-1500:], file=sys.stderr)


def serve():
    return application(os.environ["REPLAY_DSN"])


@contextmanager
def meter(dsn, delay_ms, *, on_pin=False):
    """Count real PostgreSQL TCP payload bytes. Only delay server-to-release traffic."""
    target = make_url(dsn)
    totals = dict(tx=0, rx=0, queries=0)
    packets = bytearray()
    replies = bytearray()
    ready = Event()

    def copy(src, dest, key):
        while data := src.recv(65536):
            totals[key] += len(data)
            if key == "tx":
                packets.extend(data)
                # Full path reaches this after ULD synchronization. The reviewed
                # Python path goes directly to the writer-policy check.
                if on_pin:
                    if b"SELECT gateways.name" in data or b"SELECT gateways.id AS gateway_id" in data:
                        ready.set()
                elif b"pg_advisory_xact_lock(61090142)" in data or b"to_regprocedure('ermac_writer_policy()')" in data:
                    ready.set()
            else:
                replies.extend(data)
            if delay_ms and key == "rx":
                time.sleep(delay_ms / 1000)
            dest.sendall(data)
        dest.shutdown(socket.SHUT_WR)

    def forward():
        with listener.accept()[0] as client, socket.create_connection(
                ("127.0.0.1", target.port or 5432)) as server, ThreadPoolExecutor(2) as pool:
            send = pool.submit(copy, client, server, "tx")
            copy(server, client, "rx")
            send.result()

    with socket.socket() as listener, ThreadPoolExecutor(1) as pool:
        listener.settimeout(15)
        listener.bind(("127.0.0.1", 0))
        listener.listen()
        thread = pool.submit(forward)
        yield target.set(port=listener.getsockname()[1]).render_as_string(hide_password=False), totals, ready
        thread.result(timeout=10)
        # Startup is untagged. psycopg2 uses simple Query messages on this fixture.
        pos = int.from_bytes(packets[:4], "big")
        while pos < len(packets):
            totals["queries"] += int(packets[pos] == ord("Q"))
            pos += 1 + int.from_bytes(packets[pos+1:pos+5], "big")
        assert pos == len(packets) and totals["queries"] > 0
        # Count PostgreSQL CommandComplete and ReadyForQuery messages separately.
        # Multiple commands can share one Q round trip. Exclude startup Ready.
        pos = 0
        totals.update(commands=0, round_trips=-1)
        while pos < len(replies):
            totals["commands"] += int(replies[pos] == ord("C"))
            totals["round_trips"] += int(replies[pos] == ord("Z"))
            pos += 1 + int.from_bytes(replies[pos+1:pos+5], "big")
        assert pos == len(replies) and totals["round_trips"] == totals["queries"]


def read(name, port, cookie, url):
    start = time.monotonic()
    if name in READS:
        with closing(psycopg2.connect(url, application_name=name)) as db, db.cursor() as cur:
            cur.execute(READS[name])
            assert len(cur.fetchall()) == (60 if name == "missions" else 1)
        status = "ok"
    else:
        with closing(HTTPConnection("127.0.0.1", port, timeout=105)) as http:
            try:
                http.request("GET", PATHS[name], headers={"Cookie": f"session={cookie}"})
                response = http.getresponse()
                data = response.read()
                status = response.status
                if status == 200:
                    if name == "Dispatch":
                        assert json.loads(data)["operation_id"] == 2
                    elif name == "Ermac":
                        assert json.loads(data)["ok"] and b"D1" in data
                    else:
                        assert b"FX101" in data
            except (HTTPException, OSError) as error:
                status = type(error).__name__
    return status, round((time.monotonic() - start) * 1000, 1)


def run(case, args):
    cookie = populate(case)
    first = case.commit("initial")
    case.release(first)
    case.gate(first)
    if args.change == "app":
        path = case.repo / "app/services/arrival_variance.py"
        path.write_text(path.read_text().replace("if start is None or instant >= start:", "if start is None or start <= instant:"))
    elif args.change == "schema":
        case.q.execute("ALTER TABLE sort_date_missions DROP CONSTRAINT ck_sort_date_missions_arrival_status")
        path = case.repo / "app/services/schema_sync.py"
        path.write_text(path.read_text() + "\n# Restore missing arrival guard\n")
    else:
        path = case.repo / "app/services/database_bootstrap.py"
        path.write_text(path.read_text().replace('"Sunrise", "Preload"', '"Sunrise", "Preload", "Fixture"'))
    sha = case.commit(args.change)
    results = {name: [] for name in PATHS | READS}
    with worker(case) as (port, log), ThreadPoolExecutor(6) as pool:
        for name in results:
            status, _ = read(name, port, cookie, case.runtime)
            if status not in (200, "ok"):
                log.seek(0)
                raise RuntimeError((name, status, log.read()[-900:]))
        with meter(case.migrator, args.delay) as (dsn, traffic, ready):
            start = time.monotonic()
            job = pool.submit(case.command, [sys.executable, "scripts/database_release.py", "migrate"],
                              GITHUB_SHA=sha, MIGRATION_DATABASE_URL=dsn, PGAPPNAME="release")
            samples = {}
            during = 0
            blocked = set()
            wave = {}
            end = None
            while end is None or wave or len(results["missions"]) < args.rounds:
                now = time.monotonic()
                if job.done() and end is None:
                    end = now
                if not end:
                    case.q.execute("""SELECT a.application_name, c.relname,l.mode,l.granted,a.pid,
                          pg_blocking_pids(a.pid) FROM pg_locks l JOIN pg_class c ON l.relation=c.oid
                          JOIN pg_stat_activity a USING(pid)
                          WHERE a.datname=current_database() AND c.relkind='r' AND
                          ((a.application_name='release' AND l.mode IN ('ShareLock','ShareRowExclusiveLock',
                          'ExclusiveLock','AccessExclusiveLock')) OR NOT l.granted)""")
                    for app, table, mode, granted, pid, blockers in case.q:
                        if not granted and blockers:
                            blocked.add((len(results["missions"]), app or "Gunicorn", table, pid))
                        if app == "release" and granted:
                            key = mode + "/" + table
                            samples.setdefault(key, [now, now])[1] = now
                if wave and all(task.done() for task in wave.values()):
                    for name, task in wave.items():
                        results[name].append(task.result())
                    wave = {}
                if not wave and (ready.is_set() or end) and len(results["missions"]) < args.rounds:
                    during += int(end is None)
                    wave = {name: pool.submit(read, name, port, cookie, case.runtime) for name in results}
                time.sleep(.005)
        result = job.result()
        assert during > 0, "No overlapping requests. Repeat the measurement."
        log.seek(0)
        timeouts = log.read().count(b"WORKER TIMEOUT")
    case.gate(sha)
    if args.change == "schema":
        case.q.execute("""SELECT convalidated FROM pg_constraint WHERE conrelid='sort_date_missions'::regclass
                          AND conname='ck_sort_date_missions_arrival_status'""")
        assert case.q.fetchone() == (True,)
    if args.change == "seed":
        case.q.execute("SELECT count(*) FROM staffing_units WHERE name='Fixture'")
        assert case.q.fetchone() == (1,)
    http = sorted(t for name in PATHS for _, t in results[name])
    print(json.dumps(dict(outcome=result, release_ms=round((end - start) * 1000), pg_bytes=traffic,
                          waves_during_release=during, timeouts=timeouts, http_ms=[median(http), http[math.ceil(.95*len(http))-1], max(http)],
                          lock_ms={k: round((b-a)*1000) for k, (a,b) in samples.items()},
                          blocked=[list(row[:3]) for row in sorted(blocked)], reads=results), indent=2))


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--delay", type=int, default=0)
    parser.add_argument("--rounds", type=int, default=10)
    parser.add_argument("--change", choices=("app", "seed", "schema"), default="app")
    options = parser.parse_args()
    if (not URI or make_url(URI).host != "127.0.0.1" or make_url(URI).query != {"sslmode": "disable"}
            or not make_url(URI).database.startswith("neoermac_test_")):
        raise ValueError("Use disposable loopback PostgreSQL with sslmode=disable")
    fixture = ReleaseSequence()
    try:
        fixture.setUp()
        run(fixture, options)
    finally:
        fixture.doCleanups()
