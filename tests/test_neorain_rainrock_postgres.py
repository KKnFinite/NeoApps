"""Rainrock first-insert conflicts and additive migration in disposable schemas."""
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, time, timedelta
from threading import Barrier
from unittest import TestCase, skipUnless
from unittest.mock import patch
from sqlalchemy import event, inspect, text
from app.extensions import db
from app.models import Gateway, NeoRainReportEntry, NeoRainOperationalSetting, NeoRainStaffingPlan, SortDateOperation
from app.services.neorain_daily_briefing import BriefingConflict, save_inputs
from app.services.neorain_reports import report_facts
from app.services.neorain_ground_time_settings_schema import ensure_neorain_ground_time_settings_table
from tests import test_neorain_rainrock_dashboard as dashboard
from tests import test_neorain_overrides_postgres as pg


@skipUnless(pg.URI,'Requires disposable loopback PostgreSQL')
class RainrockPostgresTest(TestCase):
    def setUp(self):
        with patch.object(dashboard.daily.fixtures,'RainOverrideTest',pg.RainOverridePostgresTest):
            dashboard.RainrockDashboardTest.setUp(self)
    post=dashboard.RainrockDashboardTest.post
    state=dashboard.RainrockDashboardTest.state

    def test_effective_plans_precreation_rollover_history_and_scope(self):
        first = self.operation
        gateway = self.f.gateway
        other = Gateway(code="ONT", name="Ontario")
        db.session.add(other)
        db.session.flush()

        def operation(days, name="night", site=gateway):
            op = SortDateOperation(gateway_id=site.id, gateway_code=site.code, sort_name=name,
                                   sort_date=first.sort_date + timedelta(days=days))
            db.session.add(op)
            db.session.flush()
            return op

        second, third, day, foreign = operation(1), operation(2), operation(1, "day"), operation(1, site=other)
        hub, shift, load = "briefing_hub_staffing_planned", "shift_planned_to_work", "load_unload_planned_to_work"

        def facts(op):
            return report_facts(op)[0]

        def save(op, values, current=True):
            before = facts(op)
            save_inputs(op, values, {key: before[key]["version"] for key in values}, self.f.actor.id, current=current)
            db.session.commit()

        save(first, {hub: "0", shift: "12", load: "35"})
        stale = facts(second)[shift]["version"]
        save(first, {shift: "13"})
        with self.assertRaises(BriefingConflict):
            save_inputs(second, {shift: "90", "actual_volume": "7"}, {shift: stale, "actual_volume": 0},
                        self.f.actor.id, current=True)
        db.session.rollback()
        for op in (second, third):
            fields = facts(op)
            self.assertEqual([fields[k]["value"] for k in (hub, shift, load, "briefing_ramp_staffing_planned")],
                             ["0", "13", "35", "48"])
            self.assertIsNone(fields["actual_volume"]["value"])
        for op in (day, foreign):
            fields = facts(op)
            self.assertTrue(all(fields[k]["value"] is None for k in (hub, shift, load)))
        save(second, {load: "40"})
        save(first, {shift: "99"}, current=False)
        self.assertEqual(facts(first)[shift]["value"], "99")
        self.assertEqual(facts(second)[shift]["value"], "13")
        self.assertEqual(facts(third)["briefing_ramp_staffing_planned"]["value"], "53")
        save(second, {shift: ""})
        self.assertIsNone(facts(third)["briefing_ramp_staffing_planned"]["value"])
        save(second, {shift: "0"})
        self.assertEqual(facts(third)["briefing_ramp_staffing_planned"]["value"], "40")
        self.assertEqual(facts(first)[load]["value"], "35")
        self.assertTrue(all(row.updated_by_user_id == self.f.actor.id for row in NeoRainStaffingPlan.query))

    def test_future_edits_without_an_open_sort_and_archived_cutoff(self):
        op = self.operation
        key = "shift_planned_to_work"
        tomorrow = SortDateOperation(gateway_id=op.gateway_id, gateway_code=op.gateway_code,
                                     sort_name=op.sort_name, sort_date=op.sort_date + timedelta(days=1))
        db.session.add(tomorrow)
        with patch.dict(self.app.config, CURRENT_GATEWAY_LOCAL_DATETIME_OVERRIDE=
                        datetime.combine(op.sort_date - timedelta(days=1), time(12))):
            save_inputs(op, {key: "4"}, {key: 0}, self.f.actor.id)
        db.session.commit()
        first = NeoRainStaffingPlan.query.one()
        self.assertTrue(first.carries_forward)
        tomorrow.archived_at_utc = first.created_at
        db.session.commit()
        save_inputs(op, {key: "5"}, {key: first.id}, self.f.actor.id, current=True)
        db.session.commit()
        self.assertEqual(report_facts(tomorrow)[0][key]["value"], "4")

    def test_legacy_manual_hub_plan_is_local_and_google_cannot_replace_it(self):
        op = self.operation
        key = "briefing_hub_staffing_planned"
        for name, value, source in ((key, "0", "manual"), ("hub_planned_working", "22", "google"),
                                    ("briefing_ramp_staffing_planned", "320", "manual")):
            db.session.add(NeoRainReportEntry(gateway_id=op.gateway_id, sort_date_operation_id=op.id,
                sort_date=op.sort_date, sort_name=op.sort_name, field_name=name, value=value, data_source=source))
        db.session.commit()
        fields = report_facts(op)[0]
        self.assertEqual(fields[key]["value"], "0")
        self.assertIsNone(fields["briefing_ramp_staffing_planned"]["value"])
        self.assertIsNone(fields["load_unload_planned_to_work"]["value"])
        save_inputs(op, {key: ""}, {key: fields[key]["version"]}, self.f.actor.id, current=True)
        db.session.commit()
        self.assertIsNone(report_facts(op)[0][key]["value"])

    def test_both_reports_share_one_read_of_the_plan_history(self):
        from app.services.neorain_rainrock import report_projections
        statements = []
        def track(conn, cursor, statement, parameters, context, executemany):
            if "neorain_staffing_plans" in statement:
                statements.append(statement)

        with patch("app.services.neorain_reports.read_google_recap", side_effect=AssertionError("external read")) as reader:
            event.listen(db.engine, "before_cursor_execute", track)
            try:
                report_projections(self.operation, current=False)
            finally:
                event.remove(db.engine, "before_cursor_execute", track)
            reader.assert_not_called()
        self.assertEqual(len(statements), 1)
        self.assertTrue(statements[0].lstrip().startswith("SELECT"))

    def test_table_creation_adopts_only_attributable_upcoming_hub_plan_once(self):
        op = self.operation
        key = "briefing_hub_staffing_planned"
        next_sort = SortDateOperation(gateway_id=op.gateway_id, gateway_code=op.gateway_code,
            sort_name=op.sort_name, sort_date=op.sort_date + timedelta(days=1))
        db.session.add(next_sort)
        for source, value in (("manual", "0"), ("google", "85")):
            db.session.add(NeoRainReportEntry(gateway_id=op.gateway_id, sort_date_operation_id=op.id,
                sort_date=op.sort_date, sort_name=op.sort_name, field_name=key, data_source=source,
                value=value, updated_by_user_id=self.f.actor.id))
        db.session.commit()
        connection = db.session.connection()
        table = NeoRainStaffingPlan.__table__
        table.drop(connection)
        with patch.dict(self.app.config, CURRENT_GATEWAY_LOCAL_DATETIME_OVERRIDE=
                        datetime.combine(op.sort_date - timedelta(days=1), time(12))):
            table.create(connection, checkfirst=True)
            table.create(connection, checkfirst=True)
        self.assertEqual(NeoRainStaffingPlan.query.one().updated_by_user_id, self.f.actor.id)
        self.assertEqual(report_facts(next_sort)[0][key]["value"], "0")
        self.assertEqual(NeoRainReportEntry.query.filter_by(field_name=key).count(), 2)

    test_shared_facts=dashboard.RainrockDashboardTest.test_component_inputs_autosave_to_existing_records_and_share_daily_briefing
    test_default_snapshot=dashboard.RainrockDashboardTest.test_default_snapshot_only_new_sorts_and_per_sort_override_is_immutable_from_setting
    test_atomic_stale=dashboard.RainrockDashboardTest.test_invalid_and_stale_saves_are_atomic_zero_and_percent_are_real
    test_history_scope=dashboard.RainrockDashboardTest.test_historical_scope_gateway_and_permissions
    test_same_row_delays=dashboard.RainrockDashboardTest.test_seven_column_same_row_delays_keep_codes_notes_order_and_mission_identity

    def test_rainrock_and_briefing_simultaneous_first_insert_share_one_identity(self):
        with self.client.session_transaction() as session:cookie=dict(session)
        barrier=Barrier(2);operation_id=self.operation.id
        def save(screen,value):
            client=self.app.test_client()
            with client.session_transaction() as session:session.update(cookie)
            barrier.wait(timeout=5)
            return client.post('/neorain/'+screen+'/inputs?operation_id='+str(operation_id),
                json={'values':{'actual_volume':value},'versions':{'actual_volume':0}}).status_code
        with patch('app.services.neorain_reports.snapshot_current_google',return_value='Fixture'):
            with ThreadPoolExecutor(2) as pool:
                jobs=[pool.submit(save,screen,value) for screen,value in (('rainrock','111'),('daily-briefing','222'))]
                self.assertCountEqual([job.result(timeout=20) for job in jobs],[200,409])
        db.session.expire_all()
        row=NeoRainReportEntry.query.filter_by(field_name='actual_volume',data_source='manual').one()
        self.assertEqual(row.version,1);self.assertIn(row.value,('111','222'))

    def test_concurrent_plan_edits_from_both_reports_keep_one_winner(self):
        with self.client.session_transaction() as session:
            cookie = dict(session)
        gate = Barrier(2)
        operation_id = self.operation.id
        key = "shift_planned_to_work"

        def edit(screen, value):
            client = self.app.test_client()
            with client.session_transaction() as session:
                session.update(cookie)
            gate.wait(timeout=5)
            return client.post(f"/neorain/{screen}/inputs?operation_id={operation_id}",
                               json={"values": {key: value}, "versions": {key: 0}}).status_code

        with ThreadPoolExecutor(2) as pool:
            jobs = [pool.submit(edit, screen, value) for screen, value in (("reports", "0"), ("daily-briefing", "24"))]
            self.assertCountEqual([job.result(timeout=20) for job in jobs], [200, 409])
        plan = NeoRainStaffingPlan.query.one()
        self.assertIn(plan.quantity, (0, 24))
        self.assertEqual(self.state()["fields"][key]["version"], plan.id)
        for invalid in ("-1", "1.5", "NaN", "#VALUE!", "1000000000"):
            self.assertEqual(self.post({key: invalid}, {key: plan.id}).status_code, 400)
        watcher = self.f.fixture._user("plan-watcher", "watcher")
        self.f.fixture._login(watcher)
        self.assertEqual(self.post({key: "7"}, {key: plan.id}).status_code, 403)
        self.assertEqual(NeoRainStaffingPlan.query.count(), 1)

    def test_migration_repeat_run_preserves_old_setting_and_sort_override(self):
        self.post({'planned_fph':'66000'})
        db.session.add(NeoRainOperationalSetting(gateway_id=self.f.gateway.id,gateway_code='RFD',ground_time_threshold_minutes=135))
        db.session.commit()
        db.session.execute(text('ALTER TABLE neorain_operational_settings DROP COLUMN default_planned_fph'));db.session.commit()
        with patch.dict(self.app.config,{'TESTING':False}):
            for _ in range(2):self.assertTrue(ensure_neorain_ground_time_settings_table(self.app))
        self.assertIn('default_planned_fph',{c['name'] for c in inspect(db.engine).get_columns('neorain_operational_settings')})
        setting=NeoRainOperationalSetting.query.one()
        self.assertEqual(setting.ground_time_threshold_minutes,135);self.assertEqual(setting.default_planned_fph,75000)
        self.assertEqual(NeoRainReportEntry.query.filter_by(field_name='planned_fph').one().value,'66000')
