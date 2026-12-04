"""Private NeoErmac snapshot proof. Runs only on disposable loopback PostgreSQL."""
from contextlib import contextmanager
from datetime import date, datetime, time, timedelta
import os
from pathlib import Path
import tempfile
from threading import Thread
import unittest
from uuid import uuid4
from zoneinfo import ZoneInfo

from sqlalchemy import create_engine, event, text
from sqlalchemy.engine import make_url
from werkzeug.serving import make_server

from app import create_app
from app.extensions import db
from app.models import Gateway, GatewayMembership, NeoErmacUldRequest, SortDateMission, SortDateOperation, User
from app.services.access_control import backfill_default_gateway_node_roles, ensure_default_gateway_and_nodes
from app.services.password_policy import set_user_password
from app.services.permission_rules import ensure_default_permission_rules
from app.services.operational_snapshots import FileSnapshotStore, SnapshotPending, SnapshotUnavailable
from app.services.neoermac_live_refresh import NEOERMAC_REFRESH_KEYS
from app.services.live_screen_refresh import save_live_screen_refresh_override
from tests.test_neorain_sort_refresh import configure_sort_window
from app.services.neoermac_building_lineup import BUILDING_LINEUP_BELT_GROUPS, DESTINATION_FIELDS
from tests.neoermac_flight_fixture import bind, master, select as select_lineup


URI = os.environ.get("NEOERMAC_TEST_POSTGRES_URL")
SORT_DATE = date(2026, 12, 2)
OPEN = datetime(2026, 12, 3, 0, 15, tzinfo=ZoneInfo("America/Chicago"))
PASSPHRASE = "NeoErmacLocalFixture87!"
SCREENS = ("upcoming-pulls", "building-lineup", "view-outbound", "door-view")


def assert_disposable(uri):
    url = make_url(uri)
    if url.get_backend_name() != "postgresql" or url.host not in ("localhost", "127.0.0.1") or not (
            url.database or "").startswith("neoermac_test_"):
        raise ValueError("Requires a loopback database named neoermac_test_*.")


def make_app(uri, schema, *, pilot=None, commissioned=False, testing=None):
    assert_disposable(uri)
    config = type("ErmacPilotConfig", (), dict(
        SECRET_KEY="local-ermac-87-disposable-fixture-only", TESTING=not commissioned if testing is None else testing,
        CSRF_PROTECT_TESTING=True,
        NEOERMAC_COORDINATED_PILOT=commissioned,
        SQLALCHEMY_DATABASE_URI=uri, SQLALCHEMY_TRACK_MODIFICATIONS=False, SESSION_COOKIE_SECURE=False,
        SQLALCHEMY_ENGINE_OPTIONS={"pool_size": 8, "max_overflow": 0,
            "connect_args": {"options": f"-csearch_path={schema} -clock_timeout=3000"}},
        CURRENT_GATEWAY_LOCAL_DATETIME_OVERRIDE=OPEN, LIVE_SCREEN_REFRESH_INTERVAL_MS=5000,
        NEOERMAC_SNAPSHOT_PILOT_DIR=pilot, FLIGHT_API_ENABLED=False,
        GOOGLE_MOTHERBRAIN_IMPORT_ENABLED=False, GOOGLE_MOTHERBRAIN_READER_ENABLED=False,
        GOOGLE_SERVICE_ACCOUNT_JSON=None, NEOAPPS_MEMORY_DIAGNOSTICS_ENABLED=False,
    ))
    return create_app(config, auto_bootstrap=False)


def add_mission(operation, index, **overrides):
    values = dict(sort_date_operation=operation, sort_date=operation.sort_date, gateway_code=operation.gateway_code,
        sort_name=operation.sort_name, mission_type="departure", mission_source="manual",
        origin=operation.gateway_code, destination="SDF", assigned_tail_number=f"N{index + 200}UP",
        flight_number=f"UPS87{index:02}", planned_datetime_local=OPEN.replace(tzinfo=None) + timedelta(hours=2),
        departure_status="scheduled", timezone="America/Chicago", wave="1")
    values.update(overrides)
    mission = SortDateMission(**values)
    db.session.add(mission)
    return mission


@contextmanager
def disposable_fixture(missions=4, users=3, *, populated=False, install_pilot=True, roles=()):
    assert_disposable(URI)
    schema = f"neo87_{uuid4().hex}"
    admin = create_engine(URI)
    with admin.begin() as conn:
        conn.execute(text(f"CREATE SCHEMA {schema}"))
    with tempfile.TemporaryDirectory(prefix="neo87-private-") as directory:
        app = make_app(URI, schema, pilot=directory if install_pilot else None)
        try:
            with app.app_context():
                db.create_all()
                if install_pilot:
                    from app.services.neoermac_publication_fence import install
                    with db.engine.begin() as migration:
                        install(migration)
                gateway = ensure_default_gateway_and_nodes()
                ensure_default_permission_rules()
                configure_sort_window(gateway, SORT_DATE)
                for screen in NEOERMAC_REFRESH_KEYS:
                    save_live_screen_refresh_override(gateway, screen, 5)
                operation = SortDateOperation(gateway=gateway, gateway_code="RFD", sort_name="night", sort_date=SORT_DATE)
                db.session.add(operation)
                for index in range(missions):
                    mission = add_mission(operation, index, **({
                        "pure_pull_time_local": time(1, index % 60),
                        "mix_pull_time_local": time(2, index % 60),
                    } if populated else {}))
                    slots = 24 if populated else 4
                    if index < slots:
                        schedule = bind(mission, gateway)
                        runout, field = divmod(index, len(DESTINATION_FIELDS))
                        select_lineup(gateway, BUILDING_LINEUP_BELT_GROUPS[runout][0],
                                      DESTINATION_FIELDS[field], schedule.id)
                for index in range(users):
                    role = roles[index] if roles else ("grandmaster" if index % 5 == 0 else "watcher")
                    user = User(username=f"pilot{index}", email=f"pilot{index}@example.test",
                                first_name=f"Pilot {index}", last_name="Fixture", role=role,
                                email_verified_at=datetime.utcnow())
                    set_user_password(user, PASSPHRASE)
                    db.session.add(user)
                    db.session.flush()
                    backfill_default_gateway_node_roles(user, role=role)
                    if populated and index < 20:
                        for door in ("D1", "D4"):
                            db.session.add(NeoErmacUldRequest(gateway_id=gateway.id, sort_date_operation_id=operation.id,
                                requested_by_user_id=user.id, door=door, a1_count=index + 1))
                db.session.commit()
                operation_id = operation.id
            yield app, operation_id, directory, schema
        finally:
            with app.app_context():
                db.session.remove()
                db.engine.dispose()
            with admin.begin() as conn:
                conn.execute(text(f"DROP SCHEMA {schema} CASCADE"))
            admin.dispose()


def state_path(screen, revision="initial"):
    extra = "&door=D1" if screen == "door-view" else ""
    return f"/neoermac/{screen}/state?revision={revision}{extra}"


def set_session(app, client, index=0):
    """Select a real synthetic account; the browser suite independently uses the login form."""
    with app.app_context():
        user = User.query.filter_by(username=f"pilot{index}").one()
        user_id, version = str(user.id), user.auth_session_version
    with client.session_transaction() as session:
        session.update(_user_id=user_id, _fresh=True, auth_session_version=version)


@contextmanager
def disposable_writer_binding(app):
    from app.services.neoermac_publication_fence import bind_coordinator
    assert_disposable(app.config["SQLALCHEMY_DATABASE_URI"])
    group = "neo87_fixture_" + uuid4().hex
    with app.app_context(), db.engine.begin() as conn:
        login = conn.scalar(text("SELECT quote_ident(session_user)"))
        conn.exec_driver_sql(f"CREATE ROLE {group} NOLOGIN")
        conn.exec_driver_sql(f"GRANT {group} TO {login}")
        bind_coordinator(conn, group)
    try:
        yield
    finally:
        with app.app_context(), db.engine.begin() as conn:
            conn.exec_driver_sql(f"DROP ROLE {group}")


class FileSnapshotTest(unittest.TestCase):
    def test_independent_process_reads_and_invalidates_the_same_file(self):
        import subprocess
        import sys
        with tempfile.TemporaryDirectory() as path:
            one = FileSnapshotStore(path)
            one.deliver(["scope"], lambda previous: "parent", max_age=10)
            child_code = """import sys
from app.services.operational_snapshots import FileSnapshotStore
store = FileSnapshotStore(sys.argv[1])
assert store.deliver(['scope'], lambda previous: 'wrong', max_age=10) == 'parent'
store.invalidate()
store.deliver(['scope'], lambda previous: 'after restart', max_age=10)
"""
            subprocess.run([sys.executable, "-c", child_code, path], check=True, timeout=15)
            self.assertEqual(one.deliver(["scope"], lambda previous: self.fail("should reuse"), max_age=10),
                             "after restart")

    def test_urgent_commit_immediately_after_file_replace_defers_delivery(self):
        from unittest.mock import patch

        with tempfile.TemporaryDirectory() as directory:
            writer = FileSnapshotStore(directory)
            publisher = FileSnapshotStore(directory)
            atomic = publisher._atomic
            family = ("ermac", 1)

            def replace_then_reopen(path, data):
                atomic(path, data)
                writer.invalidate(family, urgent=True)

            with patch.object(publisher, "_atomic", replace_then_reopen):
                with self.assertRaisesRegex(SnapshotPending, "Lifecycle changed"):
                    publisher.deliver(["scope"], lambda _: "finalized", max_age=30, family=family)
            self.assertEqual(writer.deliver(["scope"], lambda _: "reopened", max_age=30, family=family),
                             "reopened")

    def test_scoped_dirty_coalescing_uses_publication_time_and_prioritizes_transitions(self):
        from unittest.mock import patch

        with tempfile.TemporaryDirectory() as directory:
            store = FileSnapshotStore(directory)
            first, other = ("ermac", 1), ("ermac", 2)
            counter = iter(range(1, 10))

            def read(family):
                return store.deliver(family, lambda _: next(counter), max_age=30, family=family, min_interval=5)

            with patch("app.services.operational_snapshots.time.time", return_value=20) as now:
                self.assertEqual(read(first), 1)
                self.assertEqual(read(other), 2)
                for moment in (21, 22, 24):
                    now.return_value = moment
                    store.invalidate(first)
                    self.assertEqual(read(first), 1)
                    self.assertEqual(read(other), 2)
                now.return_value = 25
                self.assertEqual(read(first), 3)
                self.assertEqual(read(other), 2)
                now.return_value = 26
                store.invalidate(first, urgent=True)
                store.invalidate(first)
                self.assertEqual(read(first), 4)
                self.assertEqual(read(other), 2)
                now.return_value = 56
                self.assertEqual(read(first), 5)

    def test_ordinary_commit_during_publish_keeps_revision_dirty_and_serves_coherent_data(self):
        from unittest.mock import patch

        with tempfile.TemporaryDirectory() as directory:
            one, two = FileSnapshotStore(directory), FileSnapshotStore(directory)
            family, scope = ("ermac", 1), ["outbound", 1]

            def raced(previous):
                self.assertIsNone(previous)
                two.invalidate(family)
                return {"committed": 1}

            with patch("app.services.operational_snapshots.time.time", return_value=10) as now:
                result = one.deliver(scope, raced, max_age=30, family=family, min_interval=5)
                self.assertEqual(result, {"committed": 1})
                now.return_value = 14
                self.assertEqual(two.deliver(scope, lambda _: self.fail("throttled"),
                                             max_age=30, family=family, min_interval=5), result)
                now.return_value = 15
                self.assertEqual(two.deliver(scope, lambda _: {"committed": 2},
                                             max_age=30, family=family, min_interval=5), {"committed": 2})
                self.assertEqual(one.deliver(scope, lambda _: self.fail("memo must observe replace"),
                                             max_age=30, family=family, min_interval=5), {"committed": 2})
                with patch("app.services.operational_snapshots.json.loads") as decode:
                    self.assertEqual(one.deliver(scope, lambda _: self.fail("warm read"),
                                                 max_age=30, family=family, min_interval=5), {"committed": 2})
                decode.assert_not_called()

    def test_compiled_door_revision_only_depends_on_authorized_payload(self):
        from app.services.neoermac_transport import door_delivery, prepare_door_delivery

        def projection(hidden_count, own_count):
            return prepare_door_delivery({"state": {"door": "D1"}, "workspace": {
                "operation_id": 1, "on_the_way_events": [],
                "requests": [("D2", 99, {"count": hidden_count}), ("D3", 5, {"count": own_count})],
            }})

        args = ({"D1"}, 5, ["sort-1"], {"state": "live"})
        v1, visible = door_delivery(projection(42, 7), *args, prior="")
        self.assertEqual(visible["state"]["requests"], [{"count": 7}])
        self.assertEqual(door_delivery(projection(43, 7), *args, prior=v1), (v1, None))
        v2, updated = door_delivery(projection(43, 8), *args, prior=v1)
        self.assertNotEqual(v2, v1)
        self.assertEqual(updated["state"]["requests"], [{"count": 8}])

    def test_bounded_timer_cancels_and_avoids_physical_close(self):
        from unittest.mock import patch
        from flask import Flask
        from app.services.background_deadlines import arm_bounded_deadline

        app = Flask(__name__)
        start = datetime(2026, 12, 3, 6)
        close = start + timedelta(minutes=10)
        invoked = []
        timers = []

        class Timer:
            def __init__(self, seconds, callback):
                self.callback = callback
                self.cancelled = False
                timers.append(self)

            def start(self):
                pass

            def cancel(self):
                self.cancelled = True

        with patch("app.services.background_deadlines.utcnow", return_value=start) as now, patch("threading.Timer", Timer):
            arm_bounded_deadline(app, "k", close, close, invoked.append)
            self.assertFalse(timers)
            deadline = start + timedelta(minutes=5)
            arm_bounded_deadline(app, "k", deadline, close, lambda: invoked.append("run"))
            arm_bounded_deadline(app, "k", deadline, close, lambda: invoked.append("duplicate"))
            self.assertEqual(len(timers), 1)
            now.return_value = deadline
            timers[0].callback()
            self.assertEqual(invoked, ["run"])
            arm_bounded_deadline(app, "k", deadline, close, lambda: invoked.append("after-close"))
            now.return_value = close
            timers[1].callback()
            self.assertEqual(invoked, ["run"])
            now.return_value = start
            arm_bounded_deadline(app, "k", deadline, close, lambda: invoked.append("cancelled"))
            arm_bounded_deadline(app, "k", None, close, lambda: invoked.append("disabled"))
            self.assertTrue(timers[2].cancelled)
            timers[2].callback()
            self.assertEqual(invoked, ["run"])

    def test_shared_versions_atomic_hint_failure_and_bounds(self):
        with tempfile.TemporaryDirectory() as path:
            one = FileSnapshotStore(path, max_bytes=2000, max_entry=500)
            two = FileSnapshotStore(path, max_bytes=2000, max_entry=500)
            self.assertEqual(one.deliver(["a"], lambda previous: "v1", max_age=10), "v1")
            self.assertEqual(two.deliver(["a"], lambda previous: self.fail("republished warm"), max_age=10), "v1")
            two.invalidate()

            def interrupted(previous):
                two.invalidate()
                return "must not publish"

            with self.assertRaisesRegex(SnapshotPending, "changed"):
                one.deliver(["a"], interrupted, max_age=10)
            self.assertEqual(one.deliver(["a"], lambda prior: prior + ".2", max_age=10), "v1.2")
            with self.assertRaisesRegex(SnapshotUnavailable, "limit"):
                one.deliver(["big"], lambda previous: "x" * 500, max_age=10)
            for index in range(20):
                one.deliver([index], lambda previous: "x" * 200, max_age=10)
            self.assertLessEqual(sum(f.stat().st_size for f in Path(path).glob("*.snapshot")), 2000)


@unittest.skipUnless(URI, "Requires disposable loopback PostgreSQL.")
class ErmacSnapshotTest(unittest.TestCase):
    def test_commits_rollback_missed_hint_finalization_and_reopen(self):
        with disposable_fixture() as (app, operation_id, directory, schema):
            other = make_app(URI, schema, pilot=directory)
            client, worker = app.test_client(), other.test_client()
            set_session(app, client)
            set_session(other, worker)
            first = client.get(state_path("view-outbound")).get_json()
            self.assertEqual(first["lifecycle"]["state"], "live", first)
            published = list(Path(directory).glob("*.snapshot"))
            self.assertEqual(len(published), 1)
            before = published[0].stat().st_mtime_ns
            statements = []
            with other.app_context():
                event.listen(db.engine, "before_cursor_execute", lambda conn, cur, sql, *args: statements.append(sql))
            unchanged = worker.get(state_path("view-outbound", first["revision"])).get_json()
            self.assertFalse(unchanged["changed"])
            self.assertTrue(statements)
            for table in ("sort_date_missions", "sort_date_parking_assignments", "neoermac_building_lineups",
                          "neoermac_door_pulls", "neoermac_uld_requests"):
                self.assertFalse(any(table in sql.lower() for sql in statements), table)
            self.assertEqual(published[0].stat().st_mtime_ns, before)
            with app.app_context():
                mission = SortDateMission.query.first()
                mission.flight_number = "ROLLBACK"
                db.session.flush()
                db.session.rollback()
            self.assertFalse(worker.get(state_path("view-outbound", first["revision"])).get_json()["changed"])
            with app.app_context():
                for mission in SortDateMission.query:
                    mission.ramp_load_completed_at_utc = datetime.utcnow()
                db.session.commit()
            self.assertEqual(worker.get(state_path("view-outbound")).get_json()["lifecycle"]["state"], "grace")
            for instance in (app, other):
                instance.config["CURRENT_GATEWAY_LOCAL_DATETIME_OVERRIDE"] = OPEN + timedelta(minutes=15)
            from app.services.neoermac_snapshot_pilot import pilot_store
            with app.app_context():
                pilot_store().invalidate()
            for screen in SCREENS:
                final = worker.get(state_path(screen)).get_json()
                self.assertEqual(final["lifecycle"]["state"], "finalized", (screen, final))
                self.assertFalse(final["refresh"]["auto_refresh_enabled"])
            with app.app_context():
                operation = db.session.get(SortDateOperation, operation_id)
                late = add_mission(operation, 66)
                db.session.commit()
                self.assertEqual(late.departure_status, "scheduled")
            self.assertEqual(client.get(state_path("view-outbound")).get_json()["lifecycle"]["state"], "finalized")
            with other.app_context():
                # An external writer bypasses the model event hook.
                db.session.execute(text("UPDATE sort_date_missions SET departure_status='cancelled' WHERE flight_number='UPS8766'"))
                db.session.commit()
            from unittest.mock import patch
            with patch("app.services.neoermac_snapshot_pilot.MAX_AGE_SECONDS", 0):
                self.assertEqual(client.get(state_path("view-outbound")).get_json()["lifecycle"]["state"], "finalized")
            with other.app_context():
                db.session.execute(text("UPDATE sort_date_missions SET flight_number='MISSEDHINT' WHERE flight_number='UPS8702'"))
                db.session.commit()
            with patch("app.services.neoermac_snapshot_pilot.MAX_AGE_SECONDS", 0), patch(
                    "app.services.neoermac_snapshot_pilot.MAX_UNCHANGED_PROJECTION_AGE_SECONDS", 0):
                self.assertNotIn("MISSEDHINT", client.get(state_path("view-outbound")).get_json()["content_html"])
            with app.app_context():
                SortDateMission.query.filter_by(flight_number="UPS8700").one().ramp_load_completed_at_utc = None
                db.session.commit()
            self.assertEqual(client.get(state_path("view-outbound")).get_json()["lifecycle"]["state"], "live")
            with app.app_context():
                db.session.execute(text("UPDATE sort_date_missions SET departure_status='cancelled'"))
                db.session.commit()
            restarted = make_app(URI, schema, pilot=Path(directory) / "after-restart")
            fresh = restarted.test_client()
            set_session(restarted, fresh)
            self.assertIn("no-applicable-departures", fresh.get(state_path("view-outbound")).get_json()["lifecycle"]["blockers"])
            for instance in (other, restarted):
                with instance.app_context():
                    db.engine.dispose()

    def test_lifecycle_publication_race_leaves_viewer_live_until_ordinary_refresh(self):
        from unittest.mock import patch

        with disposable_fixture() as (app, _, _, _):
            client = app.test_client()
            set_session(app, client)
            initial = client.get(state_path("view-outbound")).get_json()
            with patch.object(FileSnapshotStore, "deliver", side_effect=SnapshotPending("transition raced")):
                reply = client.get(state_path("view-outbound", initial["revision"]))
            self.assertEqual(reply.status_code, 200)
            payload = reply.get_json()
            self.assertTrue(payload["publication_pending"])
            self.assertFalse(payload["changed"])
            self.assertTrue(payload["refresh"]["auto_refresh_enabled"])
            self.assertEqual(payload["revision"], initial["revision"])
            self.assertNotIn("lifecycle", payload)
            self.assertNotIn("content_html", payload)
            self.assertEqual(client.get(state_path("view-outbound", initial["revision"])).status_code, 200)

    def test_warm_lineup_common_delta_does_not_mutate_the_cached_projection(self):
        with disposable_fixture() as (app, _, _, _):
            client = app.test_client()
            set_session(app, client)
            path = state_path("building-lineup")
            full = client.get(path).get_json()
            self.assertIn("destination_choices", full["state"])
            with_common = client.get(path + "&common=" + full["common_version"]).get_json()
            self.assertNotIn("destination_choices", with_common["state"])
            self.assertEqual(client.get(path).get_json()["state"], full["state"])

    def test_door_private_activity_revocation_and_physical_boundary(self):
        with disposable_fixture() as (app, operation_id, _, schema):
            owner, other = app.test_client(), app.test_client()
            set_session(app, owner, 1)
            set_session(app, other, 2)
            with app.app_context():
                employee = User.query.filter_by(username="pilot1").one()
                gateway = Gateway.query.filter_by(code="RFD").one()
                db.session.add(NeoErmacUldRequest(gateway_id=gateway.id, sort_date_operation_id=operation_id,
                    requested_by_user_id=employee.id, door="D4", a1_count=8))
                db.session.commit()
            self.assertIn("D4", [r["door"] for r in owner.get(state_path("door-view")).get_json()["state"]["requests"]])
            self.assertNotIn("D4", [r["door"] for r in other.get(state_path("door-view")).get_json()["state"]["requests"]])
            self.assertEqual(owner.get(state_path("door-view")).headers["Cache-Control"], "private, no-store")

            with app.app_context():
                employee = User.query.filter_by(username="pilot1").one()
                GatewayMembership.query.filter_by(user_id=employee.id).one().is_active = False
                db.session.commit()
            denied = owner.get(state_path("door-view"))
            self.assertIn(denied.status_code, (302, 403))
            self.assertNotIn(b"UPS87", denied.data)
            app.config["CURRENT_GATEWAY_LOCAL_DATETIME_OVERRIDE"] = OPEN.replace(hour=5, minute=0)
            paused = other.get(state_path("view-outbound")).get_json()
            self.assertFalse(paused["changed"])
            self.assertFalse(paused["refresh"]["auto_refresh_enabled"])

    def test_shared_pull_fragments_contain_only_request_local_csrf(self):
        import re
        from app.services.neoermac_building_lineup import DESTINATION_FIELDS
        from tests.neoermac_flight_fixture import bind, select as select_lineup

        with disposable_fixture(users=6) as (app, _, directory, _):
            first, second, viewer = app.test_client(), app.test_client(), app.test_client()
            for client, actor in ((first, 0), (second, 5), (viewer, 1)):
                set_session(app, client, actor)
            with app.app_context():
                mission = SortDateMission.query.first()
                mission.pure_pull_time_local = time(1, 15)
                gateway = Gateway.query.filter_by(code="RFD").one()
                master = bind(mission, gateway)
                select_lineup(gateway, "green_runout", DESTINATION_FIELDS[0], master.id)
                db.session.commit()

            for screen in ("upcoming-pulls", "door-view"):
                def fragment(client):
                    response = client.get(state_path(screen))
                    self.assertEqual(response.status_code, 200)
                    packet = response.get_json()
                    return packet["board_html"] if screen == "upcoming-pulls" else packet["state"]["pull_content_html"]

                fields = [re.search(r'name="csrf_token" value="([^"]+)"', fragment(client)) for client in (first, second)]
                self.assertTrue(all(fields), screen)
                self.assertNotEqual(fields[0].group(1), fields[1].group(1), screen)
                self.assertNotIn('name="csrf_token"', fragment(viewer))
                for snapshot in Path(directory).glob("*.snapshot"):
                    data = snapshot.read_text(encoding="utf-8")
                    self.assertNotIn(fields[0].group(1), data)
                    self.assertNotIn(fields[1].group(1), data)

    def test_outstanding_work_operation_fence_and_gateway_scope(self):
        from app.services.neoermac_snapshot_pilot import completion_blockers, open_physical_window
        from tests.neoermac_flight_fixture import master

        with disposable_fixture() as (app, operation_id, _, _):
            client = app.test_client()
            set_session(app, client)
            with app.app_context():
                operation = db.session.get(SortDateOperation, operation_id)
                gateway = operation.gateway
                for mission in SortDateMission.query:
                    mission.ramp_load_completed_at_utc = datetime.utcnow()
                missing = master(gateway, "UPS-MISSING", "ONT")
                select_lineup(gateway, "green_runout", DESTINATION_FIELDS[4], missing.id)
                db.session.flush()
                self.assertIn("missing-master-departure", tuple(completion_blockers(gateway, operation)))
                select_lineup(gateway, "green_runout", DESTINATION_FIELDS[4], None)
                request = NeoErmacUldRequest(gateway=gateway, sort_date_operation_id=operation_id, door="D1", a1_count=1)
                db.session.add(request)
                db.session.flush()
                self.assertEqual(tuple(completion_blockers(gateway, operation)), ())
                db.session.delete(request)
                db.session.flush()
                self.assertEqual(tuple(completion_blockers(gateway, operation)), ())
                other_gateway = Gateway(code="SDF", name="Other", is_active=True)
                db.session.add(other_gateway)
                db.session.flush()
                self.assertIsNone(open_physical_window(other_gateway, operation))
                db.session.rollback()

            wrong_sort = client.get(state_path("view-outbound") + f"&snapshot_operation={operation_id + 1}").get_json()
            self.assertFalse(wrong_sort["changed"])
            self.assertFalse(wrong_sort["refresh"]["auto_refresh_enabled"])

    def test_manual_hold_competing_requests_and_frozen_archive_replay(self):
        import re
        from concurrent.futures import ThreadPoolExecutor
        from sqlalchemy import select
        from app.services.node_finalization import AUDIT, CAPSULE

        with disposable_fixture() as (app, operation_id, directory, schema):
            client, other, viewer = app.test_client(), app.test_client(), app.test_client()
            for each, actor in ((client, 0), (other, 0), (viewer, 1)):
                set_session(app, each, actor)

            def csrf(each):
                markup = each.get("/neoermac/settings").get_data(as_text=True)
                field = re.search(r'name="csrf_token" value="([^"]+)"', markup)
                return field.group(1) if field else ""

            def state():
                response = client.get(state_path("view-outbound"))
                self.assertEqual(response.status_code, 200, response.data)
                return response.get_json()["lifecycle"]

            def advance_to(minutes):
                app.config["CURRENT_GATEWAY_LOCAL_DATETIME_OVERRIDE"] = OPEN + timedelta(minutes=minutes)

            def mark_all(ready):
                with app.app_context():
                    for mission in SortDateMission.query:
                        mission.ramp_load_completed_at_utc = datetime.utcnow() if ready else None
                    db.session.commit()

            def submit(each, token, **form):
                return each.post("/neoermac/settings", data=dict(csrf_token=token, sort_name="night", **form))

            token, other_token = csrf(client), csrf(other)
            self.assertTrue(token and other_token)
            viewer_html = viewer.get("/neoermac/view-outbound").get_data(as_text=True)
            viewer_token = re.search(r'name="csrf-token" content="([^"]+)"', viewer_html).group(1)
            self.assertEqual(submit(viewer, viewer_token, action="reopen", operation_id=operation_id,
                                    generation=0).status_code, 403)
            self.assertEqual(submit(client, token, action="duration", minutes=7).status_code, 400)
            self.assertEqual(submit(client, token, action="duration", minutes=5).status_code, 302)
            mark_all(True)
            self.assertEqual(state()["state"], "grace")
            advance_to(2)
            mark_all(False)
            self.assertEqual(state()["state"], "live")
            advance_to(3)
            mark_all(True)
            self.assertEqual(state()["state"], "grace")
            self.assertEqual(submit(client, token, action="duration", minutes=10).status_code, 302)
            advance_to(7)
            self.assertEqual(state()["state"], "grace")
            advance_to(8)
            from unittest.mock import patch
            from app.services.node_finalization import current_state
            with patch("app.services.neoermac_final_capsule.capture", side_effect=SnapshotUnavailable("Test capture failure")):
                self.assertEqual(client.get(state_path("view-outbound")).status_code, 503)
            with app.app_context():
                self.assertEqual(current_state(operation_id, "ermac")["phase"], "grace")
                self.assertFalse(db.session.execute(select(CAPSULE)).all())
            first = state()
            self.assertEqual(first["state"], "finalized")
            first_generation = first["generation"]

            root = f"/neoermac/finalized/{operation_id}/{first_generation}/"
            replay = {name: client.get(root + name) for name in ("upcoming", "lineup", "outbound", "door")}
            self.assertTrue(all(response.status_code == 200 for response in replay.values()))
            self.assertNotIn("workspace", replay["door"].get_json())
            self.assertEqual(submit(client, token, action="reopen", operation_id=operation_id + 1,
                                    generation=first_generation).status_code, 409)
            form = dict(action="reopen", operation_id=operation_id, generation=first_generation)
            with ThreadPoolExecutor(2) as workers:
                results = [workers.submit(submit, each, valid_token, **form)
                           for each, valid_token in ((client, token), (other, other_token))]
                self.assertEqual(sorted(result.result().status_code for result in results), [302, 409])
            self.assertEqual(state()["state"], "reopened")
            advance_to(13)
            mark_all(False)
            self.assertEqual(state()["state"], "reopened")
            advance_to(14)
            mark_all(True)
            self.assertEqual(state()["state"], "reopened")
            advance_to(18)
            second = state()
            self.assertEqual(second["state"], "finalized")
            self.assertGreater(second["generation"], first_generation)
            form["generation"] = second["generation"]
            self.assertEqual(submit(client, token, **form).status_code, 302)
            advance_to(20)
            mark_all(False)
            self.assertEqual(state()["state"], "reopened")
            advance_to(28)
            self.assertEqual(state()["state"], "live")

            with app.app_context():
                kinds = db.session.execute(select(AUDIT.c.kind).order_by(AUDIT.c.generation)).scalars().all()
                self.assertEqual(kinds, ["qualified", "qualification_lost", "qualified", "grace_expired_finalized",
                                         "manually_reopened", "hold_expired_finalized", "manually_reopened", "hold_expired"])
                self.assertEqual(len(db.session.execute(select(CAPSULE)).all()), 2)
                operation = db.session.get(SortDateOperation, operation_id)
                operation.archived_at_utc = datetime.utcnow()
                SortDateMission.query.first().assigned_tail_number = "ARCHIVED"
                db.session.commit()
            restarted = make_app(URI, schema, pilot=Path(directory) / "after-archive")
            restarted.config["CURRENT_GATEWAY_LOCAL_DATETIME_OVERRIDE"] = OPEN + timedelta(days=1)
            fresh = restarted.test_client()
            set_session(restarted, fresh)
            try:
                for screen, response in replay.items():
                    after = fresh.get(root + screen)
                    self.assertEqual(after.status_code, 200)
                    self.assertEqual(after.data, response.data, screen)
                self.assertEqual(fresh.get(root + "outbound").headers["Cache-Control"], "private, no-store")
                with restarted.app_context():
                    foreign_gateway = Gateway(code="SDF", name="Other", is_active=True)
                    db.session.add(foreign_gateway)
                    db.session.flush()
                    foreign = dict(db.session.execute(select(CAPSULE).where(
                        CAPSULE.c.operation_id == operation_id, CAPSULE.c.generation == first_generation)).mappings().one())
                    foreign.update(gateway_id=foreign_gateway.id, operation_id=operation_id + 1)
                    db.session.execute(CAPSULE.insert().values(**foreign))
                    db.session.commit()
                self.assertEqual(fresh.get(f"/neoermac/finalized/{operation_id + 1}/{first_generation}/outbound").status_code,
                                 404)
                with restarted.app_context():
                    employee = User.query.filter_by(username="pilot0").one()
                    employee.auth_session_version += 1
                    db.session.commit()
                self.assertIn(fresh.get(root + "outbound").status_code, (302, 403))
            finally:
                with restarted.app_context():
                    db.engine.dispose()

    def test_restart_recovers_pending_one_shot_without_more_viewer_requests(self):
        import time as walltime
        from datetime import timezone
        from threading import Event
        from unittest.mock import patch
        from app.services.node_finalization import STATE, current_state

        with disposable_fixture() as (app, operation_id, directory, schema):
            with app.app_context():
                for mission in SortDateMission.query:
                    mission.ramp_load_completed_at_utc = datetime.utcnow()
                db.session.commit()
                self.assertEqual(current_state(operation_id, "ermac")["phase"], "grace")
            restarted = make_app(URI, schema, pilot=Path(directory) / "restart-with-pending-deadline")
            restarted.config["NEOERMAC_PILOT_ARM_DEADLINES"] = True
            client = restarted.test_client()
            set_session(restarted, client)
            start = OPEN.astimezone(timezone.utc).replace(tzinfo=None)
            monotonic = walltime.monotonic()
            committed = Event()
            invalidate = FileSnapshotStore.invalidate

            def now(*args):
                return start + timedelta(seconds=walltime.monotonic() - monotonic)

            def checked_invalidation(store, *args, **kwargs):
                invalidate(store, *args, **kwargs)
                committed.set()

            with app.app_context():
                db.session.execute(STATE.update().where(STATE.c.operation_id == operation_id)
                                   .values(deadline=start + timedelta(seconds=1.5)))
                db.session.commit()
            try:
                with patch("app.services.background_deadlines.utcnow", now), patch(
                        "app.services.neoermac_snapshot_pilot.clock", now), patch(
                        "app.services.operational_snapshots.FileSnapshotStore.invalidate", checked_invalidation):
                    self.assertEqual(client.get(state_path("view-outbound")).get_json()["lifecycle"]["state"], "grace")
                    self.assertTrue(committed.wait(8))
                    with restarted.app_context():
                        self.assertEqual(current_state(operation_id, "ermac")["phase"], "finalized")
            finally:
                with restarted.app_context():
                    db.engine.dispose()

    def test_full_restart_recovers_from_archive_startup_with_zero_viewer_requests(self):
        import subprocess
        import sys
        from datetime import timezone
        from sqlalchemy import select
        from app.services.node_finalization import AUDIT, CAPSULE, STATE, change_duration, current_state
        from app.services.neoermac_snapshot_pilot import clock, open_physical_window, reconcile

        worker_code = r"""
import sys
from datetime import timedelta, timezone
from threading import Event
from unittest.mock import patch

from sqlalchemy import event, text
from app.extensions import db
from app.services.background_deadlines import ArchiveDeadlines, EXTENSION
from app.services.neoscorpion_spear_decisions import initialize_delivery_heartbeat
from app.services.operational_snapshots import FileSnapshotStore
from tests.test_neoermac_snapshot_pilot import OPEN, URI, make_app

class StartupTimer:
    def __init__(self, seconds, callback):
        pass
    def start(self):
        pass
    def cancel(self):
        pass

schema, path, mode = sys.argv[1:]
app = make_app(URI, schema, pilot=path)
app.config["NEOERMAC_PILOT_ARM_DEADLINES"] = True
start = OPEN.astimezone(timezone.utc).replace(tzinfo=None)
now = start + {"before": timedelta(), "after": timedelta(minutes=5),
               "after-reopen": timedelta(minutes=12), "closed": timedelta(hours=5)}[mode]
app.config["CURRENT_GATEWAY_LOCAL_DATETIME_OVERRIDE"] = OPEN + (now - start)
committed = Event()
invalidator = FileSnapshotStore.invalidate
discovery = []
checkouts = []

def invalidated(store, *args, **kwargs):
    invalidator(store, *args, **kwargs)
    committed.set()

with app.app_context():
    @event.listens_for(db.engine, "before_cursor_execute")
    def count(conn, cursor, statement, *args):
        if "JOIN sort_date_operations" in statement and "node_finalization_pilot_state" in statement:
            discovery.append(1)

    @event.listens_for(db.engine, "checkout")
    def checkout(*args):
        checkouts.append(1)

def normal_archive_plan(at, **kwargs):
    db.session.execute(text("SELECT 1"))
    return {}, at + timedelta(minutes=10)

with patch("app.services.background_deadlines.utcnow", return_value=now), patch(
        "app.services.background_deadlines.plan", normal_archive_plan), patch.object(
        ArchiveDeadlines, "run_weather"), patch.object(FileSnapshotStore, "invalidate", invalidated):
    if mode.startswith("after"):
        initialize_delivery_heartbeat(app)
        archive = app.extensions[EXTENSION]
        assert committed.wait(10), "No finalization after recovery"
    else:
        archive = ArchiveDeadlines(app, StartupTimer)
        archive.archive_deadline = archive.deadline = archive.safety = now
        archive.wake(archive.generation)
        timers = app.extensions.get("bounded_transition_deadlines", {}).get("entries", {})
        assert checkouts == [1], checkouts  # Recovery shares the startup SQL checkout.
        assert len(timers) == (1 if mode == "before" else 0), timers
        assert not committed.is_set()
    assert discovery == [1], discovery
    with app.app_context():
        archive.recover_node_deadlines(now)
        assert discovery == [1], discovery
"""
        with disposable_fixture() as (app, operation_id, directory, schema):
            with app.app_context():
                for mission in SortDateMission.query:
                    mission.ramp_load_completed_at_utc = datetime.utcnow()
                db.session.commit()
                deadline = OPEN.astimezone(timezone.utc).replace(tzinfo=None) + timedelta(minutes=4)
                db.session.execute(STATE.update().where(STATE.c.operation_id == operation_id)
                                   .values(deadline=deadline))
                db.session.commit()
                db.engine.dispose()
            for mode in ("before", "closed", "after"):
                # Entire worker exits between boots. Each new worker starts with
                # an empty local directory and gets no WSGI viewer request.
                subprocess.run([sys.executable, "-c", worker_code, schema, str(Path(directory) / mode), mode],
                               check=True, timeout=30)
                with app.app_context():
                    self.assertEqual(current_state(operation_id, "ermac")["phase"],
                                     "finalized" if mode == "after" else "grace")
            app.config["CURRENT_GATEWAY_LOCAL_DATETIME_OVERRIDE"] = OPEN + timedelta(minutes=6)
            with app.app_context():
                operation = db.session.get(SortDateOperation, operation_id)
                gateway = operation.gateway
                actor = User.query.filter_by(username="pilot0").one()
                state = current_state(operation_id, "ermac")
                change_duration(gateway.id, "ermac", operation.sort_name, 5, actor.id, clock(gateway))
                result = reconcile(gateway, operation, open_physical_window(gateway, operation), actor=actor.id,
                                   expected_generation=state["generation"])
                self.assertEqual(result["phase"], "reopened")
                db.session.commit()
                db.engine.dispose()
            subprocess.run([sys.executable, "-c", worker_code, schema,
                            str(Path(directory) / "after-reopen"), "after-reopen"], check=True, timeout=30)
            with app.app_context():
                self.assertEqual(current_state(operation_id, "ermac")["phase"], "finalized")
                self.assertEqual(len(db.session.execute(select(CAPSULE)).all()), 2)
                self.assertEqual(db.session.execute(select(AUDIT.c.kind).order_by(AUDIT.c.generation)).scalars().all(),
                                 ["qualified", "grace_expired_finalized", "manually_reopened", "hold_expired_finalized"])

    def test_browser_final_packet_and_frozen_reload(self):
        from playwright.sync_api import expect, sync_playwright

        with disposable_fixture() as (app, operation_id, _, _):
            server = make_server("127.0.0.1", 0, app, threaded=True)
            thread = Thread(target=server.serve_forever, daemon=True)
            thread.start()
            origin = f"http://127.0.0.1:{server.server_port}"
            try:
                with sync_playwright() as playwright:
                    for engine, width in (("chromium", 1440), ("webkit", 390)):
                        with self.subTest(engine=engine), getattr(playwright, engine).launch() as browser:
                            context = browser.new_context(viewport={"width": width, "height": 850},
                                is_mobile=width < 500, has_touch=width < 500)
                            with app.app_context():
                                for mission in SortDateMission.query:
                                    mission.ramp_load_completed_at_utc = None
                                db.session.commit()
                            login = context.new_page()
                            login.goto(origin + "/login")
                            login.locator("[name=email]").fill("pilot0@example.test")
                            login.locator("[name=password]").fill(PASSPHRASE)
                            login.locator('form button[type=submit]').first.click()
                            login.wait_for_url(lambda url: "/login" not in url, timeout=10000)
                            login.close()
                            context.clock.install(time=OPEN)

                            page = context.new_page()
                            for screen in SCREENS:
                                app.config["CURRENT_GATEWAY_LOCAL_DATETIME_OVERRIDE"] = OPEN
                                query = "?door=D1" if screen == "door-view" else ""
                                address = origin + f"/neoermac/{screen}" + query
                                with page.expect_response(lambda reply: f"/{screen}/state?" in reply.url,
                                        timeout=10000) as live:
                                    self.assertEqual(page.goto(address).status, 200)
                                self.assertTrue(live.value.json()["refresh"]["auto_refresh_enabled"], screen)
                                with app.app_context():
                                    for mission in SortDateMission.query:
                                        mission.ramp_load_completed_at_utc = datetime.utcnow()
                                    db.session.commit()
                                app.config["CURRENT_GATEWAY_LOCAL_DATETIME_OVERRIDE"] = OPEN + timedelta(minutes=15)

                                with page.expect_response(lambda reply: f"/{screen}/state?" in reply.url
                                        and reply.ok and reply.json()["refresh"]["reason"] == "finalized",
                                        timeout=14000) as final:
                                    page.wait_for_timeout(5600)
                                self.assertFalse(final.value.json()["refresh"]["auto_refresh_enabled"], screen)
                                requests = []
                                def collect(req):
                                    if "/state?" in req.url:
                                        requests.append(req.url)

                                page.on("request", collect)
                                page.evaluate("""() => {
                                    Object.defineProperty(document, "hidden", {value:true, configurable:true});
                                    document.dispatchEvent(new Event("visibilitychange"));
                                }""")
                                with app.app_context():
                                    SortDateMission.query.first().ramp_load_completed_at_utc = None
                                    db.session.commit()
                                page.clock.fast_forward(20000)
                                page.evaluate("""() => {
                                    delete document.hidden;
                                    document.dispatchEvent(new Event("visibilitychange"));
                                    dispatchEvent(new Event("pageshow"));
                                }""")
                                page.clock.fast_forward(20000)
                                self.assertEqual(requests, [], screen)
                                page.remove_listener("request", collect)
                                with page.expect_response(lambda reply: f"/{screen}/state?" in reply.url,
                                        timeout=10000) as reopened:
                                    page.reload()
                                self.assertEqual(reopened.value.json()["lifecycle"]["state"], "live", screen)
                            with app.app_context():
                                for mission in SortDateMission.query:
                                    mission.ramp_load_completed_at_utc = datetime.utcnow()
                                db.session.commit()
                            app.config["CURRENT_GATEWAY_LOCAL_DATETIME_OVERRIDE"] = OPEN + timedelta(minutes=30)
                            with page.expect_response(lambda reply: "/view-outbound/state?" in reply.url,
                                    timeout=10000) as published:
                                page.goto(origin + "/neoermac/view-outbound")
                            self.assertEqual(published.value.json()["lifecycle"]["state"], "finalized")
                            page.goto(origin + "/neoermac/settings")
                            page.get_by_label("Finalization period").select_option("5")
                            page.get_by_role("button", name="SAVE PERIOD").click()
                            expect(page.get_by_label("Finalization period")).to_have_value("5")
                            page.get_by_role("button", name="REOPEN NODE").click()
                            expect(page.get_by_text("Night Sort · Reopened", exact=False)).to_be_visible()
                            with page.expect_response(lambda reply: "/view-outbound/state?" in reply.url,
                                    timeout=10000) as manually_reopened:
                                page.goto(origin + "/neoermac/view-outbound")
                            self.assertEqual(manually_reopened.value.json()["lifecycle"]["state"], "reopened")
                            self.assertTrue(manually_reopened.value.json()["refresh"]["auto_refresh_enabled"])
                            page.on("request", collect)
                            requests.clear()
                            page.clock.set_system_time(OPEN.replace(hour=5, minute=0))
                            page.clock.fast_forward(30000)
                            self.assertEqual(requests, [])
                            context.close()
                            # Return the shared fixture to a live, empty state before
                            # the other engine starts at the scripted opening time.
                            app.config["CURRENT_GATEWAY_LOCAL_DATETIME_OVERRIDE"] = OPEN + timedelta(minutes=36)
                            with app.app_context():
                                from app.services.node_finalization import change_duration
                                from app.services.neoermac_snapshot_pilot import clock
                                operation = db.session.get(SortDateOperation, operation_id)
                                for mission in SortDateMission.query:
                                    mission.ramp_load_completed_at_utc = None
                                change_duration(operation.gateway_id, "ermac", "night", 15, 1, clock(operation.gateway))
                                db.session.commit()
                            reset = app.test_client()
                            set_session(app, reset)
                            self.assertEqual(reset.get(state_path("view-outbound")).get_json()["lifecycle"]["state"],
                                             "live")
            finally:
                server.shutdown()
                server.server_close()
                thread.join(5)
