"""Disposable #87 Gunicorn benchmark under a Linux cgroup v2 scope."""
import argparse
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from contextlib import nullcontext
import json
from datetime import timezone
import os
import re
from pathlib import Path
import socket
from socketserver import ThreadingTCPServer
import statistics
import subprocess
import sys
from threading import Lock, Thread
import time
from urllib.parse import urlencode, urlsplit
from uuid import uuid4

import requests
from flask import abort, g, has_request_context, request
from flask_login import current_user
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
    directory = os.environ.get("NEO87_BENCH_DIRECTORY") or None
    joining = os.environ.get("NEO87_BENCH_COMMISSIONING") == "1"
    coordinated = bool(directory and os.environ.get("NEO87_BENCH_COORDINATED") == "1")
    app = fixture.make_app(os.environ["NEO87_BENCH_URL"], os.environ["NEO87_BENCH_SCHEMA"],
                           pilot=directory, commissioned=joining and coordinated,
                           testing=False if joining else None)
    if joining:
        fixture.assert_disposable(app.config["SQLALCHEMY_DATABASE_URI"])
        app.config.update(NEOAPPS_SINGLE_HOST_BACKGROUND=True, FROST_AUTO_COLLECTION=False,
                          NEOAPPS_SHARED_METAR_ENABLED=False,
                          NEOAPPS_BACKGROUND_DIR=os.environ["NEO87_BACKGROUND_DIR"])
        def no_provider_requests(*args, **kwargs):
            raise AssertionError("External I/O is disabled in the commissioning benchmark")
        requests.sessions.Session.request = no_provider_requests
    app.config["NEOERMAC_PILOT_REBUILD_INTERVAL"] = int(os.environ.get("NEO87_BENCH_REBUILD_INTERVAL", "0"))
    if coordinated and not joining:
        from app.services.neoermac_deadline_handoff import start_for_archive_worker
        app.config.update(NEOERMAC_PILOT_COORDINATED_WRITES=True, NEOERMAC_PILOT_ARM_DEADLINES=True)
        start_for_archive_worker(app)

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

    if os.environ.get("NEO87_SERVICE_WRITERS") == "1":
        # Only exists in the disposable loopback benchmark application. Ordinary
        # sign-in, session and CSRF checks run before these fixed fixture operations.
        fixture.assert_disposable(app.config["SQLALCHEMY_DATABASE_URI"])
        @app.post("/_fixture/ermac/work")
        def fixture_work():
            if not current_user.is_authenticated or current_user.username != "pilot0":
                abort(403)
            action = request.form.get("action")
            if action == "checkpoint":
                from app.services.background_deadlines import plan
                plan(fixture.OPEN.astimezone(timezone.utc).replace(tzinfo=None), safety=True)
            elif action == "lineup":
                from app.models import Gateway, MasterFlightSchedule, NeoErmacBuildingLineup
                from tests.neoermac_flight_fixture import select as select_lineup
                gateway = Gateway.query.filter_by(code="RFD").one()
                lineup = NeoErmacBuildingLineup.query.filter_by(gateway_id=gateway.id, runout_key="green_runout").one()
                field = "west_destination_2_slot_2"
                choices = [m.id for m in MasterFlightSchedule.query.filter_by(gateway_id=gateway.id, sort_name="night")
                           .order_by(MasterFlightSchedule.id).limit(2)]
                choice = choices[1] if lineup.flight_assignments.get(field) == choices[0] else choices[0]
                select_lineup(gateway, "green_runout", field, choice)
                db.session.commit()
            elif action == "rlc":
                row = SortDateMission.query.filter_by(flight_number="UPS8704").one()
                row.ramp_load_completed_at_utc = (None if row.ramp_load_completed_at_utc else
                                                  fixture.OPEN.astimezone(timezone.utc).replace(tzinfo=None))
                db.session.commit()
            elif action == "uld":
                from app.models import NeoErmacUldRequest
                row = NeoErmacUldRequest.query.order_by(NeoErmacUldRequest.id).first()
                row.a1_count = 2 if row.a1_count == 1 else 1
                db.session.commit()
            elif action in {"edit", "end"}:
                row = SortDateMission.query.filter(
                    SortDateMission.flight_number.in_(("UPS8700", "ALT8700", "END8700"))).one()
                row.flight_number = ("END8700" if action == "end" else
                                     "ALT8700" if row.flight_number == "UPS8700" else "UPS8700")
                db.session.commit()
            else:
                abort(400)
            return "", 204

    @app.after_request
    def instrument(response):
        if request.headers.get("X-Neo87-Identify-Worker") == "1":
            response.headers["X-Neo87-Worker"] = str(os.getpid())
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


def exercise(app, base, path, relay, http_relay, viewers, duration, burst, display_edit, burst_count, service_writers,
             mixed_writes):
    cookies = []
    accounts = viewers if os.environ.get("NEO87_BENCH_COMMISSIONING") == "1" else 10
    for index in range(viewers):
        client = app.test_client()
        fixture.set_session(app, client, index % accounts)
        name = app.config["SESSION_COOKIE_NAME"]
        cookies.append({name: client.get_cookie(name).value})
    revisions, options = ["initial"] * viewers, [{} for _ in range(viewers)]
    scoped_operation = None
    if app.config.get("NEOERMAC_SNAPSHOT_PILOT_DIR") and os.environ.get("NEO87_BENCH_COORDINATED") == "1":
        from app.models import SortDateOperation
        with app.app_context():
            scoped_operation = SortDateOperation.query.one().id
        # Get the same signed scope an actual authenticated tab receives. Page
        # loads precede the timed state-request workload in both benchmark arms.
        sessions = {}
        for index in range(viewers):
            account = index % accounts
            if account not in sessions:
                with requests.Session() as tab:
                    tab.cookies.update(cookies[index])
                    with tab.get(base + "/neoermac/view-outbound", timeout=15) as page:
                        page.raise_for_status()
                        sessions[account] = requests.utils.dict_from_cookiejar(tab.cookies)
            cookies[index] = sessions[account]
    writer_counts = Counter()
    if service_writers:
        service = requests.Session()
        for name, value in cookies[0].items():
            service.cookies.set(name, value, domain=urlsplit(base).hostname, path="/")
        page = service.get(base + "/neoermac/view-outbound", timeout=15)
        page.raise_for_status()
        token = re.search(r'name="csrf-token" content="([^"]+)"', page.text).group(1)

    def service_work(action):
        with service.post(base + "/_fixture/ermac/work", data={"action": action},
                          headers={"X-CSRF-Token": token}, timeout=15, allow_redirects=False) as reply:
            if reply.status_code != 204:
                raise ValueError(f"Disposable {action} returned {reply.status_code}")
            writer_counts[action] += 1
            for key in KEYS:
                writer_counts[key] += int(reply.headers.get("X-Neo87-" + key.replace("_", "-"), 0))

    next_refresh = [0] * viewers

    def send(index, scheduled):
        # Preserve configured cadence after each response for the commissioned
        # browser model. Fixed wall-clock bursts can make the effective gap too short.
        due = scheduled + (index * 37 % 100) / 100
        time.sleep(max(0, max(due, next_refresh[index]) - time.monotonic()))
        screen = ("view-outbound" if display_edit and index == 0
                  else fixture.SCREENS[index % len(fixture.SCREENS)])
        url = base + fixture.state_path(screen, revisions[index])
        if scoped_operation:
            url += f"&snapshot_operation={scoped_operation}"
        args = urlencode(options[index])
        if args and len(url + args) < 12000:
            url += "&" + args
        start = time.monotonic()
        with requests.get(url, cookies=cookies[index], timeout=15) as reply:
            finish = time.monotonic()
            if os.environ.get("NEO87_BENCH_COMMISSIONING") == "1":
                next_refresh[index] = finish + INTERVAL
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
        if service_writers:
            service_work("end" if last_burst_edit else "edit")
            return time.monotonic(), "END8700" if last_burst_edit else None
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
        for number in range(burst_count - 1):
            time.sleep(1)
            if service_writers and number == 0:
                service_work("checkpoint")
            if mixed_writes and number % 20 == 5:
                service_work("lineup")
            elif mixed_writes and number % 10 in (3, 7):
                service_work("rlc" if number % 10 == 3 else "uld")
            else:
                edit()
        time.sleep(1)
        edit_at, _ = edit(last_burst_edit=True)

    rounds, latencies, freshness, memory = [], [], [], []
    marker_viewers = set()
    with ThreadPoolExecutor(max_workers=viewers) as pool, ThreadPoolExecutor(max_workers=1) as writer:
        origin = time.monotonic()
        first_cpu, first_mem = measure_cgroup(path)
        first_wire = wire()
        with http_relay.guard:
            first_http = http_relay.counts.copy()
        memory.append(first_mem)
        edit_at, probe = None, "END8700" if burst and display_edit else None
        for tick in range(duration // INTERVAL):
            scheduled = origin + tick * INTERVAL
            time.sleep(max(0, scheduled - time.monotonic()))
            if burst and tick == 1:
                burst_work = writer.submit(burst_edits)
            elif burst and tick > 1 and burst_work.done():
                burst_work.result()
            elif not burst and tick == duration // (2 * INTERVAL):
                edit_at, probe = edit()
            before_wire = wire()
            round_cpu, observed = measure_cgroup(path)
            results = list(pool.map(send, range(viewers), [scheduled] * viewers))
            after_cpu, after_memory = measure_cgroup(path)
            memory.extend((observed, after_memory))
            counts = Counter()
            for index, (counters, latency, finish, length, status, changed, observed, pending) in enumerate(results):
                counts.update(counters)
                latencies.append(latency)
                if edit_at is not None and changed and (observed or not display_edit):
                    freshness.append(finish - edit_at)
                    marker_viewers.add(index)
            rounds.append(dict(counts, tick=tick,
                http=len(results), body_bytes=sum(row[3] for row in results),
                status=dict(Counter(row[4] for row in results)), changed=sum(row[5] for row in results),
                publication_pending=sum(row[7] for row in results),
                round_cpu_sec=after_cpu - round_cpu,
                **(wire() - before_wire)))
        time.sleep(max(0, origin + duration - time.monotonic()))
        last_cpu, end_memory = measure_cgroup(path)
        delta_wire = wire() - first_wire
        with http_relay.guard:
            http_bytes = http_relay.counts - first_http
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
                unique_marker_viewers=len(marker_viewers),
                browser_request_wire_bytes=http_bytes["db_tx_bytes"],
                browser_response_wire_bytes=http_bytes["db_rx_bytes"],
                fixture_service_counts=dict(writer_counts),
                rounds=rounds, **delta_wire)


def verify_running_rollback(app, base, directory):
    name = app.config["SESSION_COOKIE_NAME"]
    joining = os.environ.get("NEO87_BENCH_COMMISSIONING") == "1"
    scoped_operation = ""
    if joining:
        from app.models import SortDateOperation
        with app.app_context():
            scoped_operation = "&snapshot_operation=" + str(SortDateOperation.query.one().id)
        time.sleep(5)  # The same accounts already used these screens during the workload.

    def sample(expect_pilot, first_account):
        samples = {screen: set() for screen in fixture.SCREENS}
        def read(job):
            screen, account = job
            client = app.test_client()
            fixture.set_session(app, client, account)
            with requests.Session() as tab:
                tab.cookies.set(name, client.get_cookie(name).value, domain=urlsplit(base).hostname, path="/")
                if joining:
                    tab.get(base + "/neoermac/view-outbound", timeout=10).raise_for_status()
                cookies = requests.utils.dict_from_cookiejar(tab.cookies)
            with requests.get(base + fixture.state_path(screen) + scoped_operation, cookies=cookies, timeout=10,
                              headers={"X-Neo87-Identify-Worker": "1"}) as reply:
                reply.raise_for_status()
                body = reply.json()
                if not body.get("ok") or not body.get("refresh", body.get("state", {}).get("refresh", {})).get("auto_refresh_enabled"):
                    raise RuntimeError(f"Rollback verification request was not admitted for {screen}.")
                if ("lifecycle" in body) != expect_pilot:
                    if expect_pilot and joining:
                        # A cold cohort can legitimately use direct while another worker publishes.
                        return screen, None
                    raise RuntimeError(f"Running worker used the wrong delivery path for {screen}.")
                return screen, reply.headers["X-Neo87-Worker"]
        with ThreadPoolExecutor(8) as pool:
            for index in range(8):
                jobs = [(screen, first_account + index * 3 + i // len(fixture.SCREENS) if joining else 0)
                        for i, screen in enumerate(fixture.SCREENS * 3)]
                for screen, pid in pool.map(read, jobs):
                    if pid is not None:
                        samples[screen].add(pid)
                if all(len(pids) == 2 for pids in samples.values()):
                    return samples
        raise RuntimeError("Did not observe both running workers on all four screens.")
    before = sample(True, 0)
    (directory / ".canonical-direct").touch()
    if sample(False, 50) != before:
        raise RuntimeError("Worker identities changed during rollback.")
    return {"same_workers": 2, "screens_per_worker": len(before), "redeploys": 0}


def trial(app, schema, directory, viewers, pilot, duration, logs, rebuild_interval, burst, display_edit, burst_count,
          service_writers=False, mixed_writes=False):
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
    http_relay = ThreadingTCPServer(("127.0.0.1", 0), WireRelay)
    http_relay.target = ("127.0.0.1", port)
    http_relay.counts, http_relay.guard = Counter(), Lock()
    http_relay.daemon_threads = True
    Thread(target=http_relay.serve_forever, daemon=True).start()
    measured_http = f"http://127.0.0.1:{http_relay.server_address[1]}"
    env = {**os.environ, "NEO87_BENCH_URL": proxied, "NEO87_BENCH_SCHEMA": schema,
           "NEO87_BENCH_DIRECTORY": str(directory) if pilot else "",
           "NEO87_BENCH_REBUILD_INTERVAL": str(rebuild_interval),
           "NEO87_SERVICE_WRITERS": str(int(service_writers)),
           "NEO87_BACKGROUND_DIR": str(directory / "background")}
    joining = os.environ.get("NEO87_BENCH_COMMISSIONING") == "1"
    if joining and pilot:
        directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        (directory / ".snapshot-enabled").touch()
    command = ["systemd-run", "--scope", "--quiet", "--unit", unit, "-p", "CPUQuota=50%", "-p", "MemoryMax=512M",
               sys.executable, "-m", "gunicorn", "-c", "gunicorn.conf.py" if joining else "/dev/null",
               "--workers", "2", "--threads", "2", "--bind", f"127.0.0.1:{port}",
               "scripts.benchmark_neoermac_linux:application()"]
    try:
        logs.mkdir(parents=True, exist_ok=True)
        with (logs / f"{mode}-{viewers}.log").open("w") as log:
            process = subprocess.Popen(command, env=env, stdout=log, stderr=log)
            try:
                path = wait_started(process, base, unit)
                result = exercise(app, measured_http, path, relay, http_relay, viewers, duration, burst, display_edit,
                                  burst_count, service_writers, mixed_writes)
                if pilot and service_writers:
                    result["post_measurement_rollback"] = verify_running_rollback(app, base, directory)
                files = list(directory.glob("*.snapshot"))
                return dict(mode=mode, viewers=viewers, rebuild_interval=rebuild_interval, snapshot_files=len(files),
                            snapshot_bytes=sum(file.stat().st_size for file in files), **result)
            finally:
                subprocess.run(["systemctl", "stop", unit], timeout=45, check=False, capture_output=True)
                process.wait(timeout=20)
    finally:
        http_relay.shutdown()
        http_relay.server_close()
        relay.shutdown()
        relay.server_close()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--viewers", nargs="+", type=int, default=[1, 10, 25, 50, 100])
    parser.add_argument("--seconds", type=int, default=60)
    parser.add_argument("--rebuild-intervals", nargs="+", type=int, choices=(0, 1, 5, 10, 15), default=[0])
    arms = parser.add_mutually_exclusive_group()
    arms.add_argument("--pilot-only", action="store_true")
    arms.add_argument("--baseline-only", action="store_true",
                      help="Use a fresh fixture for the independent direct-read control.")
    parser.add_argument("--burst", action="store_true")
    parser.add_argument("--service-writers", action="store_true",
                        help="Charge edits and one real archive discovery pass to the measured application and SQL relay.")
    parser.add_argument("--mixed-writes", action="store_true",
                        help="Include lineup assignment, R-LC and ULD changes in the committed write burst.")
    parser.add_argument("--burst-edits", type=int, default=16)
    parser.add_argument("--display-edit", action="store_true",
                        help="Measure propagation of an actual visible flight-number change.")
    args = parser.parse_args()
    if args.burst and (args.burst_edits < 1 or args.seconds < args.burst_edits + 14):
        parser.error("Allow at least 14 seconds in addition to the commit burst.")
    if args.seconds < INTERVAL or args.seconds % INTERVAL or any(not 1 <= x <= 100 for x in args.viewers):
        parser.error("Use 1–100 viewers and seconds in multiples of five.")
    fixture.assert_disposable(fixture.URI)
    if args.service_writers and not (args.burst and args.display_edit and (args.pilot_only or args.baseline_only)):
        parser.error("Use separate fresh baseline/pilot fixtures with --burst --display-edit.")
    if args.mixed_writes and not args.service_writers:
        parser.error("Mixed writes must run in the measured service.")
    args.output.parent.mkdir(parents=True, exist_ok=True)
    results = []
    users = max(100, max(args.viewers)) if os.environ.get("NEO87_BENCH_COMMISSIONING") == "1" else 10
    with (fixture.disposable_fixture(missions=60, users=users, populated=True,
                                    install_pilot=not args.baseline_only) as (app, _, root, schema),
          fixture.disposable_writer_binding(app) if args.pilot_only and os.environ.get("NEO87_BENCH_COORDINATED")=="1"
          else nullcontext()):
        for count in args.viewers:
            trials = [] if args.baseline_only else [(True, interval) for interval in args.rebuild_intervals]
            if not args.pilot_only:
                trials.insert(0, (False, 0))
            for pilot, interval in trials:
                directory = Path(root) / f"{count}-{interval}"
                app.config["NEOERMAC_SNAPSHOT_PILOT_DIR"] = str(directory) if pilot else None
                app.extensions.pop("ermac_snapshot_store", None)
                result = trial(app, schema, directory, count, pilot, args.seconds, args.output.parent / str(interval),
                               interval if pilot else 0, args.burst, args.display_edit, args.burst_edits,
                               args.service_writers, args.mixed_writes)
                results.append(result)
                args.output.write_text(json.dumps(results, indent=2), encoding="utf-8")
                print(f"{result['mode']} {count}: p95 {result['p95_ms']:.1f} ms", flush=True)


if __name__ == "__main__":
    main()
