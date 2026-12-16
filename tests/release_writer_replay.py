"""Manual #299 release rehearsal with a real competing writer. Isolated Linux only."""
import argparse
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from http.client import HTTPConnection, HTTPException
import json
import math
from statistics import median
import sys
import subprocess
import time

import psycopg2
from sqlalchemy.engine import make_url

from tests.release_replay import PATHS, READS, ReleaseSequence, URI, meter, populate, read, worker

PAGES = {
    **PATHS,
    "Rain": "/neorain/outbound/revision",
    "MotherBrain": "/motherbrain/parking-plan/2/state",
    "Sektor": "/neosektor/driver-routing/state",
    "Gateway": "/rfd",
}
WRITE = "/neosektor/tunnel-conductor/discharge-controls"


def request(name, port, cookie, url, version):
    if name in READS:
        return (*read(name, port, cookie, url), time.monotonic())
    start = time.monotonic()
    headers = {"Cookie": f"session={cookie}"}
    with closing(HTTPConnection("127.0.0.1", port, timeout=105)) as http:
        try:
            if name == "Writer":
                data = dict(action="stop_sign", enabled=not version % 2,
                            expected_scope="1:2026-04-12:night", expected_version=version)
                http.request("POST", WRITE, body=json.dumps(data), headers=headers | {"Content-Type": "application/json"})
            else:
                http.request("GET", PAGES[name], headers=headers)
            response = http.getresponse()
            data = response.read()
            status = response.status
            if status == 200:
                if name == "Dispatch":
                    assert json.loads(data)["operation_id"] == 2
                elif name == "MotherBrain":
                    assert json.loads(data)["can_edit"]
                elif name == "Raiden":
                    assert b"FX101" in data
                elif name == "Gateway":
                    assert b"RFD" in data
                else:
                    payload = json.loads(data)
                    assert payload["ok"]
                    if name == "Writer":
                        assert payload["state"]["routing"]["stop_sign_version"] == version + 1
                    elif name == "Ermac":
                        assert b"D1" in data
        except (HTTPException, OSError) as error:
            status = type(error).__name__
    now = time.monotonic()
    return status, round((now - start) * 1000, 1), now


def change_input(case, change):
    if change == "app":
        path = case.repo / "app/services/arrival_variance.py"
        left, right = "instant >= start", "start <= instant"
        source = path.read_text()
        path.write_text(source.replace(left, right) if left in source else source.replace(right, left))
    else:
        if change == "repair":
            case.q.execute("ALTER TABLE sort_date_missions DROP CONSTRAINT ck_sort_date_missions_arrival_status")
        path = case.repo / {
            "repair": "app/services/schema_sync.py",
            "model": "app/models/neosektor_sort_state.py",
            "full": "app/services/neosektor_live_counts.py",
        }[change]
        path.write_text(path.read_text() + "\n# Protected replay input\n")
    return case.commit(change)


def observe(case, locks, blocked, now, wave):
    # Row waits usually involve transactionid, not a table lock.
    case.observer.execute("""
        SELECT a.application_name, a.pid, a.wait_event, left(a.query,160),
               pg_blocking_pids(a.pid), xact_start IS NOT NULL
          FROM pg_stat_activity a
         WHERE a.datname=%s AND a.pid<>pg_backend_pid() AND a.backend_type='client backend'
           AND (a.application_name='release' OR a.wait_event_type='Lock')
    """, (case.env["RELEASE_DATABASE"],))
    rows = case.observer.fetchall()
    releases = {pid for name, pid, *_ in rows if name == "release"}
    for name, pid, event, query, blockers, in_tx in rows:
        if name == "release" and in_tx:
            locks.setdefault("transaction", [now, now])[1] = now
        if blockers:
            key = (wave, name or "Gunicorn", pid, event, " ".join(query.split()), bool(releases.intersection(blockers)))
            blocked.setdefault(key, [now, now])[1] = now
    case.q.execute("""
        SELECT l.locktype, l.mode, c.relname
          FROM pg_locks l JOIN pg_stat_activity a USING(pid)
          LEFT JOIN pg_class c ON c.oid=l.relation
         WHERE a.datname=current_database() AND a.application_name='release' AND l.granted
           AND (l.locktype='advisory' OR (c.relkind='r' AND c.relnamespace='public'::regnamespace
                AND l.mode IN ('ShareLock','ShareRowExclusiveLock','ExclusiveLock','AccessExclusiveLock')))
    """)
    for kind, mode, table in case.q:
        locks.setdefault(mode + "/" + (table or kind), [now, now])[1] = now


def version(case):
    case.q.execute("SELECT stop_sign_version, stop_sign FROM neosektor_sort_states")
    n, on = case.q.fetchone()
    assert on == bool(n % 2)
    return n


def migrate(case, sha, dsn):
    env = case.env | dict(GITHUB_SHA=sha, MIGRATION_DATABASE_URL=dsn, PGAPPNAME="release")
    result = subprocess.run([sys.executable, "scripts/database_release.py", "migrate"],
                            cwd=case.repo, env=env, capture_output=True, text=True, timeout=120)
    if result.returncode:
        if "Database release migrate failed (OperationalError)." not in result.stderr:
            raise RuntimeError(result.stderr[-300:])
        return "rolled back"
    return result.stdout.strip()


def benchmark(case, port, log, pool, cookie, args, change):
    initial = version(case)
    prior = case.command(["git", "rev-parse", "HEAD"])
    sha = change_input(case, change)
    responses = {name: [] for name in ["Writer", *PAGES, *READS]}
    locks, blocked = {}, {}
    log.seek(0, 2)
    offset = log.tell()
    with meter(case.migrator, args.delay, on_pin=True) as (dsn, traffic, ready):
        start = time.monotonic()
        job = pool.submit(migrate, case, sha, dsn)
        wave = {}
        finish = previous = None
        successes = rounds = overlap = 0
        while finish is None or wave or rounds < args.rounds:
            now = time.monotonic()
            if job.done() and finish is None:
                finish = now
            if not finish:
                observe(case, locks, blocked, now, rounds)
            if wave and all(task.done() for task in wave.values()):
                for name, task in wave.items():
                    responses[name].append(task.result())
                successes += int(responses["Writer"][-1][0] == 200)
                wave = {}
            if not wave and (ready.is_set() or finish) and (rounds < args.rounds or (args.sustain and not finish)):
                overlap += int(finish is None)
                rounds += 1
                if previous is None:
                    previous = request("Dispatch", port, cookie, case.runtime, initial)[2]
                wave = {name: pool.submit(request, name, port, cookie, case.runtime, initial + successes)
                        for name in responses}
            time.sleep(.008)
    result = job.result()
    assert overlap, "Release completed before first overlapping wave"
    log.seek(offset)
    timeouts = log.read().count(b"WORKER TIMEOUT")
    final = version(case)
    assert final == initial + successes, (initial, final, successes)
    if result == "rolled back":
        case.gate(prior)
        case.gate(sha, ok=False)
        case.release(sha)
    case.gate(sha)
    if change == "repair":
        case.q.execute("""SELECT convalidated FROM pg_constraint WHERE conrelid='sort_date_missions'::regclass
                          AND conname='ck_sort_date_missions_arrival_status'""")
        assert case.q.fetchone() == (True,)
    events = [row for name, data in responses.items() if name not in READS for row in data]
    http = sorted(row[1] for row in events)
    ends = sorted([previous] + [row[2] for row in events if row[0] == 200])
    print(json.dumps(dict(change=change, outcome=result, delay=args.delay,
          release_ms=round((finish-start)*1000), traffic=traffic, overlap=overlap, timeouts=timeouts,
          http_ms=[median(http), http[math.ceil(.95*len(http))-1], max(http)],
          gap_ms=round(max(b-a for a,b in zip(ends, ends[1:]))*1000),
          writes=successes, waves=rounds, lock_ms={k: round((b-a)*1000) for k,(a,b) in locks.items()},
          blocked=[(key[0],key[1],key[3],key[4],round((b-a)*1000),key[5]) for key,(a,b) in blocked.items()],
          requests={name:[row[:2] for row in data] for name,data in responses.items()})), flush=True)


def run(case, args):
    case.q.execute("UPDATE neosektor_operational_settings SET integration_mode='neo_only'")
    cookie = populate(case)
    first = case.commit("initial")
    case.release(first)
    case.gate(first)
    with worker(case) as (port, log), ThreadPoolExecutor(12) as pool:
        for name in ["Writer", *PAGES, *READS]:
            status, *_ = request(name, port, cookie, case.runtime, 0)
            if status not in (200, "ok"):
                log.seek(0)
                raise RuntimeError((name, status, log.read()[-900:]))
        for change in args.change * args.repeat:
            benchmark(case, port, log, pool, cookie, args, change)


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--delay", type=int, default=60)
    parser.add_argument("--rounds", type=int, default=7)
    parser.add_argument("--sustain", action="store_true", help="Continue waves through release exit")
    parser.add_argument("--repeat", type=int, default=2)
    parser.add_argument("--change", nargs="+", choices=("app", "full", "model", "repair"),
                        default=["full", "app", "model", "repair"])
    options = parser.parse_args()
    if (not URI or make_url(URI).host != "127.0.0.1" or make_url(URI).query != {"sslmode": "disable"}
            or not make_url(URI).database.startswith("neoermac_test_")):
        raise ValueError("Use disposable loopback PostgreSQL with sslmode=disable")
    fixture = ReleaseSequence()
    try:
        fixture.setUp()
        with closing(psycopg2.connect(URI)) as observer:
            observer.autocommit = True
            fixture.observer = observer.cursor()
            run(fixture, options)
    finally:
        fixture.doCleanups()
