"""Round-trip authority changes using only a disposable loopback PostgreSQL schema."""
import re
import unittest
from unittest.mock import patch

from sqlalchemy import event, select

from app.extensions import db
from app.models import (
    NeoSektorBallmatCount, NeoSektorBallmatWaveCount, NeoSektorOpenBayState,
    NeoSektorSortState, NeoSektorWaveState,
)
from app.services import neosektor_sheets_compat as sheets
from app.services.neosektor_live_counts import native_uld_summary
from tests import test_gateway_shell as fixtures
from tests.neoraiden_fixtures import busy_sort, record_attendance, record_counts, record_pull_roster
from tests import test_neoraiden as raiden
from tests.test_neoraiden import seed_sort
from tests.test_sektor_ermac_performance_postgres import URI, postgres


@unittest.skipUnless(URI, "Requires disposable loopback PostgreSQL")
class SektorRaidenMigrationTest(unittest.TestCase):
    def setUp(self):
        postgres(self, fixtures, lambda: fixtures.GatewayShellTest.setUp(self))

    tearDown = fixtures.GatewayShellTest.tearDown
    test_gateway_and_sort_isolation = raiden.RaidenTest.test_gateway_and_sort_isolation_and_read_only_current
    test_source_revocation_invalidates_etag = raiden.RaidenTest.test_native_projection_identity_and_revalidation

    def test_conditional_read_skips_mission_projection_and_tracks_committed_sources(self):
        from app.models import SortDateMission, SortDateParkingAssignment
        op = busy_sort(self.gateway)
        path = f"/neoraiden/state?gateway=RFD&operation_id={op.id}"
        first = self.client.get(path)
        self.assertEqual(first.status_code, 200)
        def unchanged(tag):
            return self.client.get(path, headers={'If-None-Match': tag})

        statements = []
        def record(conn, cursor, statement, *unused):
            statements.append(statement)
        event.listen(db.engine, 'before_cursor_execute', record)
        try:
            self.assertEqual(unchanged(first.headers['ETag']).status_code, 304)
        finally:
            event.remove(db.engine, 'before_cursor_execute', record)
        self.assertFalse(any('sort_date_missions.flight_number' in sql for sql in statements))
        self.assertFalse(any(sql.lstrip().split()[0].upper() in ('INSERT','UPDATE','DELETE') for sql in statements))

        mission = SortDateMission.query.filter_by(sort_date_operation_id=op.id, flight_number='FX202').one()
        mission.assigned_tail_number = 'N900TEST'
        db.session.commit()
        changed = unchanged(first.headers['ETag'])
        self.assertEqual(changed.status_code, 200)
        self.assertIn('N900TEST', changed.json['html'])
        assignment = SortDateParkingAssignment.query.filter_by(sort_date_operation_id=op.id).first()
        db.session.delete(assignment)
        db.session.commit()
        removed = unchanged(changed.headers['ETag'])
        self.assertEqual(removed.status_code, 200)
        record_attendance(op)
        attendance = unchanged(removed.headers['ETag'])
        self.assertEqual(attendance.status_code, 200)
        bay = NeoSektorOpenBayState.query.filter_by(side='EAST').one()
        bay.open_count += 1
        db.session.commit()
        updated = unchanged(attendance.headers['ETag'])
        self.assertEqual(updated.status_code, 200)
        self.assertRegex(updated.json['html'], r'<tr data-openings>\s*<th[^>]*>Openings</th><td>3</td><td>3</td>')

    def test_pull_timing_reads_plans_in_the_authorized_mission_projection(self):
        from datetime import datetime, time
        from app.models import GatewayNodeRole, NeoNode, SortDateMission

        op = seed_sort(self.gateway)
        record_pull_roster(op)
        self.app.config["CURRENT_GATEWAY_LOCAL_DATETIME_OVERRIDE"] = datetime.combine(op.sort_date, time(21))
        self.user.role = "watcher"
        scorpion = NeoNode.query.filter_by(code="scorpion").one()
        GatewayNodeRole.query.filter_by(node_id=scorpion.id).update({"is_active": False})
        mission = SortDateMission.query.filter_by(flight_number="FX101").one()
        mission.pure_pull_time_local = time(23, 52)
        mission.mix_pull_time_local = time(0, 51)
        op.window_minutes = 5
        db.session.commit()
        path = f"/neoraiden/state?gateway=RFD&operation_id={op.id}"

        statements = []

        def record(_conn, _cursor, statement, *_):
            statements.append(statement)

        engine = db.engine
        event.listen(engine, "before_cursor_execute", record)
        try:
            with patch("requests.sessions.Session.request", side_effect=AssertionError("external HTTP")):
                initial = self.client.get(path)
        finally:
            event.remove(engine, "before_cursor_execute", record)
        self.assertEqual(initial.status_code, 200)
        self.assertRegex(initial.json["html"], r'data-value-color="on-time">00:02</span>')
        self.assertRegex(initial.json["html"], r'data-value-color="on-time">00:57</span>')
        mission_reads = [sql for sql in statements if sql.startswith("SELECT sort_date_missions.")]
        self.assertEqual(len(mission_reads), 1)
        for column in ("flight_number", "pure_pull_time_local", "mix_pull_time_local"):
            self.assertIn(f"sort_date_missions.{column}", mission_reads[0])
        self.assertEqual(sum("UNION ALL" in sql and "neoermac_door_pulls" in sql for sql in statements), 1)
        self.assertFalse(any(re.search(r"\b(?:INSERT INTO|UPDATE \w|DELETE FROM|MERGE INTO)\b", sql) for sql in statements))

        op.window_minutes = 4
        db.session.commit()
        changed = self.client.get(path, headers={"If-None-Match": initial.headers["ETag"]})
        self.assertEqual(changed.status_code, 200)
        self.assertRegex(changed.json["html"], r'data-value-color="late">00:02</span>')
        self.assertRegex(changed.json["html"], r'data-value-color="late">00:57</span>')
        unchanged = self.client.get(path, headers={"If-None-Match": changed.headers["ETag"]})
        self.assertEqual(unchanged.status_code, 304)

    def test_cutover_and_rollback_preserve_native_evidence(self):
        op = seed_sort(self.gateway)
        record_counts(self.gateway, op)
        models = (NeoSektorSortState, NeoSektorWaveState, NeoSektorBallmatWaveCount,
                  NeoSektorBallmatCount, NeoSektorOpenBayState)

        def rows():
            return [db.session.execute(select(m.__table__).order_by(m.id)).all() for m in models]

        evidence = rows()
        path = f"/neoraiden/state?gateway=RFD&operation_id={op.id}"
        with patch.object(sheets, "_get_worksheet", side_effect=AssertionError("Google worksheet access")), \
             patch("requests.sessions.Session.request", side_effect=AssertionError("external HTTP")):
            for mode in (sheets.NEO_PRIMARY_GOOGLE_MIRROR, sheets.NEO_ONLY, sheets.NEO_PRIMARY_GOOGLE_MIRROR):
                sheets.change_neosektor_integration_mode(self.gateway, mode)
                db.session.expire_all()
                self.assertEqual(sheets.neosektor_integration_mode(self.gateway), mode)
                self.assertFalse(sheets.neosektor_google_mirror_writes_enabled(self.gateway))
                native = native_uld_summary(self.gateway, op.sort_date, op.sort_name)
                self.assertEqual([w["west"] for w in native["waves"]], [0, 7])
                response = self.client.get(path)
                self.assertEqual(response.status_code, 200)
                self.assertRegex(response.json["html"], r'<tr data-openings>\s*<th[^>]*>Openings</th><td>2</td><td>3</td>')
                self.assertEqual(rows(), evidence)
