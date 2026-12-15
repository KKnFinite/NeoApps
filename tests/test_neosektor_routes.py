from tests.css_contracts import stylesheet_source
from tests.html_contracts import document, assert_mobile_drawer
from tests.sql_contracts import is_vendor_identity_read, measure_authority_reads
import re
import unittest
from datetime import date, datetime, time, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

from sqlalchemy import event
from sqlalchemy.orm import Session

from app import create_app
from app.extensions import db
from app.models import (
    GatewayMembership,
    GatewayNodeRole,
    NeoErmacUldRequest,
    NeoNode,
    NeoSektorBallmatCount,
    NeoSektorBallmatWaveCount,
    NeoSektorBayStatus,
    NeoSektorDriverRouteSetting,
    NeoSektorOpenBayState,
    NeoSektorOperationalSetting,
    NeoSektorSortState,
    NeoSektorUldOnTheWayEvent,
    NeoSektorWaveState,
    PermissionRule,
    PortalAppAccess,
    SortDateOperation,
    SortDateMission,
    User,
)
from app.services.access_control import ensure_default_gateway_and_nodes
from app.services.permission_rules import ensure_default_permission_rules
from app.services.password_policy import set_user_password
from app.services.gateway_matrix import save_gateway_matrix
from app.services.neosektor_live_counts import (
    NeoSektorOperationalStateBundle,
    _numeric_wave_left_to_unload,
    _driver_wave_route,
    driver_routing_state_payload,
)
from app.services.sort_timeline import ensure_sort_timeline_settings
from app.services.uld_requests import (
    active_on_the_way_events,
    active_request_views,
    send_uld_on_the_way,
    update_uld_request,
)


class NeoSektorRoutesTest(unittest.TestCase):
    def test_fresh_driver_signal_projection_budget_and_canonical_poll_equivalence(self):
        from app.services import access_control

        self._login_approved_user(role="simulator")
        day = date(2026, 9, 8)
        self._add_sort_operation(day, "night")
        self._set_sort_window("night", time(22), time(2))
        self.app.config["CURRENT_GATEWAY_LOCAL_DATETIME_OVERRIDE"] = datetime(2026, 9, 9, 0, 30)
        self.assertEqual(self.client.post('/neosektor/tunnel-conductor/wave', json={"wave":"first", "value":8}).status_code, 200)

        def fresh(url, budget):
            # Discard the outer fixture's Flask-Login user/identity map. Include
            # the real per-request user/session-validation SELECT in every budget.
            db.session.remove()
            self.context.pop()
            try:
                with self.app.app_context():
                    response, sql, commits, _ = self._capture_get_metrics(url)
            finally:
                self.context.push()
            self.assertEqual(response.status_code, 200)
            if url.startswith('/neosektor/driver-routing/version?'):
                reads = [s for s in sql if s.startswith(('select', 'with'))]
                self.assertEqual(len(reads), budget)
                self.assertEqual(sum('from users left outer join neoscorpion_vendor_accounts' in s
                                     for s in reads), 1)
            else:
                self._assert_read_budget(sql, budget)
            self.assertEqual(commits, 0)
            self.assertFalse(any(s.startswith(("insert", "update", "delete")) for s in sql))
            return response.json, sql

        prime = access_control.prime_lightweight_live_request_scope
        def prior_prime(*args, **kwargs):
            kwargs.pop("include_sektor_routing_signal", None)
            return prime(*args, **kwargs)

        signal_url = f'/neosektor/driver-routing/version?sort_date={day}&sort_name=night'
        canonical_url = '/neosektor/driver-routing/state'
        initial, _ = fresh(canonical_url, 10)  # Parent/sort collection now share one read.
        self.assertEqual(initial["state"]["routing_watch"]["sort_date"], str(day))
        revision = initial["revision"]
        for changed in (False, True):
            with self.subTest(changed=changed):
                if changed:
                    with self.app.app_context():
                        self.assertEqual(self.client.post('/neosektor/tunnel-conductor/wave', json={"wave":"first", "value":12}).status_code, 200)
                with patch.object(access_control, "prime_lightweight_live_request_scope", side_effect=prior_prime):
                    before, _ = fresh(signal_url, 3)
                after, sql = fresh(signal_url, 2)
                self.assertEqual(after, before)
                self.assertEqual(sum("from users" in s for s in sql), 1)
                self.assertEqual(sum("neosektor_sort_states.updated_at" in s and "gateway_memberships" in s for s in sql), 1)
                state, _ = fresh(canonical_url+'?revision='+revision, 10 if changed else 8)
                self.assertEqual(state["changed"], changed)
                if changed:
                    self.assertNotEqual(after["version"], initial["state"]["routing_watch"]["version"])
                    self.assertEqual(state["state"]["routing_watch"]["version"], after["version"])
                repeat, _ = fresh(signal_url, 2)
                self.assertEqual(repeat, after)
        # A date with no sort cannot inherit the previous Night's signal.
        missing_url = signal_url.replace(str(day), str(day+timedelta(days=1)))
        missing, _ = fresh(missing_url, 2)
        self.assertTrue(missing["version"].startswith("-|"))

    def test_driver_priority_excludes_empty_before_ranking_and_limiting(self):
        from types import SimpleNamespace
        from app.services.neosektor_live_counts import _driver_bay_priority

        for statuses, disabled, expected in (
            (["Empty"] * 5, (), []),
            (["Empty", "Light", "Empty", "Empty", "Empty"], (), [2]),
            (["Empty", "Full", "Empty", "Empty", "Light"], (), [2, 5]),
            (["Light", "Moderate", "Full", "Overflowing", "Light"], (), [4, 3, 2]),
            (["Full"] * 5, (), [5, 4, 3]),  # Preserve descending bay-number ties.
            (["Empty", "Full", "Empty", "Empty", "Light"], (2,), [5]),
        ):
            with self.subTest(statuses=statuses, disabled=disabled):
                sides = {"east": {"label":"EAST", "bays":[]}, "west": {"label":"WEST", "bays":[]}}
                routes = []
                for number, status in enumerate(statuses, 1):
                    sides["east" if number <= 3 else "west"]["bays"].append({"bay_name":f"Bay {number}", "status":status})
                    routes.append(SimpleNamespace(route_name=f"BAY {number} PRIORITY ENABLED",
                                                  route_value="false" if number in disabled else "true"))
                priority = _driver_bay_priority(sides, routes)
                self.assertEqual([b["bay_name"] for b in priority], [f"Bay {n}" for n in expected])
                self.assertEqual([b["rank_label"] for b in priority], ["1st", "2nd", "3rd"][:len(expected)])
                self.assertTrue(all(b["status"] != "Empty" for b in priority))

    def test_driver_priority_live_refresh_adds_removes_and_reranks_without_get_writes(self):
        css = Path("app/static/css/neosektor_driver_routing.css").read_text(encoding="utf-8")
        self.assertIn(".blueprint-neosektor .neosektor-driver-priority-card[hidden] { display:none; }", css)
        self._login_approved_user(role="simulator")
        self._add_sort_operation(date.today(), "night")
        self._set_sort_window("night", time(0), time(23, 59, 59))
        self.app.config["CURRENT_GATEWAY_LOCAL_DATETIME_OVERRIDE"] = datetime.combine(date.today(), time(23))
        url = "/neosektor/driver-routing/state"
        initial = self.client.get(url).json
        self.assertEqual(initial["state"]["routing"]["bay_priority"], [])
        revision = initial["revision"]
        for side, bay, status, expected in (
            ("east", "Bay 2", "Full", [2]),
            ("west", "Bay 5", "Light", [2, 5]),
            ("east", "Bay 2", "Empty", [5]),
            ("west", "Bay 5", "Empty", []),
        ):
            with self.subTest(bay=bay, status=status):
                result = self.client.post('/neosektor/ballmat/update?side='+side,
                    json={"side":side, "bay_statuses":{bay:status}})
                self.assertEqual(result.status_code, 200)
                response, sql, commits, _ = self._capture_get_metrics(url+'?revision='+revision)
                self.assertEqual(response.status_code, 200)
                self.assertTrue(response.json["changed"])
                revision = response.json["revision"]
                priority = response.json["state"]["routing"]["bay_priority"]
                self.assertEqual([b["bay_name"] for b in priority], [f"Bay {n}" for n in expected])
                self.assertEqual([b["rank_label"] for b in priority], ["1st", "2nd"][:len(expected)])
                self.assertEqual(commits, 0)
                self.assertFalse(any(s.startswith(("insert", "update", "delete")) for s in sql))
                for suffix in ("", "?tv=1"):
                    dom = document(self.client.get('/neosektor/driver-routing'+suffix))
                    visible = [c for c in dom.findall(**{"data-driver-priority-index":None}) if "hidden" not in c.attrs]
                    self.assertEqual([c.one(**{"data-driver-bay-name":None}).text for c in visible], [str(n) for n in expected])

    def test_warm_initial_render_query_budgets_and_state_equivalence(self):
        from flask import request, template_rendered
        from app.neonodes.neosektor import routes
        from app.services import neosektor_live_counts as service
        from app.services import gateway_matrix

        self._login_approved_user(role="simulator")
        # The UTC/server date is later than the active Chicago night sort.
        sort_date = date(2026, 9, 8)
        self._add_sort_operation(sort_date, "night")
        self._set_sort_window("night", time(22), time(2))
        self.app.config["CURRENT_GATEWAY_LOCAL_DATETIME_OVERRIDE"] = datetime(2026, 9, 9, 0, 30)
        bundle = service.NeoSektorOperationalStateBundle.load(
            self.gateway, sort_date=sort_date, include_routing=True,
        )
        bundle.sort_state.active_wave = "2ND WAVE"
        for index, row in enumerate(bundle.ballmat_wave_counts, 1):
            row.count = index + 7
        for row in bundle.ballmats:
            row.spotter_mode = 2
            row.mode_version = 3
            row.right_first, row.right_second, row.right_open = 2, 3, 1
        for row in bundle.open_bays:
            row.open_count = 4
        for row in bundle.bay_statuses:
            row.status = "Full"
        bundle.driver_routing_state_payload()  # Establish durable, already-current state.
        db.session.commit()

        original_load = service.NeoSektorOperationalStateBundle.load
        original_revision = routes.neosektor_state_revision
        original_cached = gateway_matrix.request_cached

        def prior_candidates(namespace, key, resolve):
            if namespace in {"gateway.initial_page_operation_candidates", "gateway.discharge_operation_candidates"}:
                return resolve()
            return original_cached(namespace, key, resolve)

        def prior_load(*args, **kwargs):
            # Starting-main initial-render loader choices, not the live endpoint.
            if request.endpoint == "neosektor.live_counts":
                kwargs["initialize"] = True
            elif request.endpoint in {"neosektor.ebm", "neosektor.wbm"}:
                kwargs["include_routing"] = False
            return original_load(*args, **kwargs)

        def prior_revision(*args, **kwargs):
            kwargs.pop("sort_date", None)
            kwargs.pop("sort_name", None)
            return original_revision(*args, **kwargs)

        def measured(path):
            rendered = {}
            def capture(_sender, template, context, **extra):
                for key in ("state", "summary", "waves", "sides", "operational_settings",
                            "integration", "refresh_status", "ballmat_routing", "live_revision"):
                    if key in context:
                        rendered[key] = context[key]
            with template_rendered.connected_to(capture, self.app), measure_authority_reads() as scope_sql:
                response, sql, commits, _ = self._capture_get_metrics(path)
            self.assertIn(len(scope_sql), (5, 6))
            for statement in scope_sql:
                normalized = " ".join(statement.lower().split())
                self.assertTrue(normalized.startswith('select '))
                sql.remove(normalized)
            # Dashboard/settings acquire the physical schedule for the shell.
            # Discharge already accounted for its timeline before matrix gating.
            if path in ('/neosektor', '/neosektor/settings', '/neosektor/discharge'):
                matrix = [s for s in sql if 'from gateway_sort_matrix ' in s]
                self.assertEqual(len(matrix), 1)
                sql.remove(matrix[0])
                if path != '/neosektor/discharge':
                    timeline = [s for s in sql if 'from sort_timeline_sort_settings ' in s]
                    self.assertEqual(len(timeline), 1)
                    sql.remove(timeline[0])
            self.assertEqual(response.status_code, 200)
            self.assertEqual(commits, 0)
            self.assertFalse(any(s.startswith(("insert", "update", "delete")) for s in sql))
            return rendered, sum(s.startswith(("select", "with")) for s in sql), sql

        for slug, before_budget, after_budget in (
            ("", 9, 9), ("live-counts", 29, 21), ("tunnel-conductor", 23, 21),
            ("ebm", 24, 21), ("wbm", 24, 21), ("driver-routing", 22, 20),
            ("discharge", 17, 16), ("settings", 11, 11),
        ):
            path = "/neosektor" + ("/" + slug if slug else "")
            with self.subTest(page=slug or "dashboard"):
                self.client.get(path)  # Warm access/template state, identical both sides.
                with patch.object(service.NeoSektorOperationalStateBundle, "load", side_effect=prior_load), \
                     patch.object(routes, "neosektor_state_revision", side_effect=prior_revision), \
                     patch.object(gateway_matrix, "request_cached", side_effect=prior_candidates):
                    before, before_count, _ = measured(path)
                # Pass 2 isolates just candidate reuse from the earlier loader work.
                with patch.object(gateway_matrix, "request_cached", side_effect=prior_candidates):
                    uncached, uncached_count, uncached_sql = measured(path)
                with patch.object(routes, "neosektor_state_revision", wraps=original_revision) as revision:
                    after, after_count, sql = measured(path)
                self.assertEqual(after, before)
                self.assertEqual(after, uncached)
                reused = slug in {"tunnel-conductor", "ebm", "wbm", "driver-routing", "discharge"}
                self.assertEqual(uncached_count - after_count, int(reused))
                if reused:
                    candidates = lambda rows: [s for s in rows if
                        "from sort_date_operations where sort_date_operations.gateway_code =" in s]
                    self.assertEqual(len(candidates(uncached_sql)), 2)
                    self.assertEqual(candidates(uncached_sql)[0], candidates(uncached_sql)[1])
                    self.assertEqual(len(candidates(sql)), 1)
                # Current shared shell adds vendor isolation and the joined
                # authorization scope. Keep exact totals and all savings deltas.
                self._assert_read_budget(sql, after_budget, shell_scope=True)
                self.assertEqual((before_count, after_count), (before_budget + 2, after_budget + 2))
                if revision.called:
                    self.assertEqual(revision.call_args.kwargs["sort_date"], sort_date)
                    self.assertEqual(revision.call_args.kwargs["sort_name"], "night")
                    self.assertEqual(sum("from neosektor_operational_settings" in s for s in sql), 1)
                if slug in {"ebm", "wbm"}:
                    self.assertEqual(after["state"]["spotters"], before["state"]["spotters"])

    def test_initial_operation_candidate_reuse_keeps_time_scope_and_request_boundaries(self):
        from types import SimpleNamespace
        from app.services.gateway_matrix import current_operations_for_gateway

        operation = self._add_sort_operation(date(2026, 9, 8), "night")
        self._set_sort_window("night", time(22), time(2))
        operation_id = operation.id
        gateway_id = self.gateway.id
        sql = []
        def capture(_conn, _cursor, statement, _params, _context, _many):
            normalized = " ".join(statement.lower().split())
            if "from sort_date_operations where sort_date_operations.gateway_code =" in normalized:
                sql.append(normalized)
        def current(at, gateway=None):
            return [row.id for row in current_operations_for_gateway(gateway or self.gateway, now=at)]

        event.listen(db.engine, "before_cursor_execute", capture)
        try:
            with self.app.test_request_context("/neosektor/ebm"):
                self.assertEqual(current(datetime(2026, 9, 9, 1, 59)), [operation_id])
                self.assertEqual(current(datetime(2026, 9, 9, 2)), [])
                self.assertEqual(len(sql), 1)  # Window selection is NOT cached.
                self.assertEqual(current(datetime(2026, 9, 10, 1)), [])
                self.assertEqual(len(sql), 2)  # A different local date needs new candidates.
                other = SimpleNamespace(id=gateway_id, code="OTHER")
                self.assertEqual(current(datetime(2026, 9, 9, 1), other), [])
                self.assertEqual(len(sql), 3)
                db.session.rollback()
                self.assertEqual(current(datetime(2026, 9, 9, 1)), [operation_id])
                self.assertEqual(len(sql), 4)
            with self.app.test_request_context("/neosektor/ebm"):
                self.assertEqual(current(datetime(2026, 9, 9, 1)), [operation_id])
                self.assertEqual(len(sql), 5)  # Even a shared app context cannot leak a snapshot.
            # Non-target page/mutation behavior is deliberately unchanged.
            for path, method in (("/neosektor/live-counts", "GET"), ("/neosektor/ebm", "POST")):
                with self.app.test_request_context(path, method=method):
                    before = len(sql)
                    current(datetime(2026, 9, 9, 1))
                    current(datetime(2026, 9, 9, 1))
                    self.assertEqual(len(sql) - before, 2)
        finally:
            event.remove(db.engine, "before_cursor_execute", capture)

    def test_live_counts_initial_render_uses_read_only_missing_sort_defaults(self):
        from app.services.neosektor_live_counts import NeoSektorOperationalStateBundle

        self._login_approved_user(role="simulator")
        self.client.get("/neosektor")  # Establish existing access separately.
        db.session.commit()
        with patch.object(NeoSektorOperationalStateBundle, "load", wraps=NeoSektorOperationalStateBundle.load) as load:
            response, sql, commits, _ = self._capture_get_metrics("/neosektor/live-counts")
        self.assertEqual(response.status_code, 200)
        self.assertFalse(load.call_args.kwargs["initialize"])
        self.assertEqual(commits, 0)
        self.assertFalse(any(s.startswith(("insert", "update", "delete")) for s in sql))
        self.assertEqual(NeoSektorSortState.query.count(), 0)
        self.assertEqual(NeoSektorBallmatCount.query.count(), 0)
        self.assertIn(b"data-live-route", response.data)

    def test_driver_routing_signal_cost_and_routing_mutations(self):
        self._login_approved_user(role="simulator")
        self._add_sort_operation(date.today(), "night")
        self._set_sort_window("night", time(0), time(23, 59, 59))
        self.app.config["CURRENT_GATEWAY_LOCAL_DATETIME_OVERRIDE"] = datetime.combine(date.today(), time(23))
        state_url = "/neosektor/driver-routing/state"
        initial = self.client.get(state_url).get_json()
        scope = initial["state"]["routing_watch"]
        signal_url = f'/neosektor/driver-routing/version?sort_date={scope["sort_date"]}&sort_name={scope["sort_name"]}'
        def measured(url, expected):
            response, sql, commits, _ = self._capture_get_metrics(url)
            self.assertEqual(response.status_code, 200)
            self._assert_read_budget(sql, expected)
            self.assertFalse(any(s.startswith(("insert", "update", "delete")) for s in sql))
            self.assertEqual(commits, 0)
            return response.get_json()
        self.assertEqual(measured(signal_url, 1)["version"], scope["version"])
        self.assertFalse(measured(state_url + "?revision=" + initial["revision"], 7)["changed"])
        # Each existing write endpoint commits a signal with the routing inputs.
        changes = [
            ("ballmat/update?side=east", {"side": "east", "waves": {"first": {"count": 3}}}),
            ("ballmat/update?side=west", {"side": "west", "waves": {"second": {"count": 4}}}),
            ("ballmat/update?side=east", {"side": "east", "open_bays": 2}),
            ("ballmat/update?side=west", {"side": "west", "bay_statuses": {"Bay 4": "Full"}}),
            ("tunnel-conductor/wave", {"wave": "first", "value": 8}),
            ("tunnel-conductor/wave", {"wave": "second", "value": 9}),
            ("tunnel-conductor/offset", {"west_offset": 3}),
            ("tunnel-conductor/settings", {"first_override": "west", "second_override": "east"}),
            ("tunnel-conductor/settings", {"first_override": "auto", "bay_priority_enabled": {"Bay 4": False}}),
            ("tunnel-conductor/settings", {"down_timer_minutes": 7, "first_modifier": 30}),
        ]
        previous = scope["version"]
        revision = initial["revision"]
        for path, payload in changes:
            with self.subTest(path=path, payload=payload):
                response = self.client.post("/neosektor/" + path, json=payload)
                self.assertEqual(response.status_code, 200, response.get_data(as_text=True))
                # The fixture's user ORM row expires after commit: include its
                # reload, as a fresh production request would (2 vs warm 1).
                signal = measured(signal_url, 2)
                self.assertNotEqual(signal["version"], previous)
                current = measured(state_url + "?revision=" + revision, 9)
                self.assertTrue(current["changed"])
                self.assertEqual(current["state"]["routing_watch"], {key: signal[key] for key in scope})
                self.assertEqual(measured(signal_url, 1), signal)
                revision, previous = current["revision"], signal["version"]

    def test_driver_routing_signal_is_scoped_read_only_and_transactional(self):
        from app.services.neosektor_live_counts import NeoSektorOperationalStateBundle
        from app.services.neosektor_routing_signal import advance_routing_signal, read_routing_signal
        from types import SimpleNamespace
        self._login_approved_user(role="simulator")
        bundle = NeoSektorOperationalStateBundle.load(self.gateway, for_update=True)
        db.session.commit()
        day, name = bundle.sort_date, bundle.sort_name
        old = read_routing_signal(self.gateway, day, name)
        advance_routing_signal(bundle)
        db.session.flush()
        self.assertNotEqual(read_routing_signal(self.gateway, day, name), old)
        db.session.rollback()
        self.assertEqual(read_routing_signal(self.gateway, day, name), old)
        self.assertEqual(read_routing_signal(SimpleNamespace(id=self.gateway.id+100), day, name)["version"], "-|-")
        self.assertTrue(read_routing_signal(self.gateway, day+timedelta(days=1), name)["version"].startswith("-|"))
        path = f'/neosektor/driver-routing/version?sort_date={day}&sort_name={name}'
        with patch('app.neonodes.neosektor.routes.user_can', return_value=False):
            self.assertEqual(self.client.get(path).status_code, 403)
        self.assertEqual(self.client.get('/neosektor/driver-routing/version?sort_date=invalid').status_code, 400)
        self.assertEqual(self.client.get(path).headers['Cache-Control'], 'no-store')

    def test_combined_sort_read_preserves_fields_missing_defaults_and_scope(self):
        from types import SimpleNamespace
        from sqlalchemy.dialects import postgresql
        from app.services import neosektor_live_counts as service

        today = date.today()
        scopes = ((today, "night"), (today + timedelta(days=1), "night"), (today, "day"))
        for index, (day, name) in enumerate(scopes, start=1):
            row = service.get_or_create_sort_state(self.gateway, day, name)
            row.active_wave = "2ND WAVE" if index == 1 else "1ST WAVE"
            row.planned_total, row.unloaded_total = index * 20, index * 3
            row.updated_at = datetime(2026, 9, 1, 12, 34, 56, 123456)
            if index < 3:  # The third scope has a sort but no child rows.
                db.session.add(NeoSektorBallmatWaveCount(
                    sort_state_id=row.id, side="EAST", wave_name="1ST WAVE", count=index * 7,
                ))
        db.session.commit()

        def previous(gateway, day, name, *, include_routing=False):
            persisted = service._existing_sort_state(gateway, day, name)
            rows = service._read_only_count_rows(getattr(persisted, "id", None), include_routing=include_routing)
            rows["sort"] = [persisted] if persisted is not None else []
            return rows

        cases = [(self.gateway, day, name) for day, name in scopes]
        cases.extend([
            (self.gateway, today + timedelta(days=2), "night"),
            (SimpleNamespace(id=self.gateway.id + 100, code="OTHER"), today, "night"),
        ])
        for gateway, day, name in cases:
            for routing in (False, True):
                with self.subTest(gateway=gateway.id, day=day, sort=name, routing=routing):
                    with patch.object(service, "_read_only_state_rows", previous):
                        expected = service._read_only_ballmat_components(gateway, day, name, include_routing=routing)
                    with patch.object(db.session, "execute", wraps=db.session.execute) as execute:
                        actual = service._read_only_ballmat_components(gateway, day, name, include_routing=routing)
                    self.assertEqual(actual, expected)
                    self.assertEqual(execute.call_count, 1)
                    sql = str(execute.call_args.args[0].compile(dialect=postgresql.dialect()))
                    self.assertIn("WITH sektor_read_sort AS", sql)
                    self.assertEqual(sql.count("FROM neosektor_sort_states"), 1)
                    self.assertIn("neosektor_sort_states.gateway_id =", sql)
                    self.assertIn("neosektor_sort_states.sort_date =", sql)
                    self.assertIn("neosektor_sort_states.sort_name =", sql)
                    self.assertIn("CAST(NULL AS TIMESTAMP WITHOUT TIME ZONE)", sql)
                    if expected[0].id is None:
                        self.assertEqual((actual[0].active_wave, actual[0].planned_total, actual[0].unloaded_total), ("1ST WAVE", 0, 0))
        self.assertFalse(db.session.new)
        self.assertFalse(db.session.dirty)

    def test_settings_snapshot_is_get_request_and_gateway_scoped(self):
        from types import SimpleNamespace
        from app.services.neosektor_live_counts import read_neosektor_operational_settings as read

        gateway_id = self.gateway.id
        other = SimpleNamespace(id=gateway_id + 1)
        selects = []
        def capture(_conn, _cursor, statement, _params, _context, _many):
            if "from neosektor_operational_settings " in " ".join(statement.lower().split()):
                selects.append(statement)
        engine = db.engine
        event.listen(engine, "before_cursor_execute", capture)
        try:
            with self.app.test_request_context("/neosektor/live-counts/state"):
                self.assertIs(read(self.gateway), read(self.gateway))
                self.assertEqual(len(selects), 1)
                self.assertIsNone(read(other))
                self.assertIsNone(read(other))
                self.assertEqual(len(selects), 2)
                db.session.commit()
                read(SimpleNamespace(id=gateway_id))
                self.assertEqual(len(selects), 3)
                db.session.rollback()
                read(SimpleNamespace(id=gateway_id))
                self.assertEqual(len(selects), 4)
            with self.app.test_request_context("/neosektor/live-counts/state"):
                read(SimpleNamespace(id=gateway_id))
                self.assertEqual(len(selects), 5)
            with self.app.test_request_context("/neosektor/tunnel-conductor/settings", method="POST"):
                read(SimpleNamespace(id=gateway_id))
                read(SimpleNamespace(id=gateway_id))
                self.assertEqual(len(selects), 7)
        finally:
            event.remove(engine, "before_cursor_execute", capture)

    def test_missing_settings_snapshot_does_not_bypass_initialization(self):
        from app.services import neosektor_live_counts as service

        NeoSektorOperationalSetting.query.filter_by(gateway_id=self.gateway.id).delete()
        db.session.commit()
        with self.app.test_request_context("/neosektor/tunnel-conductor"):
            self.assertIsNone(service.read_neosektor_operational_settings(self.gateway))
            defaults = service._operational_settings_for_state(self.gateway, initialize=False)
            self.assertEqual(defaults.all_up_to_down_minutes, 15)
            self.assertEqual(defaults.integration_mode, "google_primary")
            settings = service._operational_settings_for_state(self.gateway, initialize=True)
            self.assertIsInstance(settings, NeoSektorOperationalSetting)
            self.assertIsNotNone(settings.id)
            self.assertIs(service.read_neosektor_operational_settings(self.gateway), settings)

    def test_discharge_poll_query_budget_and_payload_match_prior_edit_lookup(self):
        from app.neonodes.neosektor import routes

        self._login_approved_user(role="operator")
        operation = self._add_sort_operation(date.today(), "night")
        self._set_sort_window("night", time(0), time(23, 59, 59))
        self.app.config["CURRENT_GATEWAY_LOCAL_DATETIME_OVERRIDE"] = datetime.combine(date.today(), time(23))
        now = datetime.utcnow()
        update_uld_request(self.gateway, "D34", {"A2": 3}, operation=operation)
        update_uld_request(self.gateway, "D35", {"AMP": 2}, setup_needed=True, operation=operation)
        # Same-door legacy data must not enter this operation's queue/events.
        db.session.add(NeoErmacUldRequest(gateway_id=self.gateway.id, door="D34", a2_count=99))
        for uld_type, expiry, operation_id in (
            ("A2", now + timedelta(minutes=5), operation.id),
            ("AMP", now - timedelta(minutes=5), operation.id),
            ("A1", now + timedelta(minutes=5), None),
        ):
            db.session.add(NeoSektorUldOnTheWayEvent(
                gateway_id=self.gateway.id, sort_date_operation_id=operation_id,
                door="D34", uld_type=uld_type, quantity=1,
                sent_at_utc=now - timedelta(minutes=1), expires_at_utc=expiry,
            ))
        db.session.commit()
        path = "/neosektor/discharge/state"
        initial = self.client.get(path).get_json()
        self.assertEqual([row["door"] for row in initial["state"]["requests"]], ["D35", "D34"])
        self.assertEqual([item["uld_type"] for item in initial["state"]["requests"][1]["on_the_way_events"]], ["A2"])
        original_access = routes._neosektor_access
        for suffix, changed, budget in (("old", True, 6), (initial["revision"], False, 4)):
            with self.subTest(changed=changed):
                url = path + "?revision=" + suffix
                with patch.object(routes, "_neosektor_access", side_effect=lambda view, edit=None: original_access(view, "neosektor.discharge.edit")):
                    before, old_sql, old_commits, _ = self._capture_get_metrics(url)
                with patch.object(routes, "user_can", wraps=routes.user_can) as permissions:
                    after, sql, commits, _ = self._capture_get_metrics(url)
                self.assertEqual(after.status_code, 200)
                self.assertEqual(after.get_json(), before.get_json())
                self.assertEqual(after.get_json()["changed"], changed)
                # Discharge reads the physical operating matrix even when its
                # payload is unchanged. Keep the original work budget intact.
                for statements, domain_budget in ((old_sql, budget + 1), (sql, budget)):
                    matrix = [s for s in statements if 'from gateway_sort_matrix ' in s]
                    self.assertEqual(len(matrix), 1)
                    self._assert_read_budget([s for s in statements if s not in matrix], domain_budget)
                self.assertEqual((old_commits, commits), (0, 0))
                self.assertFalse(any(s.startswith(("insert", "update", "delete")) for s in sql))
                permissions.assert_any_call("neosektor.discharge.view")
                self.assertNotIn("neosektor.discharge.edit", [call.args[0] for call in permissions.call_args_list])
        with patch.object(routes, "user_can", return_value=False):
            denied = self.client.get(path)
        self.assertEqual(denied.status_code, 403)
        self.assertEqual(denied.get_json(), {"ok": False, "error": "Access denied."})

    def test_live_helper_loads_once_before_each_screen_controller(self):
        self._login_approved_user(role="simulator")
        for page, endpoint in (
            ("live-counts", "/neosektor/live-counts/state"),
            ("tunnel-conductor", "/neosektor/tunnel-conductor/state"),
            ("ebm", "/neosektor/ballmat/state?side=east"),
            ("wbm", "/neosektor/ballmat/state?side=west"),
            ("driver-routing", "/neosektor/driver-routing/state"),
            ("driver-routing?tv=1", "/neosektor/driver-routing/state"),
            ("discharge", "/neosektor/discharge/state"),
        ):
            with self.subTest(page=page):
                response = self.client.get("/neosektor/" + page)
                self.assertEqual(response.status_code, 200)
                html = response.get_data(as_text=True)
                self.assertIn(f'data-state-url="{endpoint}"', html)
                self.assertEqual(html.count("js/neosektor_live.js"), 1)
                self.assertLess(html.index("js/neosektor_live.js"), html.index("window.NeoSektorLive.poll"))
                self.assertEqual(html.count("window.NeoLiveUpdates.create"), 1)
                self.assertIn("window.NeoSektorLive.renderStatus(root, status", html)
                self.assertEqual(html.count('js/neosektor_routing_watch.js'), int(page.startswith('driver-routing')))
        for page in ("/neosektor", "/neosektor/settings"):
            response = self.client.get(page)
            self.assertEqual(response.status_code, 200)
            self.assertNotIn(b"js/neosektor_live.js", response.data)

    def test_display_stylesheets_are_page_scoped_and_keep_cascade_position(self):
        self._login_approved_user(role="operator")
        bundles = {"neosektor_driver_routing.css", "neosektor_discharge.css"}
        for path, expected in (
            ("/neosektor/driver-routing", "neosektor_driver_routing.css"),
            ("/neosektor/driver-routing?tv=1", "neosektor_driver_routing.css"),
            ("/neosektor/discharge", "neosektor_discharge.css"),
            ("/neosektor/live-counts", None),
            ("/neosektor", None),
        ):
            with self.subTest(path=path):
                response = self.client.get(path)
                self.assertEqual(response.status_code, 200)
                html = response.get_data(as_text=True)
                links = re.findall(r'<link rel="stylesheet" href="([^"]+)"', html)
                loaded = {name for name in bundles if any(name in link for link in links)}
                self.assertEqual(loaded, {expected} if expected else set())
                self.assertNotIn("neosektor_display.css", html)
                if expected:
                    self.assertIn(expected, links[-1])
                    self.assertLess(html.index("css/neosektor_mobile.css"), html.index(expected))

    def test_live_counts_resolves_attendance_area_only_when_permitted(self):
        self._login_approved_user(role="operator")
        for allowed in (False, True):
            with self.subTest(can_manage_employees=allowed), patch(
                'app.neonodes.neosektor.routes._can_manage_employees', return_value=allowed,
            ), patch(
                'app.neonodes.neosektor.routes._employee_attendance_scope',
                return_value=(None, {'ebm': [1], 'wbm': [], 'dis': []}),
            ) as resolve:
                response = self.client.get('/neosektor/live-counts')
                self.assertEqual(response.status_code, 200)
                self.assertEqual(resolve.call_count, int(allowed))
                if allowed:
                    self.assertIn(b'MANAGE EMPLOYEES</a>', response.data)
                    self.assertIn(b'area=ebm', response.data)
                else:
                    self.assertNotIn(b'MANAGE EMPLOYEES</a>', response.data)

    def test_grandmaster_live_counts_with_no_attendance_areas_remains_available(self):
        self._login_approved_user(role='grandmaster')
        with patch('app.neonodes.neosektor.routes._employee_attendance_scope',
                   return_value=(None, {'ebm': [], 'wbm': [], 'dis': []})):
            response = self.client.get('/neosektor/live-counts')
        self.assertEqual(response.status_code, 200)
        self.assertNotIn(b'area=None', response.data)

    def test_live_counts_routing_uses_existing_state_request_and_revision(self):
        from app.neonodes.neosektor import routes
        self._login_approved_user(role="operator")
        with patch.object(routes, 'neosektor_state_revision', wraps=routes.neosektor_state_revision) as revision:
            page = self.client.get('/neosektor/live-counts')
            self.assertEqual(page.status_code, 200)
            self.assertEqual(revision.call_args.args[1], routes.ROUTING_STATE_SCOPE)
            revision.reset_mock()
            response = self.client.get('/neosektor/live-counts/state')
            self.assertEqual(response.status_code, 200)
            self.assertEqual(revision.call_args.args[1], routes.ROUTING_STATE_SCOPE)
        state = response.get_json()['state']
        canonical = self.client.get('/neosektor/driver-routing/state').get_json()['state']
        self.assertEqual(state['routing'], canonical['routing'])
        self.assertEqual(state['ballmat_routing'], canonical['ballmat_routing'])
        self.assertNotIn('spotters', state)
        for key, value in state['ballmat_routing'].items():
            self.assertIn(value, ('-', 'NOT ARRIVED', 'ROUTING EAST', 'ROUTING WEST'))
            self.assertIn(f'data-live-route="{key}"'.encode(), page.data)
        self.assertEqual(page.data.count(b'data-state-url="/neosektor/live-counts/state"'), 1)

    def setUp(self):
        TestConfig = type(
            "TestConfig",
            (),
            {
                "SECRET_KEY": "test",
                "TESTING": True,
                "SQLALCHEMY_DATABASE_URI": "sqlite:///:memory:",
                "SQLALCHEMY_TRACK_MODIFICATIONS": False,
            },
        )
        self.app = create_app(TestConfig)
        self.context = self.app.app_context()
        self.context.push()
        db.create_all()
        self.gateway = ensure_default_gateway_and_nodes()
        ensure_default_permission_rules()
        db.session.add(
            NeoSektorOperationalSetting(
                gateway_id=self.gateway.id,
                gateway_code=self.gateway.code,
                integration_mode="neo_only",
            )
        )
        db.session.commit()
        self.client = self.app.test_client()

    def tearDown(self):
        db.session.remove()
        db.drop_all()
        self.context.pop()

    def test_neosektor_dashboard_requires_login(self):
        response = self.client.get("/neosektor", follow_redirects=False)

        self.assertEqual(response.status_code, 302)
        self.assertIn("/login", response.location)

    def test_operator_can_open_neosektor_dashboard(self):
        self._login_approved_user(role="operator")

        with patch('app.neonodes.neosektor.routes._visible_neosektor_page_items',
                   side_effect=AssertionError('Unused dashboard menu lookup')):
            response = self.client.get("/neosektor")

        self.assertEqual(response.status_code, 200)
        self.assertIn(b"NeoSektor", response.data)
        self.assertIn(b"node-desktop-nav-page", response.data)
        self.assertNotIn(b"data-node-desktop-side-nav", response.data)
        self.assertIn(b"operational-node-identity", response.data)
        self.assertIn(b'<small>DASHBOARD</small>', response.data)
        self.assertIn(b"neo-brand--sektor", response.data)
        self.assertIn(b"neo-brand__neo neo-word", response.data)
        self.assertIn(b"neo-brand__node node-word", response.data)
        self.assertIn(
            b'src="/static/images/optimized/newlogo_sektor_small.webp?v=',
            response.data,
        )
        self.assertIn(b"neo-mobile-product-name", response.data)
        self.assertIn(b"operational-node-identity", response.data)
        self.assertIn(b"neo-brand--sektor", response.data)
        self.assertNotIn(b'src="/static/images/neosektor_logo1.png"', response.data)
        self.assertNotIn(b"<h1>NeoSektor</h1>", response.data)
        self.assertIn(b"Live Counts", response.data)
        self.assertIn(b"data-node-desktop-dashboard", response.data)
        self.assertIn(b'data-node-dashboard="sektor"', response.data)
        self.assertIn(b'data-node-dashboard-tile="live-counts"', response.data)
        self.assertIn(b'data-node-dashboard-tile="ebm"', response.data)
        self.assertIn(b'data-node-dashboard-tile="wbm"', response.data)
        self.assertIn(b'data-node-dashboard-tile="discharge"', response.data)
        self.assertIn(b'data-node-dashboard-tile="driver-routing"', response.data)
        self.assertIn(b'data-node-dashboard-tile="stats"', response.data)
        self.assertNotIn(b"data-live-counts", response.data)
        self.assertNotIn(b"sektor-command-heading", response.data)
        self.assertIn(b"sektor-command-art", response.data)
        self.assertNotIn(b"class=\"readonly-count\"", response.data)
        self.assertIn(b'href="/neosektor/live-counts"', response.data)
        self.assertIn(b'data-neosektor-mobile-tile="ebm"', response.data)
        self.assertNotIn(b"data-node-desktop-side-nav", response.data)
        self.assertIn(b'data-node-dashboard="sektor"', response.data)
        self.assertNotIn(b"motherbrain-header-nav", response.data)
        self.assertNotIn(b"data-neosektor-internal-menu", response.data)

    def test_shift_stats_page_renders_shared_shift_total(self):
        self._login_approved_user(role="operator")
        response = self.client.get("/neosektor/stats")
        self.assertEqual(response.status_code, 200)
        self.assertIn(b"SHIFT STAFFING", response.data)
        self.assertIn(b"NO NIGHT SORT AVAILABLE", response.data)
        self.assertIn(b"css/neostaffing_shift_stats.css", response.data)

    def test_discharge_live_state_skips_global_lifecycle_and_does_not_commit(self):
        self._login_approved_user(role="operator")

        with (
            patch(
                "app.services.operation_lifecycle.ensure_operational_sort_operations"
            ) as lifecycle,
            patch(
                "app.services.unmatched_review_alerts.expire_unmatched_review_alerts"
            ) as alert_expiration,
            patch("app.neonodes.neosektor.routes.db.session.commit") as commit,
        ):
            response = self.client.get("/neosektor/discharge/state")

        self.assertEqual(response.status_code, 200)
        lifecycle.assert_not_called()
        alert_expiration.assert_not_called()
        commit.assert_not_called()

    def test_neosektor_desktop_dashboard_uses_hero_without_redundant_sidebar(self):
        self._login_approved_user(role="operator")

        response = self.client.get("/neosektor")
        css = stylesheet_source()

        self.assertEqual(response.status_code, 200)
        self.assertNotIn(b"data-operational-sidebar", response.data)
        self.assertIn(b"images/neosektor/dashboard_desktop.webp", response.data)
        self.assertIn(b"images/neosektor/dashboard_mobile.webp", response.data)
        self.assertNotIn(b"images/neosektor/dashboard_desktop.png", response.data)
        self.assertNotIn(b"images/neosektor/dashboard_mobile.png", response.data)
        tiles = document(response).findall(**{'data-node-dashboard-tile':None})
        self.assertEqual([t.attrs['data-node-dashboard-tile'] for t in tiles],
                         ['ebm','wbm','tunnel','driver-routing','discharge','stats','live-counts','settings'])

    def test_sektor_desktop_shell_uses_header_apps_and_character_switcher(self):
        self._login_approved_user(role='operator')
        response=self.client.get('/neosektor/live-counts')
        self.assertEqual(response.status_code,200)
        root=document(response)
        bar=root.one('header', **{'data-operational-topbar':None})
        self.assertEqual(bar.one('a', 'operational-node-identity').attrs['href'], '/neosektor')
        self.assertEqual([link.attrs['href'] for link in bar.one('details', 'neo-header-account').findall('a')],
                         ['/my-account'])
        self.assertTrue(bar.one('details', 'neo-app-switcher').findall('a', href='/portal'))
        self.assertEqual(len(bar.findall(**{'data-character-switcher':None})),1)
        self.assertEqual(bar.one('form', action='/logout').attrs['method'],'post')
        sidebar=root.one(**{'data-operational-sidebar':None})
        self.assertFalse(sidebar.findall('a',href='/portal'))
        self.assertFalse(sidebar.findall('a',href='/rfd'))
        self.assertTrue(sidebar.findall(**{'data-operational-board-toggle': None}))

    def test_all_sektor_desktop_pages_share_dashboard_identity_and_keep_shell_controls(self):
        self._login_approved_user(role='grandmaster')
        pages = (
            ('/neosektor', 'DASHBOARD'),
            ('/neosektor/tunnel-conductor', 'TUNNEL CONDUCTOR'),
            ('/neosektor/live-counts', 'LIVE COUNTS'),
            ('/neosektor/ebm', 'EBM'),
            ('/neosektor/wbm', 'WBM'),
            ('/neosektor/settings', 'SETTINGS'),
            ('/neosektor/discharge', 'DISCHARGE'),
            ('/neosektor/driver-routing', 'DRIVER ROUTING'),
            ('/neosektor/driver-routing?tv=1', 'DRIVER ROUTING'),
        )
        for path, title in pages:
            with self.subTest(path=path):
                response = self.client.get(path)
                root, _, _ = assert_mobile_drawer(self, response)
                if '?tv=1' in path:
                    self.assertEqual(root.one('html').attrs['id'], 'sektor-tv')
                    self.assertFalse(root.findall(**{'data-operational-topbar': None}))
                    self.assertFalse(root.findall(**{'data-operational-board-toggle': None}))
                    continue
                bar = root.one('header', 'operational-node-topbar')
                self.assertIn('data-operational-topbar', bar.attrs)
                identity = bar.one('a', 'operational-node-identity')
                self.assertEqual(identity.attrs['href'], '/neosektor')
                self.assertEqual(identity.one('small').text, title)
                self.assertFalse(identity.findall('img'))
                self.assertFalse(bar.findall(cls='operational-app-logo'))
                self.assertEqual(len(bar.findall(**{'data-character-switcher': None})), 1)
                self.assertEqual(len(bar.findall(**{'data-my-alerts-tray': None})), 1)
                self.assertEqual(bar.one('form', action='/logout').attrs['method'], 'post')
                self.assertFalse(bar.one(cls='neo-header-account').findall('a', href='/portal'))
                self.assertEqual(len(root.findall(**{'data-my-alerts-tray': None})), 1)
                mobile = bar.one(cls='operational-mobile-identity')
                self.assertEqual(mobile.one('small').text, title)
                self.assertEqual(mobile.one('img').attrs['width'], '34')
                links = [link.attrs['href'] for link in root.findall('link', rel='stylesheet')]
                self.assertEqual(sum('/css/operational_node_shell.css?' in link for link in links), 1)
                self.assertTrue(any('/css/neofontlite.css?' in link for link in links))
                self.assertEqual(any('/css/neosektor_dashboard.css?' in link for link in links), path == '/neosektor')
                if path != '/neosektor':
                    sidebar = root.one(**{'data-operational-sidebar': None})
                    logo = sidebar.one('a', 'operational-sidebar-logo')
                    self.assertEqual(logo.attrs['href'], '/neosektor')
                    self.assertEqual(logo.text.strip(), '')
                    self.assertEqual(len(logo.findall('img')), 1)
                    self.assertFalse(sidebar.findall(cls='node-desktop-side-context'))
                    menu = sidebar.one('nav', 'node-desktop-side-menu')
                    self.assertEqual([link.attrs['href'] for link in menu.findall('a')],
                                     ['/neosektor/tunnel-conductor', '/neosektor/driver-routing',
                                      '/neosektor/ebm', '/neosektor/wbm', '/neosektor/live-counts',
                                      '/neosektor/discharge', '/neosektor/stats', '/neosektor/settings'])
                    self.assertTrue(sidebar.findall(**{'data-operational-sidebar-toggle': None}))

    def test_shared_sektor_topbar_styles_preserve_dashboard_design_and_hidden_modes(self):
        css_dir = Path(self.app.root_path, 'static', 'css')
        shell = (css_dir / 'operational_node_shell.css').read_text(encoding='utf-8')
        dashboard = (css_dir / 'neosektor_dashboard.css').read_text(encoding='utf-8')
        self.assertNotIn('.operational-node-topbar', dashboard)
        self.assertNotIn('.operational-node-identity', dashboard)
        self.assertIn('height: 84px; min-height: 84px;', shell)
        self.assertIn('gap: 20px; padding: 10px 28px;', shell)
        self.assertIn('background: #06090d; border-bottom: 1px solid #34343b;', shell)
        self.assertIn('font: 300 16px/1.5 NeoFontLite, sans-serif;', shell)
        self.assertIn('letter-spacing: .1em;', shell)
        desktop = shell.split('@media (min-width: 901px) {', 1)[1].split('@media (max-width: 900px)', 1)[0]
        self.assertIn('body.operational-shell-page { --operational-topbar-height: 84px; }', desktop)
        self.assertIn('grid-template-rows: minmax(0,1fr) auto;', desktop)
        self.assertIn('body.operational-shell-page.operational-sidebar-collapsed .operational-desktop-sidebar', desktop)
        collapsed = desktop.split('body.operational-shell-page.operational-sidebar-collapsed .operational-desktop-sidebar {', 1)[1].split('}', 1)[0]
        self.assertIn('grid-template-rows: minmax(0,1fr) auto;', collapsed)
        self.assertIn('body.operational-board-view .operational-node-topbar { display: none; }', desktop)
        self.assertIn('@media (max-width: 900px) {\n    .operational-node-topbar { display: none; }', shell)
        self.assertIn('#sektor-tv .operational-node-topbar { display: none; }', shell)

    def test_desktop_ballmat_and_character_switcher_compaction_rules_are_present(self):
        css = stylesheet_source()
        desktop_switcher_panel = css.split(".character-switcher > .character-switcher-panel {", 1)[1].split("}", 1)[0]
        desktop_switcher_link = css.rsplit(".character-switcher-link {", 1)[1].split("}", 1)[0]
        desktop_switcher_icon = css.rsplit(".character-switcher-icon {", 1)[1].split("}", 1)[0]

        self.assertIn('body.blueprint-neosektor.node-desktop-nav-page.neosektor-ballmat-operator-page', css)
        self.assertIn('font-size: clamp(1.32rem, 1.9vw, 1.7rem);', css)
        self.assertIn('width: min(294px, calc(100vw - 24px));', desktop_switcher_panel)
        self.assertIn('min-height: 36px;', desktop_switcher_link)
        self.assertIn('width: 24px;', desktop_switcher_icon)
        self.assertIn('height: 24px;', desktop_switcher_icon)

    def test_tunnel_conductor_marks_duplicate_title_for_mobile_shell(self):
        self._login_approved_user(role="simulator")

        response = self.client.get("/neosektor/tunnel-conductor")

        self.assertEqual(response.status_code, 200)
        self.assertIn(
            b"tunnel-header neosektor-standalone-header mobile-shell-duplicate-title",
            response.data,
        )
        self.assertIn(b"neosektor-page-brand neo-brand-title", response.data)
        self.assertIn(b'id="neosektor-tunnel-title">Tunnel Conductor</h1>', response.data)

    def test_tunnel_mobile_unload_metric_uses_the_outer_wave_card(self):
        self._login_approved_user(role="simulator")

        response = self.client.get("/neosektor/tunnel-conductor")
        css = stylesheet_source()

        self.assertEqual(response.status_code, 200)
        self.assertIn(b'class="tunnel-metric tunnel-unload-metric"', response.data)
        self.assertIn(
            "body.blueprint-neosektor.neosektor-tunnel-operator-page .tunnel-unload-metric {\n"
            "        min-height: 26px;\n"
            "        padding-block: 2px;\n"
            "        border: 0;\n"
            "        border-radius: 0;\n"
            "        background: transparent;\n"
            "        box-shadow: none;\n"
            "    }",
            css,
        )

    def test_tunnel_mobile_frames_only_direct_edit_controls(self):
        self._login_approved_user(role="simulator")

        response = self.client.get("/neosektor/tunnel-conductor")
        css = stylesheet_source()

        self.assertEqual(response.status_code, 200)
        self.assertIn(b'data-tunnel-wave-input="first"', response.data)
        self.assertIn(b'data-wave-count="first"', response.data)
        self.assertIn(b'data-tunnel-setting="first_modifier"', response.data)
        self.assertIn(
            "body.blueprint-neosektor.neosektor-tunnel-operator-page .tunnel-arrive-control.tunnel-editable,\n"
            "    body.blueprint-neosektor.neosektor-tunnel-operator-page .tunnel-arrive-control .counter-control,\n"
            "    body.blueprint-neosektor.neosektor-tunnel-operator-page .tunnel-ballmat-card,\n"
            "    body.blueprint-neosektor.neosektor-tunnel-operator-page .tunnel-bay-card,\n"
            "    body.blueprint-neosektor.neosektor-tunnel-operator-page .tunnel-operations-card .tunnel-setting-card {\n"
            "        border: 0;\n"
            "        border-radius: 0;\n"
            "        background: transparent;\n"
            "        box-shadow: none;\n"
            "    }",
            css,
        )

    def test_tunnel_mobile_header_keeps_the_full_page_title_visible(self):
        self._login_approved_user(role="simulator")

        response = self.client.get("/neosektor/tunnel-conductor")
        css = stylesheet_source()

        self.assertEqual(response.status_code, 200)
        self.assertIn(b">Tunnel Conductor<", response.data)
        self.assertIn(
            "body.blueprint-neosektor.neosektor-tunnel-operator-page .mobile-topbar-page-name",
            css,
        )
        self.assertIn("font-size: clamp(0.76rem, 3.2vw, 0.86rem);", css)

    def test_mobile_topbar_uses_complete_short_labels_without_ellipsis(self):
        self._login_approved_user(role="simulator")

        expected_labels = {
            "/neosektor/tunnel-conductor": "TUNNEL CONDUCTOR",
            "/neosektor/live-counts": "LIVE COUNTS",
            "/neosektor/ebm": "EBM",
            "/neosektor/wbm": "WBM",
            "/neosektor/discharge": "DISCHARGE",
        }

        for path, label in expected_labels.items():
            with self.subTest(path=path):
                response = self.client.get(path)
                self.assertEqual(response.status_code, 200)
                self.assertIn(
                    f'<small>{label}</small>'.encode(),
                    response.data,
                )

        driver_routing = self.client.get("/neosektor/driver-routing")
        self.assertEqual(driver_routing.status_code, 200)
        self.assertIn(b'<h1 id="neosektor-driver-title">Driver Routing</h1>', driver_routing.data)

    def test_neosektor_page_headers_use_locked_title_branding(self):
        self._login_approved_user(role="simulator")

        for path in (
            "/neosektor",
            "/neosektor/live-counts",
            "/neosektor/tunnel-conductor",
            "/neosektor/ebm",
            "/neosektor/wbm",
            "/neosektor/discharge",
            "/neosektor/driver-routing",
        ):
            with self.subTest(path=path):
                response = self.client.get(path)

                self.assertEqual(response.status_code, 200)
                brand = document(response).one('header', 'operational-node-topbar').one('span', 'neo-brand--sektor')
                self.assertEqual(brand.attrs['aria-label'], 'NeoSektor')
                self.assertEqual(brand.one('span', 'neo-brand__neo').text, 'Neo')
                self.assertEqual(brand.one('span', 'neo-brand__node').text, 'Sektor')
                # Dashboard has no duplicate body title; subpage content is unchanged.
                if path != '/neosektor':
                    self.assertIn(b"neosektor-page-brand neo-brand-title", response.data)
                    self.assertIn(b"neo-brand-title__neo", response.data)
                    self.assertIn(b"neo-brand-title__node--sektor", response.data)

    def test_live_counts_uses_balanced_count_number_sizing(self):
        self._login_approved_user(role="operator")

        response = self.client.get("/neosektor/live-counts")
        css = stylesheet_source()

        self.assertEqual(response.status_code, 200)
        self.assertIn(b"class=\"readonly-count\"", response.data)
        self.assertIn(b"data-live-counts", response.data)
        self.assertIn(b"neosektor-count-screen-compact", response.data)
        self.assertIn(b"css/neosektor_live_counts.css", response.data)
        self.assertIn(b"typography=20261006-open-zero-v1", response.data)
        self.assertNotIn(b"css/neosektor_live_counts.css", self.client.get('/neosektor').data)
        self.assertIn("font-size: clamp(1.3rem, 3.9vw, 1.9rem);", css)
        self.assertIn("font-size: clamp(1.9rem, 5.7vw, 2.95rem);", css)

    def test_neosektor_mobile_dashboard_tiles_render(self):
        self._login_approved_user(role="simulator")

        response = self.client.get("/neosektor")
        css = stylesheet_source()

        self.assertEqual(response.status_code, 200)
        self.assertIn(b"data-neosektor-mobile-dashboard", response.data)
        self.assertIn(b"data-node-desktop-dashboard", response.data)
        self.assertIn(b'data-node-dashboard="sektor"', response.data)
        self.assertIn(b'data-node-dashboard-tile="live-counts"', response.data)
        self.assertIn(b'data-node-dashboard-tile="tunnel"', response.data)
        self.assertIn(b'data-node-dashboard-tile="ebm"', response.data)
        self.assertIn(b'data-node-dashboard-tile="wbm"', response.data)
        self.assertIn(b'data-node-dashboard-tile="discharge"', response.data)
        self.assertIn(b'data-node-dashboard-tile="driver-routing"', response.data)
        self.assertIn(b"sektor-command-grid", response.data)
        self.assertIn(b'data-neosektor-mobile-tile="live-counts"', response.data)
        self.assertIn(b'data-neosektor-mobile-tile="tunnel"', response.data)
        self.assertIn(b'data-neosektor-mobile-tile="ebm"', response.data)
        self.assertIn(b'data-neosektor-mobile-tile="wbm"', response.data)
        self.assertIn(b'data-neosektor-mobile-tile="discharge"', response.data)
        self.assertIn(b'data-neosektor-mobile-tile="driver-routing"', response.data)
        self.assertIn(b'data-neosektor-mobile-tile="stats"', response.data)
        self.assertIn(b'href="/neosektor/live-counts"', response.data)
        self.assertIn(b'href="/neosektor/tunnel-conductor"', response.data)
        self.assertIn(b'href="/neosektor/ebm"', response.data)
        self.assertIn(b'href="/neosektor/wbm"', response.data)
        self.assertIn(b'href="/neosektor/discharge"', response.data)
        self.assertIn(b'href="/neosektor/driver-routing"', response.data)
        self.assertIn(b'href="/neosektor/stats"', response.data)
        self.assertNotIn(b"System Status", response.data)
        self.assertNotIn(b"data-live-counts", response.data)
        self.assertNotIn(b"class=\"readonly-count\"", response.data)
        self.assertIn(".blueprint-neosektor .neosektor-mobile-dashboard {\n    display: none;", css)
        self.assertIn(
            "body.blueprint-neosektor.neosektor-fixed-header .neosektor-dashboard-shell .neosektor-mobile-dashboard {\n"
            "        display: grid;",
            css,
        )

    def test_neosektor_mobile_menu_is_compact_single_column_list(self):
        self._login_approved_user(role='simulator')
        root,drawer,dock=assert_mobile_drawer(self,self.client.get('/neosektor/live-counts'))
        menu=drawer.one(**{'data-drawer-view':'menu'})
        for label in ('Live Counts','Tunnel Conductor','East Ballmat','West Ballmat','Driver Routing','Discharge','Stats'):
            self.assertIn(label,menu.text)
        self.assertFalse(menu.findall(cls='neo-drawer-node-link'))
        self.assertNotIn('Inbound operations',menu.text)
        self.assertNotIn('OPEN',menu.text)

    def test_neosektor_mobile_dashboard_tiles_do_not_render_subtitles(self):
        self._login_approved_user(role="simulator")

        response = self.client.get("/neosektor")

        self.assertEqual(response.status_code, 200)
        self.assertIn(b"data-neosektor-mobile-dashboard", response.data)
        self.assertFalse(document(response).one(**{"data-neosektor-mobile-dashboard":None}).findall("small"))
        self.assertNotIn(b"Live counts overview.", response.data)
        self.assertNotIn(b"Tunnel conductor controls.", response.data)

    def test_neosektor_mobile_subpages_back_to_dashboard(self):
        self._login_approved_user(role='simulator')
        for path in ('/neosektor/live-counts','/neosektor/tunnel-conductor','/neosektor/ebm','/neosektor/wbm','/neosektor/discharge'):
            with self.subTest(path=path):
                root,drawer,dock=assert_mobile_drawer(self,self.client.get(path))
                self.assertEqual(dock.one('a').attrs['href'],'/neosektor')
                header=root.one('header', **{'data-operational-mobile-header':None})
                self.assertEqual(header.one('a').attrs['href'],'/neosektor')

    def test_neosektor_dashboard_mobile_menu_has_account_portal_and_logout(self):
        self._login_approved_user(role='simulator')
        root,drawer,dock=assert_mobile_drawer(self,self.client.get('/neosektor'))
        self.assertEqual(dock.one('a').attrs['href'],'/neosektor')
        menu=drawer.one(**{'data-drawer-view':'menu'})
        self.assertEqual([link.attrs['href'] for link in menu.findall('a')], ['/my-account', '/portal'])
        self.assertEqual(menu.one('a',href='/portal').text,'NeoPortal')
        self.assertEqual(menu.one('button').text,'Logout')

    def test_neosektor_internal_menu_filters_links_by_role(self):
        # Node access exposes operational pages read-only.  Action permissions
        # govern edits, rather than hiding ordinary screen navigation.
        operation_links = {
            b'href="/neosektor/live-counts"',
            b'href="/neosektor/tunnel-conductor"',
            b'href="/neosektor/ebm"',
            b'href="/neosektor/wbm"',
            b'href="/neosektor/driver-routing"',
            b'href="/neosektor/discharge"',
        }
        expectations = {role: operation_links for role in ("watcher", "operator", "simulator")}
        expected_labels = {
            "watcher": (
                b"Live Counts",
                b"Tunnel Conductor",
                b"East Ballmat",
                b"West Ballmat",
                b"Driver Routing",
                b"Discharge",
            ),
            "operator": (
                b"Live Counts",
                b"Tunnel Conductor",
                b"East Ballmat",
                b"West Ballmat",
                b"Driver Routing",
                b"Discharge",
            ),
            "simulator": (
                b"Live Counts",
                b"Tunnel Conductor",
                b"East Ballmat",
                b"West Ballmat",
                b"Driver Routing",
                b"Discharge",
            ),
        }

        for role, expected_links in expectations.items():
            with self.subTest(role=role):
                self._login_approved_user(role=role)
                response = self.client.get("/neosektor")

                self.assertEqual(response.status_code, 200)
                self.assertNotIn(b"data-node-desktop-side-nav", response.data)
                self.assertIn(b'data-node-dashboard="sektor"', response.data)
                self.assertNotIn(b"motherbrain-header-nav", response.data)
                self.assertNotIn(b"data-neosektor-internal-menu", response.data)
                dashboard_menu = document(response).one(**{'data-drawer-view': 'menu'})
                self.assertEqual([link.text.strip() for link in dashboard_menu.findall('a')], ['My Account', 'NeoPortal'])
                screen_menu = document(self.client.get('/neosektor/live-counts')).one(**{'data-drawer-view': 'menu'})
                for label in expected_labels[role]:
                    self.assertIn(label.decode(), screen_menu.text)
                for link in expected_links:
                    self.assertIn(link, response.data)
                self.assertNotIn(b"NeoSektor Menu", response.data)

    def test_neosektor_internal_menu_appears_on_all_screens(self):
        self._login_approved_user(role="simulator")

        standalone_menu_paths = {
            "/neosektor/tunnel-conductor",
            "/neosektor/ebm",
            "/neosektor/wbm",
        }
        fullscreen_paths = {
            "/neosektor/driver-routing",
        }

        for path in (
            "/neosektor",
            "/neosektor/tunnel-conductor",
            "/neosektor/ebm",
            "/neosektor/wbm",
            "/neosektor/driver-routing",
            "/neosektor/discharge",
        ):
            with self.subTest(path=path):
                response = self.client.get(path)

                self.assertEqual(response.status_code, 200)
                if path in standalone_menu_paths:
                    self.assertEqual(response.data.count(b"data-neosektor-internal-menu"), 1)
                    self.assertIn(b"neosektor-internal-menu-trigger", response.data)
                    self.assertNotIn(b"motherbrain-header-nav", response.data)
                    self.assertNotIn(b"NeoGateway - RFD", response.data)
                elif path in fullscreen_paths:
                    self.assertEqual(response.data.count(b"data-neosektor-internal-menu"), 0)
                    self.assertNotIn(b"motherbrain-header-nav", response.data)
                    self.assertIn(b'href="/neosektor"', response.data)
                    self.assertIn(b"Back", response.data)
                    self.assertIn(b"Change Characters", response.data)
                    continue
                else:
                    self.assertEqual(response.data.count(b"data-neosektor-internal-menu"), 0)
                    if path == '/neosektor':
                        self.assertNotIn(b"data-node-desktop-side-nav", response.data)
                        self.assertIn(b'data-node-dashboard="sektor"', response.data)
                    else:
                        self.assertIn(b"data-node-desktop-side-nav", response.data)
                        self.assertIn(b'data-node-desktop-shell="sektor"', response.data)
                    self.assertNotIn(b"motherbrain-header-nav", response.data)
                for label in (
                    b"Live Counts",
                    b"Tunnel Conductor",
                    b"EBM" if path == '/neosektor' else b"East Ballmat",
                    b"WBM" if path == '/neosektor' else b"West Ballmat",
                    b"Driver Routing",
                    b"Discharge",
                ):
                    self.assertIn(label, response.data)
                for href in (
                    b'href="/neosektor"',
                    b'href="/neosektor/tunnel-conductor"',
                    b'href="/neosektor/ebm"',
                    b'href="/neosektor/wbm"',
                    b'href="/neosektor/driver-routing"',
                    b'href="/neosektor/discharge"',
                ):
                    self.assertIn(href, response.data)
                self.assertNotIn(b"BACK TO NeoGateway", response.data)

    def test_neosektor_role_access_matrix_matches_permission_defaults(self):
        expectations = {
            "watcher": {
                "/neosektor": 200,
                "/neosektor/live-counts": 200,
                "/neosektor/driver-routing": 200,
                "/neosektor/tunnel-conductor": 200,
                "/neosektor/ebm": 200,
                "/neosektor/wbm": 200,
                "/neosektor/discharge": 200,
            },
            "operator": {
                "/neosektor": 200,
                "/neosektor/live-counts": 200,
                "/neosektor/driver-routing": 200,
                "/neosektor/tunnel-conductor": 200,
                "/neosektor/ebm": 200,
                "/neosektor/wbm": 200,
                "/neosektor/discharge": 200,
            },
            "simulator": {
                "/neosektor": 200,
                "/neosektor/live-counts": 200,
                "/neosektor/driver-routing": 200,
                "/neosektor/tunnel-conductor": 200,
                "/neosektor/ebm": 200,
                "/neosektor/wbm": 200,
                "/neosektor/discharge": 200,
            },
            "master": {
                "/neosektor": 200,
                "/neosektor/live-counts": 200,
                "/neosektor/driver-routing": 200,
                "/neosektor/tunnel-conductor": 200,
                "/neosektor/ebm": 200,
                "/neosektor/wbm": 200,
                "/neosektor/discharge": 200,
            },
            "grandmaster": {
                "/neosektor": 200,
                "/neosektor/live-counts": 200,
                "/neosektor/driver-routing": 200,
                "/neosektor/tunnel-conductor": 200,
                "/neosektor/ebm": 200,
                "/neosektor/wbm": 200,
                "/neosektor/discharge": 200,
            },
        }

        for role, route_expectations in expectations.items():
            with self.subTest(role=role):
                self._login_approved_user(role=role)
                for path, expected_status in route_expectations.items():
                    response = self.client.get(path, follow_redirects=False)
                    self.assertEqual(
                        response.status_code,
                        expected_status,
                        f"{role} unexpected status for {path}",
                    )
                    if expected_status == 302:
                        self.assertEqual(response.location, "/neosektor")

    def test_neosektor_subpages_use_header_navigation_without_bottom_return(self):
        self._login_approved_user(role="simulator")

        for path in (
            "/neosektor",
            "/neosektor/driver-routing",
            "/neosektor/discharge",
        ):
            with self.subTest(path=path):
                response = self.client.get(path)
                self.assertEqual(response.status_code, 200)
                self.assertIn(b'href="/neosektor"', response.data)
                self.assertNotIn(b'aria-label="BACK TO NeoSektor MENU"', response.data)

    def test_standalone_operator_pages_include_change_characters_control(self):
        self._login_approved_user(role="simulator")

        for path in (
            "/neosektor/ebm",
            "/neosektor/wbm",
            "/neosektor/tunnel-conductor",
        ):
            with self.subTest(path=path):
                response = self.client.get(path)
                self.assertEqual(response.status_code, 200)
                self.assertIn(b"neosektor-standalone-header", response.data)
                self.assertIn(b"character-switcher-header", response.data)
                self.assertNotIn(b"character-switcher-standalone", response.data)
                self.assertEqual(response.data.count(b'<details class="character-switcher'), 1)
                self.assertIn(b"Change Characters", response.data)
                switcher = response.data.split(b"data-character-switcher", 1)[1].split(
                    b"</details>",
                    1,
                )[0]
                self.assertNotIn(b'href="/rfd"', switcher)
                self.assertNotIn(b'href="/neosektor"', switcher)
                self.assertNotIn(b"Placeholder Shell", response.data)

    def test_discharge_page_loads_for_operator(self):
        self._login_approved_user(role="operator")
        self._add_uld_request("D34", a2_count=2, a1_count=1, amp_count=0, setup_needed=True)

        response = self.client.get("/neosektor/discharge")

        self.assertEqual(response.status_code, 200)
        self.assertIn(b"DISCHARGE", response.data)
        self.assertIn(b"ACTIVE REQUESTS", response.data)
        self.assertIn(b"D34", response.data)
        self.assertIn(b"A2", response.data)
        self.assertIn(b"SETUP", response.data)
        self.assertNotIn(b"EDIT ENABLED", response.data)
        self.assertNotIn(b"SCREEN LOGIC WILL BE COPIED", response.data)

    def test_discharge_uld_labels_use_larger_label_hook(self):
        self._login_approved_user(role="operator")
        self._add_uld_request("D34", a2_count=2, a1_count=1, amp_count=3)
        db.session.commit()

        response = self.client.get("/neosektor/discharge")
        css = stylesheet_source()

        self.assertEqual(response.status_code, 200)
        self.assertIn(b'class="neosektor-discharge-uld-label">A2</span>', response.data)
        self.assertIn(b'class="neosektor-discharge-uld-label">A1</span>', response.data)
        self.assertIn(b'class="neosektor-discharge-uld-label">AMP</span>', response.data)
        self.assertIn(".neosektor-discharge-uld-label", css)
        self.assertIn("font-size: 0.62rem;", css)

    def test_discharge_selected_request_renders_compact_send_form(self):
        request_record = self._add_uld_request("D34", a2_count=2, a1_count=1, amp_count=3)
        db.session.commit()
        self._login_approved_user(role="operator")

        response = self.client.get(f"/neosektor/discharge?request_id={request_record.id}")

        self.assertEqual(response.status_code, 200)
        self.assertIn(b"BACK TO QUEUE", response.data)
        self.assertIn(b"RESPOT", response.data)
        self.assertIn(b"SEND ON THE WAY", response.data)
        self.assertIn(b'name="send_a2_count"', response.data)
        self.assertIn(b'name="send_a1_count"', response.data)
        self.assertIn(b'name="send_amp_count"', response.data)

    def test_door_request_same_door_and_setup_combines_and_updates_timestamp(self):
        first_time = datetime(2026, 6, 12, 12, 0)
        second_time = datetime(2026, 6, 12, 12, 7)

        update_uld_request(
            self.gateway,
            "D34",
            {"A2": 1, "A1": 2, "AMP": 0},
            setup_needed=True,
            now=first_time,
        )
        update_uld_request(
            self.gateway,
            "D34",
            {"A2": 3, "A1": 0, "AMP": 1},
            setup_needed=True,
            now=second_time,
        )
        db.session.commit()

        request_record = NeoErmacUldRequest.query.filter_by(door="D34").one()
        self.assertEqual(request_record.a2_count, 4)
        self.assertEqual(request_record.a1_count, 2)
        self.assertEqual(request_record.amp_count, 1)
        self.assertTrue(request_record.setup_needed)
        self.assertEqual(request_record.updated_at, second_time)

    def test_door_request_same_door_different_setup_stays_separate(self):
        update_uld_request(
            self.gateway,
            "D34",
            {"A2": 1, "A1": 0, "AMP": 0},
            setup_needed=False,
            now=datetime(2026, 6, 12, 12, 0),
        )
        update_uld_request(
            self.gateway,
            "D34",
            {"A2": 0, "A1": 1, "AMP": 0},
            setup_needed=True,
            now=datetime(2026, 6, 12, 12, 5),
        )
        db.session.commit()

        self.assertEqual(NeoErmacUldRequest.query.filter_by(door="D34").count(), 2)
        self.assertEqual(
            NeoErmacUldRequest.query.filter_by(door="D34", setup_needed=False).one().a2_count,
            1,
        )
        self.assertEqual(
            NeoErmacUldRequest.query.filter_by(door="D34", setup_needed=True).one().a1_count,
            1,
        )

    def test_discharge_view_only_user_cannot_send_ulds(self):
        edit_rule = PermissionRule.query.filter_by(
            permission_key="neosektor.discharge.edit"
        ).one()
        edit_rule.minimum_role = "simulator"
        self._add_uld_request("D34", a2_count=2)
        db.session.commit()
        self._login_approved_user(role="operator")

        request_record = NeoErmacUldRequest.query.filter_by(door="D34").one()
        page = self.client.get(f"/neosektor/discharge?request_id={request_record.id}")
        response = self.client.post(
            "/neosektor/discharge/send",
            json={"door": "D34", "uld_type": "A2", "quantity": 1},
        )

        self.assertEqual(page.status_code, 200)
        self.assertIn(b"VIEW ONLY", page.data)
        self.assertIn(b"View-only access", page.data)
        self.assertNotIn(b"SEND ON THE WAY", page.data)
        self.assertEqual(response.status_code, 403)
        self.assertEqual(NeoSektorUldOnTheWayEvent.query.count(), 0)
        self.assertEqual(NeoErmacUldRequest.query.filter_by(door="D34").one().a2_count, 2)

    def test_discharge_selected_request_form_sends_all_uld_types(self):
        request_record = self._add_uld_request("D34", a2_count=3, a1_count=1, amp_count=0)
        db.session.commit()
        self._login_approved_user(role="operator")

        response = self.client.post(
            "/neosektor/discharge/send",
            data={
                "door": "D34",
                "request_id": str(request_record.id),
                "send_a2_count": "2",
                "send_a1_count": "1",
                "send_amp_count": "4",
            },
            follow_redirects=False,
        )

        saved = NeoErmacUldRequest.query.filter_by(door="D34").one()
        events = NeoSektorUldOnTheWayEvent.query.order_by(
            NeoSektorUldOnTheWayEvent.id.asc()
        ).all()
        self.assertEqual(response.status_code, 302)
        self.assertEqual(response.location, "/neosektor/discharge")
        self.assertEqual(saved.a2_count, 1)
        self.assertEqual(saved.a1_count, 0)
        self.assertEqual(saved.amp_count, 0)
        self.assertEqual(
            [(event.uld_type, event.quantity) for event in events],
            [("A2", 2), ("A1", 1), ("AMP", 4)],
        )

    def test_discharge_edit_user_can_send_ulds_and_reduce_requested_count(self):
        self._add_uld_request("D34", a2_count=3, a1_count=1)
        db.session.commit()
        self._login_approved_user(role="operator")

        response = self.client.post(
            "/neosektor/discharge/send",
            json={"door": "D34", "uld_type": "A2", "quantity": 2},
        )

        self.assertEqual(response.status_code, 200)
        payload = response.get_json()
        self.assertTrue(payload["ok"])
        self.assertEqual(payload["event"]["door"], "D34")
        self.assertEqual(payload["event"]["uld_type"], "A2")
        self.assertEqual(payload["event"]["quantity"], 2)
        self.assertEqual(NeoErmacUldRequest.query.filter_by(door="D34").one().a2_count, 1)
        event = NeoSektorUldOnTheWayEvent.query.one()
        self.assertEqual(event.quantity, 2)
        self.assertEqual(event.uld_type, "A2")

    def test_discharge_edit_user_can_send_a1_and_amp_ulds(self):
        self._add_uld_request("D34", a1_count=1, amp_count=2)
        db.session.commit()
        self._login_approved_user(role="operator")

        a1_response = self.client.post(
            "/neosektor/discharge/send",
            json={"door": "D34", "uld_type": "A1", "quantity": 1},
        )
        amp_response = self.client.post(
            "/neosektor/discharge/send",
            json={"door": "D34", "uld_type": "AMP", "quantity": 2},
        )

        events = NeoSektorUldOnTheWayEvent.query.order_by(
            NeoSektorUldOnTheWayEvent.id.asc()
        ).all()
        self.assertEqual(a1_response.status_code, 200)
        self.assertEqual(amp_response.status_code, 200)
        self.assertEqual(NeoErmacUldRequest.query.filter_by(door="D34").count(), 0)
        self.assertEqual(
            [(event.uld_type, event.quantity) for event in events],
            [("A1", 1), ("AMP", 2)],
        )

    def test_discharge_oversend_records_actual_sent_and_closes_request(self):
        self._add_uld_request("D34", a2_count=1)
        db.session.commit()
        self._login_approved_user(role="operator")

        response = self.client.post(
            "/neosektor/discharge/send",
            json={"door": "D34", "uld_type": "A2", "quantity": 5},
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.get_json()["event"]["quantity"], 5)
        self.assertEqual(NeoErmacUldRequest.query.filter_by(door="D34").count(), 0)
        self.assertEqual(NeoSektorUldOnTheWayEvent.query.one().quantity, 5)

    def test_discharge_partial_send_keeps_remaining_request(self):
        self._add_uld_request("D34", a2_count=3, a1_count=2)
        db.session.commit()
        self._login_approved_user(role="operator")

        response = self.client.post(
            "/neosektor/discharge/send",
            json={"door": "D34", "uld_type": "A2", "quantity": 1},
        )

        saved = NeoErmacUldRequest.query.filter_by(door="D34").one()
        self.assertEqual(response.status_code, 200)
        self.assertEqual(saved.a2_count, 2)
        self.assertEqual(saved.a1_count, 2)
        self.assertEqual(saved.amp_count, 0)

    def test_each_discharge_send_creates_separate_expiring_event(self):
        base_time = datetime(2026, 6, 12, 12, 4)
        self._add_uld_request("D34", a2_count=3)
        first_event = send_uld_on_the_way(self.gateway, "D34", "A2", 2, now=base_time)
        second_event = send_uld_on_the_way(
            self.gateway,
            "D34",
            "A2",
            1,
            now=base_time + timedelta(minutes=3),
        )
        db.session.commit()

        self.assertNotEqual(first_event.id, second_event.id)
        self.assertEqual(first_event.expires_at_utc, base_time + timedelta(minutes=5))
        self.assertEqual(
            second_event.expires_at_utc,
            base_time + timedelta(minutes=8),
        )
        self.assertEqual(
            [event.quantity for event in active_on_the_way_events(self.gateway, now=base_time + timedelta(minutes=4, seconds=59))],
            [2, 1],
        )
        self.assertEqual(
            [event.quantity for event in active_on_the_way_events(self.gateway, now=base_time + timedelta(minutes=5))],
            [1],
        )
        self.assertEqual(
            active_on_the_way_events(self.gateway, now=base_time + timedelta(minutes=8)),
            [],
        )

    def test_discharge_fulfilled_request_disappears_from_queue(self):
        sent_at = datetime.utcnow()
        self._add_uld_request("D34", a2_count=1)
        send_uld_on_the_way(self.gateway, "D34", "A2", 1, now=sent_at)
        db.session.commit()
        self._login_approved_user(role="operator")

        response = self.client.get("/neosektor/discharge")

        self.assertEqual(response.status_code, 200)
        self.assertNotIn(b"D34", response.data)
        self.assertIn(b"NO ACTIVE ULD REQUESTS", response.data)

    def test_discharge_sorting_puts_setup_needed_requests_first(self):
        normal = self._add_uld_request("D34", a2_count=1, setup_needed=False)
        setup = self._add_uld_request("D1", a1_count=1, setup_needed=True)
        normal.updated_at = datetime(2026, 6, 12, 12, 0)
        setup.updated_at = datetime(2026, 6, 12, 12, 5)
        db.session.commit()

        views = active_request_views(self.gateway, now=datetime(2026, 6, 12, 12, 10))

        self.assertEqual([row["door"] for row in views], ["D1", "D34"])

    def test_discharge_sorting_uses_oldest_timestamp_within_priority_group(self):
        newer = self._add_uld_request("D34", a2_count=1, setup_needed=False)
        older = self._add_uld_request("D1", a1_count=1, setup_needed=False)
        newer.updated_at = datetime(2026, 6, 12, 12, 5)
        older.updated_at = datetime(2026, 6, 12, 12, 0)
        db.session.commit()

        views = active_request_views(self.gateway, now=datetime(2026, 6, 12, 12, 10))

        self.assertEqual([row["door"] for row in views], ["D1", "D34"])

    def test_discharge_state_reflects_request_changes_from_another_update_cycle(self):
        request_record = self._add_uld_request("D34", a2_count=1, a1_count=0, amp_count=0)
        db.session.commit()
        self._login_approved_user(role="operator")

        first_response = self.client.get("/neosektor/discharge/state")
        request_record.a2_count = 0
        request_record.a1_count = 3
        request_record.amp_count = 1
        request_record.setup_needed = True
        db.session.commit()
        second_response = self.client.get("/neosektor/discharge/state")

        first_payload = first_response.get_json()
        second_payload = second_response.get_json()
        self.assertEqual(first_response.status_code, 200)
        self.assertEqual(first_payload["state"]["requests"][0]["counts"]["A2"], 1)
        self.assertFalse(first_payload["state"]["requests"][0]["setup_needed"])
        self.assertEqual(second_response.status_code, 200)
        self.assertEqual(
            second_payload["state"]["requests"][0]["counts"],
            {"A2": 0, "A1": 3, "AMP": 1},
        )
        self.assertTrue(second_payload["state"]["requests"][0]["setup_needed"])

    def test_discharge_state_reflects_active_on_the_way_events_and_excludes_expired(self):
        now = datetime.utcnow()
        self._add_uld_request("D34", a2_count=1)
        db.session.add_all(
            [
                NeoSektorUldOnTheWayEvent(
                    gateway_id=self.gateway.id,
                    door="D34",
                    uld_type="A2",
                    quantity=1,
                    sent_at_utc=now,
                    expires_at_utc=now + timedelta(minutes=5),
                ),
                NeoSektorUldOnTheWayEvent(
                    gateway_id=self.gateway.id,
                    door="D34",
                    uld_type="AMP",
                    quantity=2,
                    sent_at_utc=now - timedelta(minutes=10),
                    expires_at_utc=now - timedelta(minutes=5),
                ),
            ]
        )
        db.session.commit()
        self._login_approved_user(role="operator")

        response = self.client.get("/neosektor/discharge/state")

        payload = response.get_json()
        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(payload["state"]["requests"]), 1)
        self.assertEqual(
            [event["uld_type"] for event in payload["state"]["requests"][0]["on_the_way_events"]],
            ["A2"],
        )
        self.assertIn(
            "1 A2 sent at",
            payload["state"]["requests"][0]["on_the_way_events"][0]["label"],
        )

    def test_discharge_state_sorting_puts_setup_needed_first_after_refresh(self):
        normal = self._add_uld_request("D34", a2_count=1, setup_needed=False)
        setup = self._add_uld_request("D1", a1_count=1, setup_needed=True)
        normal.updated_at = datetime(2026, 6, 12, 12, 0)
        setup.updated_at = datetime(2026, 6, 12, 12, 5)
        db.session.commit()
        self._login_approved_user(role="operator")

        response = self.client.get("/neosektor/discharge/state")

        payload = response.get_json()
        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            [request_row["door"] for request_row in payload["state"]["requests"]],
            ["D1", "D34"],
        )

    def test_discharge_state_uses_node_access_for_read_only_view(self):
        self._login_approved_user(role="watcher")

        response = self.client.get("/neosektor/discharge/state")

        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.get_json()["ok"])

    def test_driver_routing_loads_for_view_authorized_user(self):
        self._login_approved_user(role="watcher")

        response = self.client.get("/neosektor/driver-routing")

        self.assertEqual(response.status_code, 200)
        self.assertIn(
            b'<h1 id="neosektor-driver-title">Driver Routing</h1>',
            response.data,
        )
        self.assertIn(b"<title>Driver Routing | NeoSektor</title>", response.data)
        self.assertIn(b"driver-wave", response.data)
        self.assertIn(b"driver-bay-priority", response.data)
        self.assertIn(b"data-driver-routing", response.data)
        self.assertIn(b"neosektor-driver-page", response.data)
        self.assertNotIn(b"operation-refresh-banner", response.data)
        self.assertNotIn(b"neosektor-refresh-paused", response.data)
        self.assertNotIn(b"LIVE UPDATES", response.data)
        self.assertNotIn(b"KEEP LIVE", response.data)
        self.assertNotIn(b"MONITOR MODE", response.data)
        self.assertIn(b"continuousWhileVisible: true", response.data)
        self.assertIn(b"scheduleNextWindowWake", response.data)
        self.assertIn(b"visibilitychange", response.data)
        self.assertIn(b'href="/neosektor"', response.data)
        self.assertIn(b"Back", response.data)
        self.assertIn(b"Change Characters", response.data)
        self.assertNotIn(b"Logged in", response.data)
        self.assertIn(b"Logout", response.data)
        self.assertNotIn(b"data-neosektor-internal-menu", response.data)
        self.assertNotIn(b"motherbrain-header-nav", response.data)
        self.assertNotIn(b"VIEW ONLY", response.data)
        self.assertNotIn(b"EDIT ENABLED", response.data)
        self.assertNotIn(b"driver-wave-context", response.data)
        self.assertNotIn(b"data-driver-east-count", response.data)
        self.assertNotIn(b"data-driver-west-count", response.data)
        self.assertNotIn(b"data-driver-offset-input", response.data)
        self.assertNotIn(b"West Offset", response.data)
        self.assertNotIn(b"SCREEN LOGIC WILL BE COPIED", response.data)
        self.assertLess(response.data.index(b"driver-wave-first"), response.data.index(b"driver-bay-priority"))
        self.assertLess(response.data.index(b"driver-bay-priority"), response.data.index(b"driver-wave-second"))
        self.assertIn(b"driver-wave-message", response.data)
        self.assertIn(b"1ST WAVE NOT ARRIVED", response.data)
        self.assertNotIn(b"East Ballmat <span", response.data)
        self.assertNotIn(b"West Ballmat <span", response.data)
        self.assertIn(b"targetNode.textContent = targetLabel;", response.data)
        self.assertIn(b"instruction.textContent = instructionLabel;", response.data)
        self.assertNotIn(b"targetNode.textContent = route.target;", response.data)

    def test_driver_routing_tv_cut_message_has_two_lines_only_in_tv_mode(self):
        self._login_approved_user(role="watcher")
        for suffix in ("", "?tv=1"):
            with self.subTest(suffix=suffix):
                response = self.client.get("/neosektor/driver-routing" + suffix)
                self.assertEqual(response.status_code, 200)
                root = document(response)
                cut = root.one(**{"data-driver-discharge-cut": None})
                if suffix:
                    self.assertEqual([line.text for line in cut.findall("span")],
                                     ["DISCHARGE CUT.", "REPORT TO DOORS."])
                    self.assertNotIn("Discharge cut. Report to doors.", cut.text)
                    asset_version = "ui=20260918-tv-scale-v2"
                else:
                    self.assertEqual(cut.text, "Discharge cut. Report to doors.")
                    self.assertFalse(cut.findall("span"))
                    asset_version = "ui=20260916-bay-numbers"
                stylesheet = next(link.attrs["href"] for link in root.findall("link")
                                  if "neosektor_driver_routing.css" in link.attrs.get("href", ""))
                self.assertIn(asset_version, stylesheet)
                self.assertFalse(root.findall(**{"data-driver-rank": None}))
                self.assertFalse(root.findall(cls="driver-priority-rank"))

    def test_driver_tv_scale_is_unconditional_and_not_recapped_on_narrow_portrait(self):
        css = Path(self.app.root_path, "static/css/neosektor_driver_routing.css").read_text(encoding="utf-8")
        default, responsive = css.split("@media", 1)

        def rule(selector):
            return default.split(selector + " {", 1)[1].split("}", 1)[0]

        board = rule("#sektor-tv .neosektor-driver-board")
        self.assertIn("grid-template-rows:minmax(0,1fr) minmax(0,.52fr) minmax(0,1fr)", board)
        strip = rule("#sektor-tv .neosektor-driver-bay-priority")
        for declaration in ("width:100%", "max-width:none", "height:100%", "min-height:0"):
            self.assertIn(declaration, strip)
        self.assertIn("font:600 clamp(28px,6.372vh,max(94px,8.7vw))",
                      rule("#sektor-tv .driver-wave-label"))
        self.assertIn("font:600 max(28px,8.352vw)",
                      rule("#sektor-tv :is(.driver-target-node,.driver-wave-message)"))
        self.assertIn("font:600 max(20px,4.779vw)", rule("#sektor-tv .driver-instruction"))
        arrow = rule("#sektor-tv .driver-arrow")
        self.assertIn("width:58%", arrow)
        self.assertIn("height:18vw", arrow)
        self.assertIn("polygon(0 30%,64% 30%,64% 0,100% 50%,64% 100%,64% 70%,0 70%)",
                      rule("#sektor-tv .driver-arrow::before"))
        self.assertIn("font-size:max(60px,17.28vw)",
                      rule('#sektor-tv [data-driver-routing] [data-pickup="front"] [data-driver-bay-name]'))
        # These were the two breakpoint-dependent caps that defeated TV sizing.
        self.assertNotIn("min-width:601px", css)
        self.assertNotIn("--tv-compact-arrow-height", css)
        self.assertNotIn("--tv-arrow-height", css)
        narrow, landscape = responsive.split("@media (orientation:landscape)", 1)
        self.assertNotIn("#sektor-tv .driver-arrow", narrow)
        self.assertNotIn("#sektor-tv .driver-wave-label", narrow)
        self.assertNotIn("#sektor-tv :is(.driver-target-node", narrow)
        self.assertNotIn("#sektor-tv .driver-instruction", narrow)
        self.assertIn("#sektor-tv .driver-arrow { height:9vh; }", landscape)

    def test_driver_routing_css_uses_wide_arrows_without_sidebars(self):
        css = stylesheet_source()
        driver_body_block = css.split(
            ".blueprint-neosektor .driver-body {",
            1,
        )[1].split("}", 1)[0]
        routing_block = css.split(
            ".blueprint-neosektor .driver-routing {",
            1,
        )[1].split("}", 1)[0]
        wave_label_block = css.split(
            ".blueprint-neosektor .driver-wave-label {",
            1,
        )[1].split("}", 1)[0]
        legacy_card_bar_block = css.split(
            ".neosektor-driver-wave-card::before {",
            1,
        )[1].split("}", 1)[0]
        wave_bar_block = css.split(
            ".blueprint-neosektor .driver-wave::before {",
            1,
        )[1].split("}", 1)[0]
        arrow_block = css.split(
            ".blueprint-neosektor .driver-arrow {",
            1,
        )[1].split("}", 1)[0]
        target_block = css.split(
            ".blueprint-neosektor .driver-target strong {",
            1,
        )[1].split("}", 1)[0]
        instruction_block = css.split(
            ".blueprint-neosektor .driver-instruction {",
            1,
        )[1].split("}", 1)[0]
        bay_priority_block = css.split(
            ".blueprint-neosektor .driver-bay-priority {",
            1,
        )[1].split("}", 1)[0]
        driver_priority_layout_block = css.split(
            "body.blueprint-neosektor.neosektor-driver-page .driver-bay-priority {",
            1,
        )[1].split("}", 1)[0]
        shaft_block = css.split(
            ".blueprint-neosektor .driver-arrow::before {",
            1,
        )[1].split("}", 1)[0]
        head_block = css.rsplit(
            ".blueprint-neosektor .driver-arrow::after {",
            1,
        )[1].split("}", 1)[0]
        mobile_arrow_block = css.rsplit(
            ".blueprint-neosektor .driver-arrow {",
            1,
        )[1].split("}", 1)[0]

        self.assertIn("content: none;", legacy_card_bar_block)
        self.assertIn("content: none;", wave_bar_block)
        self.assertIn("width: 100%;", driver_body_block)
        self.assertIn("max-width: none;", driver_body_block)
        self.assertIn("width: 100%;", routing_block)
        self.assertIn(
            "font-size: clamp(3.6rem, min(12.6vw, 9.6svh), 7.05rem);",
            wave_label_block,
        )
        self.assertIn("width: min(90%, 640px);", arrow_block)
        self.assertIn("height: clamp(115px, 18svh, 220px);", arrow_block)
        self.assertIn("font-size: 0;", arrow_block)
        self.assertIn(
            ".blueprint-neosektor .driver-arrow[hidden] {\n    display: none !important;",
            css,
        )
        self.assertIn("order: 1;", arrow_block)
        self.assertIn("order: 2;", target_block)
        self.assertIn("align-self: center;", target_block)
        self.assertIn("grid-template-rows: auto minmax(0, 1fr);", css)
        self.assertIn("align-content: stretch;", css)
        self.assertIn("margin-top: clamp(4px, 0.5svh, 8px);", css)
        self.assertIn("font-size: 2.16em;", instruction_block)
        self.assertIn("width: 100%;", shaft_block)
        self.assertIn("height: clamp(70px, 11.5svh, 140px);", shaft_block)
        self.assertIn("clip-path: polygon", shaft_block)
        self.assertIn("linear-gradient(90deg, #720812", shaft_block)
        self.assertIn("content: none;", head_block)
        self.assertNotIn("border-right:", head_block)
        self.assertIn("scaleX(-1)", css)
        self.assertIn("font-size: clamp(0.68rem, min(2.1vw, 1.7svh), 1.05rem);", css)
        self.assertIn("min-height: clamp(144px, 21svh, 236px);", bay_priority_block)
        self.assertIn("width: min(78vw, 1080px);", driver_priority_layout_block)
        self.assertIn("margin-inline: auto;", driver_priority_layout_block)
        self.assertIn("justify-content: center;", driver_priority_layout_block)
        self.assertIn("min-height: 0;", driver_priority_layout_block)
        self.assertIn("height: clamp(170px, 19svh, 210px);", driver_priority_layout_block)
        self.assertIn(
            "font-size: clamp(2.85rem, min(8.4vw, 7.8svh), 4.95rem);",
            css,
        )
        self.assertIn(
            "font-size: clamp(5.25rem, min(16vw, 14svh), 9.4rem);",
            css,
        )
        self.assertIn("font-size: 0.92rem;", css)
        self.assertIn("width: 98%;", mobile_arrow_block)

    def test_driver_routing_uses_node_access_for_read_only_view(self):
        view_rule = PermissionRule.query.filter_by(
            permission_key="neosektor.driver_routing.view"
        ).one()
        view_rule.minimum_role = "simulator"
        db.session.commit()
        self._login_approved_user(role="operator")

        response = self.client.get("/neosektor/driver-routing", follow_redirects=False)

        self.assertEqual(response.status_code, 200)

    def test_driver_routing_no_longer_updates_offset(self):
        self._login_approved_user(role="watcher")

        response = self.client.post(
            "/neosektor/driver-routing/update",
            json={"west_offset": 4},
        )

        self.assertEqual(response.status_code, 404)
        self.assertEqual(NeoSektorDriverRouteSetting.query.count(), 0)

    def test_edit_authorized_tunnel_conductor_user_can_update_driver_route_offset(self):
        self._login_approved_user(role="simulator")

        response = self.client.post(
            "/neosektor/tunnel-conductor/offset",
            json={"west_offset": 4},
        )

        self.assertEqual(response.status_code, 200)
        payload = response.get_json()
        self.assertTrue(payload["ok"])
        self.assertEqual(payload["state"]["routing"]["west_offset"], 4)
        self.assertEqual(
            NeoSektorDriverRouteSetting.query.filter_by(
                route_name="WEST OFFSET",
            ).one().route_value,
            "4",
        )

    def test_tunnel_conductor_driver_route_overrides_are_independent_and_persisted(self):
        self._login_approved_user(role="simulator")
        self.client.post(
            "/neosektor/tunnel-conductor/ballmat",
            json={
                "side": "east",
                "waves": {"first": {"count": 2}, "second": {"count": 8}},
                "open_bays": 1,
                "bay_statuses": {},
            },
        )
        self.client.post(
            "/neosektor/tunnel-conductor/ballmat",
            json={
                "side": "west",
                "waves": {"first": {"count": 9}, "second": {"count": 1}},
                "open_bays": 3,
                "bay_statuses": {},
            },
        )

        initial = self.client.get("/neosektor/driver-routing/state").get_json()["state"]
        self.assertEqual(initial["routing"]["routes"]["first"]["override"], "auto")
        self.assertEqual(initial["routing"]["routes"]["second"]["override"], "auto")
        before_counts = (
            initial["routing"]["routes"]["first"]["east_count"],
            initial["routing"]["routes"]["first"]["west_count"],
            initial["waves"],
        )

        response = self.client.post(
            "/neosektor/tunnel-conductor/settings",
            json={"first_override": "east", "second_override": "west"},
        )

        self.assertEqual(response.status_code, 200)
        routing = response.get_json()["state"]["routing"]
        self.assertEqual(routing["routes"]["first"]["target"], "East Ballmat Stay Right")
        self.assertEqual(routing["routes"]["first"]["route_source"], "MANUAL OVERRIDE")
        self.assertEqual(routing["routes"]["second"]["target"], "West Ballmat Stay Left")
        self.assertEqual(routing["routes"]["second"]["route_source"], "MANUAL OVERRIDE")
        self.assertEqual(
            (routing["routes"]["first"]["east_count"], routing["routes"]["first"]["west_count"], response.get_json()["state"]["waves"]),
            before_counts,
        )
        self.assertEqual(
            NeoSektorDriverRouteSetting.query.filter_by(route_name="1ST WAVE OVERRIDE").one().route_value,
            "east",
        )
        self.assertEqual(
            NeoSektorDriverRouteSetting.query.filter_by(route_name="2ND WAVE OVERRIDE").one().route_value,
            "west",
        )
        driver_board = self.client.get("/neosektor/driver-routing")
        self.assertNotIn(b"MANUAL OVERRIDE", driver_board.data)
        self.assertNotIn(b"data-driver-route-source", driver_board.data)

        switched = self.client.post(
            "/neosektor/tunnel-conductor/settings",
            json={"first_override": "west", "second_override": "east"},
        ).get_json()["state"]["routing"]
        self.assertEqual(switched["routes"]["first"]["target"], "West Ballmat Stay Left")
        self.assertEqual(switched["routes"]["second"]["target"], "East Ballmat Stay Right")

        restored = self.client.post(
            "/neosektor/tunnel-conductor/settings",
            json={"first_override": "auto", "second_override": "auto"},
        ).get_json()["state"]["routing"]
        self.assertEqual(restored["routes"]["first"]["override"], "auto")
        self.assertEqual(restored["routes"]["first"]["target"], "East Ballmat Stay Right")
        self.assertEqual(restored["routes"]["second"]["override"], "auto")

    def test_tunnel_override_auto_ack_persistence_and_refresh_are_equivalent(self):
        self._login_approved_user(role="simulator")
        self._add_sort_operation(date.today(), "night")
        self._set_sort_window("night", time(0, 0), time(23, 59, 59))
        settings_url = "/neosektor/tunnel-conductor/settings"
        state_url = "/neosektor/tunnel-conductor/state"
        for wave, row_name in (("first", "1ST WAVE OVERRIDE"), ("second", "2ND WAVE OVERRIDE")):
            other = "second" if wave == "first" else "first"
            for manual in ("west", "east"):
                with self.subTest(wave=wave, manual=manual):
                    forced = self.client.post(settings_url, json={f"{wave}_override": manual,
                                                                 f"{other}_override": "east"})
                    self.assertEqual(forced.status_code, 200)
                    before = self.client.get(state_url).get_json()
                    response = self.client.post(settings_url, json={f"{wave}_override": "auto"})
                    self.assertEqual(response.status_code, 200)
                    ack = response.get_json()["state"]["routing"]["routes"]
                    self.assertEqual(ack[wave]["override"], "auto")
                    self.assertEqual(ack[wave]["route_source"], "AUTO")
                    self.assertEqual(ack[other]["override"], "east")
                    db.session.expire_all()
                    self.assertEqual(NeoSektorDriverRouteSetting.query.filter_by(
                        route_name=row_name).one().route_value, "auto")

                    writes = []
                    def capture(_conn, _cursor, statement, _params, _context, _many):
                        if statement.lstrip().split(None, 1)[0].upper() in {"INSERT", "UPDATE", "DELETE"}:
                            writes.append(statement)
                    engine = db.engine
                    event.listen(engine, "before_cursor_execute", capture)
                    try:
                        refreshed = self.client.get(state_url, query_string={"revision": before["revision"]}).get_json()
                        driver = self.client.get("/neosektor/driver-routing/state").get_json()
                        unchanged = self.client.get(state_url, query_string={"revision": refreshed["revision"]}).get_json()
                        page = self.client.get("/neosektor/tunnel-conductor")
                    finally:
                        event.remove(engine, "before_cursor_execute", capture)
                    self.assertTrue(refreshed["changed"])
                    self.assertFalse(unchanged["changed"])
                    self.assertEqual(refreshed["state"]["routing"]["routes"], ack)
                    self.assertEqual(driver["state"]["routing"]["routes"], ack)
                    self.assertEqual(page.status_code, 200)
                    self.assertRegex(page.get_data(as_text=True),
                                     rf'value="1"\s+data-tunnel-route-override-input="{wave}"')
                    self.assertEqual(writes, [], "Refresh and reload must not mutate canonical overrides")

    def test_new_neosektor_sort_defaults_driver_route_overrides_to_auto(self):
        state = driver_routing_state_payload(
            self.gateway,
            sort_date=date(2031, 1, 6),
            sort_name="night",
        )

        self.assertEqual(state["routing"]["routes"]["first"]["override"], "auto")
        self.assertEqual(state["routing"]["routes"]["second"]["override"], "auto")

    def test_tunnel_conductor_route_offset_clamps_to_non_negative_standalone_behavior(self):
        self._login_approved_user(role="simulator")

        response = self.client.post(
            "/neosektor/tunnel-conductor/offset",
            json={"west_offset": -5},
        )

        self.assertEqual(response.status_code, 200)
        payload = response.get_json()
        self.assertTrue(payload["ok"])
        self.assertEqual(payload["state"]["routing"]["west_offset"], 0)
        self.assertEqual(
            NeoSektorDriverRouteSetting.query.filter_by(
                route_name="WEST OFFSET",
            ).one().route_value,
            "0",
        )

    def test_driver_routing_reflects_shared_neosektor_state(self):
        self._login_approved_user(role="simulator")
        self.client.get("/neosektor/ebm")
        self.client.post(
            "/neosektor/ballmat/update?side=east",
            json={
                "side": "east",
                "waves": {
                    "first": {"count": 7, "status": "Light"},
                    "second": {"count": 2, "status": "Light"},
                },
                "open_bays": 3,
                "bay_statuses": {"Bay 1": "Moderate"},
            },
        )
        self.client.post(
            "/neosektor/tunnel-conductor/offset",
            json={"west_offset": 3},
        )

        page = self.client.get("/neosektor/driver-routing")
        state_response = self.client.get("/neosektor/driver-routing/state")

        payload = state_response.get_json()
        self.assertEqual(page.status_code, 200)
        self.assertIn(b"West Ballmat Stay Left", page.data)
        self.assertIn(b"East Ballmat Stay Right", page.data)
        self.assertEqual(payload["state"]["routing"]["west_offset"], 3)
        self.assertEqual(payload["state"]["routing"]["routes"]["first"]["east_count"], 7)
        self.assertEqual(payload["state"]["routing"]["routes"]["second"]["east_count"], 2)
        self.assertEqual(
            payload["state"]["routing"]["routes"]["first"]["target"],
            "West Ballmat Stay Left",
        )
        self.assertEqual(
            payload["state"]["routing"]["routes"]["second"]["target"],
            "East Ballmat Stay Right",
        )
        self.assertEqual(payload["state"]["sides"]["east"]["open_bays"], 3)

    def test_driver_routing_zero_counts_use_standalone_open_bay_tiebreaker(self):
        self._login_approved_user(role="operator")
        self.client.post(
            "/neosektor/ballmat/update?side=east",
            json={
                "side": "east",
                "waves": {
                    "first": {"count": 0, "status": "Empty"},
                    "second": {"count": 0, "status": "Empty"},
                },
                "open_bays": 1,
                "bay_statuses": {},
            },
        )
        self.client.post(
            "/neosektor/ballmat/update?side=west",
            json={
                "side": "west",
                "waves": {
                    "first": {"count": 0, "status": "Empty"},
                    "second": {"count": 0, "status": "Empty"},
                },
                "open_bays": 2,
                "bay_statuses": {},
            },
        )

        response = self.client.get("/neosektor/driver-routing/state")

        self.assertEqual(response.status_code, 200)
        routing = response.get_json()["state"]["routing"]
        self.assertEqual(routing["routes"]["first"]["target"], "West Ballmat Stay Left")
        self.assertEqual(routing["routes"]["second"]["target"], "West Ballmat Stay Left")

    def test_driver_routing_uses_open_bay_capacity_as_net_pressure(self):
        west_capacity_route = _driver_wave_route(2, 0, 0, 9, 0)
        east_capacity_route = _driver_wave_route(8, 3, 7, 0, 0)
        no_open_bay_route = _driver_wave_route(6, 4, 0, 0, 0)
        offset_route = _driver_wave_route(6, 4, 0, 0, 2)

        self.assertEqual(west_capacity_route["direction"], "west")
        self.assertEqual(east_capacity_route["direction"], "east")
        self.assertEqual(no_open_bay_route["direction"], "west")
        self.assertEqual(offset_route["direction"], "east")

    def test_driver_routing_west_offset_changes_standalone_threshold_output(self):
        self._login_approved_user(role="simulator")
        self.client.post(
            "/neosektor/ballmat/update?side=east",
            json={
                "side": "east",
                "waves": {
                    "first": {"count": 6, "status": "Moderate"},
                    "second": {"count": 0, "status": "Empty"},
                },
                "open_bays": 0,
                "bay_statuses": {},
            },
        )
        self.client.post(
            "/neosektor/ballmat/update?side=west",
            json={
                "side": "west",
                "waves": {
                    "first": {"count": 4, "status": "Light"},
                    "second": {"count": 0, "status": "Empty"},
                },
                "open_bays": 0,
                "bay_statuses": {},
            },
        )

        before_offset = self.client.get("/neosektor/driver-routing/state").get_json()
        self.client.post("/neosektor/tunnel-conductor/offset", json={"west_offset": 2})
        after_offset = self.client.get("/neosektor/driver-routing/state").get_json()

        self.assertEqual(
            before_offset["state"]["routing"]["routes"]["first"]["target"],
            "West Ballmat Stay Left",
        )
        self.assertEqual(
            after_offset["state"]["routing"]["routes"]["first"]["target"],
            "East Ballmat Stay Right",
        )
        self.assertEqual(after_offset["state"]["routing"]["west_offset"], 2)

    def test_driver_bay_priority_matches_standalone_status_then_bay_number(self):
        self._login_approved_user(role="operator")
        self.client.post(
            "/neosektor/ballmat/update?side=east",
            json={
                "side": "east",
                "waves": {},
                "open_bays": 0,
                "bay_statuses": {
                    "Bay 1": "Full",
                    "Bay 2": "Moderate",
                    "Bay 3": "Full",
                },
            },
        )
        self.client.post(
            "/neosektor/ballmat/update?side=west",
            json={
                "side": "west",
                "waves": {},
                "open_bays": 0,
                "bay_statuses": {
                    "Bay 4": "Overflowing",
                    "Bay 5": "Full",
                },
            },
        )

        response = self.client.get("/neosektor/driver-routing/state")

        self.assertEqual(response.status_code, 200)
        priority = response.get_json()["state"]["routing"]["bay_priority"]
        self.assertEqual(
            [bay["bay_name"] for bay in priority],
            ["Bay 4", "Bay 5", "Bay 3"],
        )
        self.assertEqual(
            [bay["rank_label"] for bay in priority],
            ["1st", "2nd", "3rd"],
        )

    def test_tunnel_conductor_bay_priority_toggle_persists_and_limits_driver_display(self):
        self._login_approved_user(role="simulator")
        # Eligible non-empty bays exercise the independent enabled/disabled switch.
        for side, numbers in (("east", (1, 2, 3)), ("west", (4, 5))):
            self.client.post('/neosektor/ballmat/update?side='+side,
                json={"side":side, "bay_statuses":{f"Bay {n}":"Full" for n in numbers}})

        disabled = self.client.post(
            "/neosektor/tunnel-conductor/settings",
            json={"bay_priority_enabled": {"Bay 4": False, "Bay 5": False}},
        )

        self.assertEqual(disabled.status_code, 200)
        state = disabled.get_json()["state"]
        self.assertFalse(state["routing"]["bay_priority_enabled_bays"]["Bay 4"])
        self.assertFalse(state["routing"]["bay_priority_enabled_bays"]["Bay 5"])
        self.assertNotIn(
            "Bay 4",
            [bay["bay_name"] for bay in state["routing"]["bay_priority"]],
        )
        self.assertEqual(len(state["routing"]["bay_priority"]), 3)

        restored = self.client.post(
            "/neosektor/tunnel-conductor/settings",
            json={"bay_priority_enabled": {"Bay 4": True}},
        )
        self.assertTrue(
            restored.get_json()["state"]["routing"]["bay_priority_enabled_bays"]["Bay 4"]
        )
        self.assertEqual(
            NeoSektorDriverRouteSetting.query.filter_by(
                route_name="BAY 4 PRIORITY ENABLED"
            ).one().route_value,
            "true",
        )

    def test_driver_routing_hides_first_wave_route_when_all_in(self):
        self._login_approved_user(role="simulator")
        operation = self._add_sort_operation(date.today())
        operation.generated_by_user_id = User.query.first().id
        self.app.config['CURRENT_GATEWAY_LOCAL_DATETIME_OVERRIDE'] = datetime.combine(date.today(), time(23))
        self._set_sort_window('night', time(0), time(23, 59, 59))
        db.session.add(SortDateMission(sort_date_operation=operation, sort_date=operation.sort_date,
            gateway_code=self.gateway.code, sort_name='night', mission_type='arrival', mission_source='manual',
            wave='1', flight_number='FIRST', origin='OAK', destination='RFD', actual_block_in_datetime_utc=datetime.utcnow()))
        db.session.commit()

        response = self.client.get("/neosektor/driver-routing/state")

        first = response.get_json()["state"]["routing"]["routes"]["first"]
        self.assertEqual(first["display_state"], "all_in")
        self.assertEqual(first["display_message"], "1ST WAVE ALL IN")

    def test_second_wave_driver_routing_waits_for_canonical_block_in_then_all_in(self):
        self._login_approved_user(role="simulator")
        operation = self._add_sort_operation(date.today())
        operation.generated_by_user_id = User.query.first().id
        self.app.config['CURRENT_GATEWAY_LOCAL_DATETIME_OVERRIDE'] = datetime.combine(date.today(), time(23))
        self._set_sort_window("night", time(0, 0), time(23, 59, 59))
        mission = SortDateMission(
            sort_date_operation=operation,
            sort_date=operation.sort_date,
            gateway_code=self.gateway.code,
            sort_name=operation.sort_name,
            mission_type="arrival",
            mission_source="manual",
            wave="2",
            flight_number="RFD2",
            origin="OAK",
            destination="RFD",
        )
        db.session.add(mission)
        db.session.commit()

        self.client.get('/neosektor/driver-routing')
        endpoints = ('/neosektor/driver-routing/state',
                     '/neosektor/ballmat/state?side=east',
                     '/neosektor/ballmat/state?side=west')
        before_payloads = {url: self.client.get(url).get_json() for url in endpoints}
        for url, payload in before_payloads.items():
            separator = '&' if '?' in url else '?'
            unchanged = self.client.get(f'{url}{separator}revision={payload["revision"]}').get_json()
            self.assertFalse(unchanged['changed'])
            self.assertEqual(payload['state']['ballmat_routing']['second'], 'NOT ARRIVED')
        # No Sektor count, settings or routing rows change: only canonical Block-In.
        mission.actual_block_in_datetime_utc = datetime.utcnow()
        db.session.commit()
        after_payloads = {}
        for url, payload in before_payloads.items():
            separator = '&' if '?' in url else '?'
            changed = self.client.get(f'{url}{separator}revision={payload["revision"]}').get_json()
            self.assertTrue(changed['changed'], url)
            self.assertNotEqual(changed['revision'], payload['revision'])
            self.assertEqual(changed['state']['ballmat_routing']['second'], '-')
            self.assertEqual(changed['state']['ballmat_routing']['first'],
                             payload['state']['ballmat_routing']['first'])
            after_payloads[url] = changed
        before = before_payloads[endpoints[0]]['state']
        after = after_payloads[endpoints[0]]['state']
        # The cheap Sektor signal deliberately excludes MotherBrain mission
        # reads; the unchanged safety-net revision still catches Block-In.
        self.assertEqual(before['routing_watch'], after['routing_watch'])

        self.assertEqual(before["routing"]["routes"]["second"]["display_state"], "not_arrived")
        self.assertEqual(after["routing"]["routes"]["second"]["display_state"], "all_in")
        self.assertEqual(after["routing"]["routes"]["second"]["display_message"], "2ND WAVE ALL IN")

    def test_neosektor_dashboard_and_header_link_to_real_driver_routing(self):
        self._login_approved_user(role="operator")

        dashboard = self.client.get("/neosektor")
        driver_routing = self.client.get("/neosektor/driver-routing")

        self.assertEqual(dashboard.status_code, 200)
        self.assertIn(b'href="/neosektor/driver-routing"', dashboard.data)
        self.assertEqual(driver_routing.status_code, 200)
        self.assertIn(b'href="/neosektor"', driver_routing.data)
        self.assertIn(b"Back", driver_routing.data)
        self.assertIn(b'href="/neosektor/driver-routing"', driver_routing.data)
        sidebar = document(driver_routing).one(**{"data-operational-sidebar":None})
        self.assertEqual(len(sidebar.findall('a', 'is-active', href='/neosektor/driver-routing')), 1)

    def test_tunnel_conductor_loads_for_view_authorized_user(self):
        self._login_approved_user(role="simulator")

        response = self.client.get("/neosektor/tunnel-conductor")

        self.assertEqual(response.status_code, 200)
        self.assertIn(b"TUNNEL CONDUCTOR", response.data)
        self.assertIn(b"Ballmat Counts", response.data)
        self.assertIn(b"Driver Route Offset", response.data)
        self.assertIn(b"data-tunnel-offset-input", response.data)
        self.assertIn(b'data-tunnel-route-override="first"', response.data)
        self.assertIn(b'data-tunnel-route-override="second"', response.data)
        self.assertIn(b">1ST WAVE<", response.data)
        self.assertIn(b">2ND WAVE<", response.data)
        self.assertIn(b'type="range"', response.data)
        self.assertNotIn(b'type="radio"', response.data)
        self.assertIn(b'data-tunnel-route-override-input="first"', response.data)
        self.assertIn(b'data-tunnel-route-override-input="second"', response.data)
        self.assertIn(b"Unload Settings", response.data)
        self.assertIn(b"data-tunnel-setting=\"first_modifier\"", response.data)
        self.assertIn(b"data-settings-url=\"/neosektor/tunnel-conductor/settings\"", response.data)
        self.assertIn(b'action="/logout"', response.data)
        self.assertNotIn(b'aria-label="BACK TO NeoSektor MENU"', response.data)
        self.assertNotIn(b"motherbrain-header-nav", response.data)
        self.assertIn(b"data-tunnel-conductor", response.data)
        self.assertIn(b"data-can-edit=\"true\"", response.data)
        self.assertNotIn(b"SCREEN LOGIC WILL BE COPIED", response.data)

    def test_tunnel_conductor_left_to_arrive_renders_typeable_numeric_controls(self):
        self._login_approved_user(role="simulator")

        response = self.client.get("/neosektor/tunnel-conductor")

        self.assertEqual(response.status_code, 200)
        self.assertIn(b"data-tunnel-wave-input=\"first\"", response.data)
        self.assertIn(b"data-tunnel-wave-input=\"second\"", response.data)
        self.assertIn(b"data-neosektor-edit-key=\"wave:first\"", response.data)
        self.assertIn(b"data-neosektor-edit-key=\"routing:west_offset\"", response.data)
        self.assertIn(b"neosektor-inline-edit-error", response.data)

    def test_tunnel_conductor_bay_status_uses_compact_layout_rules(self):
        self._login_approved_user(role="simulator")

        response = self.client.get("/neosektor/tunnel-conductor")
        css = stylesheet_source()

        self.assertEqual(response.status_code, 200)
        self.assertIn(b"Bay Status", response.data)
        self.assertIn(b"class=\"tunnel-bay-card\"", response.data)
        self.assertIn("grid-template-rows: repeat(2, auto);", css)
        self.assertIn("grid-template-columns: repeat(5, minmax(0, 1fr));", css)
        self.assertIn("align-content: start;", css)
        self.assertIn("min-height: 44px;", css)

    def test_tunnel_conductor_has_desktop_workspace_and_mobile_fallback_hooks(self):
        self._login_approved_user(role="simulator")

        response = self.client.get("/neosektor/tunnel-conductor")
        css = stylesheet_source()

        self.assertEqual(response.status_code, 200)
        self.assertIn(b"data-tunnel-desktop-workspace", response.data)
        self.assertIn(b"data-tunnel-desktop-left", response.data)
        self.assertIn(b"data-tunnel-bay-column", response.data)
        self.assertIn(b"data-tunnel-operations-card", response.data)
        self.assertNotIn(b"1ST WAVE East Ballmat Count", response.data)
        self.assertNotIn(b"2ND WAVE West Ballmat Count", response.data)
        self.assertEqual(response.data.count(b"East Ballmat Count"), 2)
        self.assertEqual(response.data.count(b"West Ballmat Count"), 2)
        self.assertIn(b"East Ballmat Open Bays", response.data)
        self.assertIn(b"West Ballmat Open Bays", response.data)
        self.assertIn(b"class=\"tunnel-mobile-section-title\">Ballmat Counts", response.data)
        self.assertIn(b"class=\"tunnel-mobile-label\">West Offset", response.data)
        self.assertIn(b"data-tunnel-wave-input=\"first\"", response.data)
        self.assertIn(b"data-tunnel-wave-input=\"second\"", response.data)
        self.assertIn(b"data-open-bays", response.data)
        self.assertIn(
            "grid-template-columns: minmax(0, 1fr) minmax(210px, 0.3fr);",
            css,
        )
        self.assertIn(
            "grid-template-areas:\n"
            "            \"wave-first east-first west-first\"\n"
            "            \"wave-second east-second west-second\"\n"
            "            \"offset east-open west-open\"\n"
            "            \"operations operations operations\";",
            css,
        )
        self.assertLess(
            response.data.index(b'class="tunnel-panel tunnel-offset-panel"'),
            response.data.index(b'class="tunnel-panel tunnel-operations-card"'),
        )
        self.assertIn("grid-column: 2;", css)
        self.assertIn("grid-auto-rows: minmax(0, 1fr);", css)
        self.assertIn(".blueprint-neosektor .tunnel-operations-card {\n    display: contents;", css)
        self.assertIn("@media (min-width: 901px)", css)
        self.assertIn("@media (max-width: 900px)", css)

    def test_tunnel_conductor_desktop_count_boxes_and_square_buttons_use_consistent_rules(self):
        self._login_approved_user(role="simulator")

        response = self.client.get("/neosektor/tunnel-conductor")
        css = stylesheet_source()
        desktop_start = css.index("@media (min-width: 901px) {", css.index("/* Tunnel Conductor keeps"))
        desktop_end = css.index("@media (max-width: 900px)", desktop_start)
        desktop_css = css[desktop_start:desktop_end]
        heading_selector = (
            "body.blueprint-neosektor.node-desktop-nav-page."
            "neosektor-tunnel-operator-page .tunnel-desktop-wave-heading"
        )
        heading_rule_match = re.search(
            rf"{re.escape(heading_selector)}\s*\{{(?P<rule>[^}}]+)\}}",
            desktop_css,
        )

        self.assertEqual(response.status_code, 200)
        self.assertIn(
            f'/static/css/base.css?v={self.app.config["STATIC_ASSET_VERSION"]}'.encode(),
            response.data,
        )
        self.assertIn(b'class="tunnel-wave-workspace"', response.data)
        self.assertIn(b'class="tunnel-desktop-wave-heading"', response.data)
        self.assertEqual(response.data.count(b'tunnel-desktop-wave-heading'), 6)
        self.assertEqual(response.data.count(b'class="tunnel-desktop-wave-heading tunnel-ballmat-wave-heading"'), 4)
        self.assertEqual(response.data.count(b'class="tunnel-ballmat-wave-workspace"'), 4)
        self.assertIn(
            b'<article class="tunnel-panel tunnel-wave-panel" data-tunnel-wave-key="first">\n                    <h2 class="tunnel-desktop-wave-heading"',
            response.data,
        )
        self.assertIn("color: var(--neo-bright-silver);", desktop_css)
        self.assertIn("grid-template-rows: minmax(0, 1fr);", desktop_css)
        self.assertIn("grid-template-columns: repeat(3, minmax(0, 1fr));", desktop_css)
        self.assertIn("grid-template-columns: minmax(0, 1fr);", desktop_css)
        self.assertIsNotNone(heading_rule_match)
        heading_rule = heading_rule_match.group("rule")
        self.assertIn("display: block;", heading_rule)
        self.assertIn("font-size: 1.9rem;", heading_rule)
        self.assertIn("line-height: 1;", heading_rule)
        self.assertIn("transform: none;", heading_rule)
        self.assertIn("white-space: nowrap;", heading_rule)
        self.assertIn("font-size: 0.8rem;", desktop_css)
        self.assertIn("font-size: 0.78rem;", desktop_css)
        self.assertIn("grid-template-columns: auto auto;", desktop_css)
        self.assertIn("justify-content: center;", desktop_css)
        self.assertIn("column-gap: 12px;", desktop_css)
        self.assertIn("font-size: clamp(0.9rem, 1.15vw, 1.08rem);", desktop_css)
        self.assertIn("font-size: clamp(0.65rem, 0.9vw, 0.88rem);", desktop_css)
        self.assertIn("width: min(100%, 240px);", desktop_css)
        self.assertIn("grid-template-columns: 40px minmax(112px, 1fr) 40px;", desktop_css)
        self.assertIn("width: min(100%, 322px);", desktop_css)
        self.assertIn("grid-template-columns: 44px minmax(190px, 210px) 44px;", desktop_css)
        self.assertIn("inline-size: 44px;", desktop_css)
        self.assertIn("block-size: 44px;", desktop_css)
        self.assertIn("justify-content: center;", desktop_css)
        self.assertIn("gap: 12px;", desktop_css)
        self.assertIn("background: transparent;", desktop_css)
        self.assertIn("background: rgba(5, 7, 11, 0.88);", desktop_css)
        self.assertIn("padding-block: 4px 2px;", desktop_css)
        self.assertIn("gap: 1px;", desktop_css)
        self.assertIn("min-height: 104px;", desktop_css)
        self.assertIn("min-width: 112px;", desktop_css)
        self.assertIn("grid-row: 1 / -1;", desktop_css)
        self.assertIn("font-size: clamp(5rem, 5.5vw, 6.2rem);", desktop_css)
        self.assertIn("font-size: clamp(1.05rem, 1.7vw, 1.5rem);", desktop_css)
        self.assertIn(
            ".tunnel-arrive-control input.counter-number[data-metric=\"left_to_arrive\"]",
            css,
        )
        self.assertIn(
            ".tunnel-arrive-control strong.counter-number[data-metric=\"left_to_arrive\"]",
            css,
        )
        self.assertIn("font-size: clamp(4.14rem, 6.21vw, 6.3rem);", desktop_css)
        self.assertIn("padding-bottom: 10px;", desktop_css)
        self.assertIn("text-align: center;", desktop_css)
        self.assertIn("grid-template-areas: \"overrides settings\";", desktop_css)
        self.assertIn("grid-template-columns: minmax(0, 1.45fr) minmax(0, .78fr);", desktop_css)
        self.assertIn("appearance: none;", desktop_css)
        self.assertIn("::-webkit-slider-runnable-track", desktop_css)
        self.assertIn("::-webkit-slider-thumb", desktop_css)
        self.assertIn("::-moz-range-track", desktop_css)
        self.assertIn("::-moz-range-thumb", desktop_css)
        self.assertIn("height: 74px;", desktop_css)
        self.assertIn("color: var(--neo-bright-silver);", css)

    def test_neosektor_mobile_console_leaves_viewport_ownership_to_shared_shell(self):
        self._login_approved_user(role="simulator")

        dashboard = self.client.get("/neosektor")
        live_counts = self.client.get("/neosektor/live-counts")
        tunnel = self.client.get("/neosektor/tunnel-conductor")
        css = stylesheet_source()

        self.assertEqual(dashboard.status_code, 200)
        self.assertEqual(live_counts.status_code, 200)
        self.assertEqual(tunnel.status_code, 200)
        self.assertIn(b"data-neosektor-mobile-dashboard", dashboard.data)
        self.assertIn(b"data-live-counts", live_counts.data)
        self.assertIn(b"data-tunnel-conductor", tunnel.data)
        self.assertNotIn("html:has(body.blueprint-neosektor)", css)
        mobile = Path('app/static/css/neosektor_mobile.css').read_text()
        self.assertIn('height:auto; min-height:0; max-height:none; overflow:visible;', mobile)
        self.assertNotIn('.neo-mobile-bottom', mobile)
        for response in (dashboard, live_counts, tunnel):
            self.assertIn(b'css/neosektor_mobile.css', response.data)
        self.assertIn("grid-template-columns: repeat(2, minmax(0, 1fr));", css)
        self.assertIn("grid-template-rows: repeat(3, minmax(0, 1fr));", css)
        self.assertIn("min-height: clamp(40px, 6.7svh, 56px);", css)
        self.assertIn("min-height: clamp(56px, 8.7svh, 68px);", css)
        self.assertIn("minmax(0, 1.22fr)", css)
        self.assertIn(".tunnel-unload-metric {\n        min-height: 26px;", css)
        self.assertIn("grid-template-columns: repeat(4, minmax(0, 1fr));", css)
        self.assertIn(".tunnel-bay-card {\n        min-height: 34px;", css)
        self.assertIn("grid-template-rows: 14px repeat(3, minmax(0, 1fr));", css)

    def test_neosektor_mobile_shell_paints_the_safe_area_dark(self):
        self._login_approved_user(role="simulator")

        responses = [
            self.client.get(path)
            for path in (
                "/neosektor",
                "/neosektor/live-counts",
                "/neosektor/ebm",
                "/neosektor/wbm",
                "/neosektor/tunnel-conductor",
                "/neosektor/driver-routing",
                "/neosektor/discharge",
            )
        ]
        css = stylesheet_source()

        for response in responses:
            self.assertEqual(response.status_code, 200)
            self.assertIn(b"blueprint-neosektor", response.data)

        self.assertNotIn("html:has(body.blueprint-neosektor)", css)
        dock = Path('app/static/css/mobile_drawer.css').read_text()
        self.assertIn('background:#0c111a', dock)
        self.assertIn('calc(4px + var(--neo-safe-bottom))', dock)

    def test_mobile_ebm_and_wbm_use_normal_flow_visible_bay_tracks(self):
        self._login_approved_user(role="simulator")

        ebm = self.client.get("/neosektor/ebm")
        wbm = self.client.get("/neosektor/wbm")
        css = stylesheet_source()

        self.assertEqual(ebm.status_code, 200)
        self.assertEqual(wbm.status_code, 200)
        for response in (ebm, wbm):
            self.assertIn(b"East Bays", response.data)
            self.assertIn(b"West Bays", response.data)
            for bay_name in (b"Bay 1", b"Bay 2", b"Bay 3", b"Bay 4", b"Bay 5"):
                self.assertIn(bay_name, response.data)

        layout_start = css.index("/* NeoSektor EBM/WBM mobile normal-flow layout. */")
        layout_end = css.index(
            "body.blueprint-neosektor.neosektor-tunnel-operator-page .tunnel-wrap",
            layout_start,
        )
        mobile_layout = css[layout_start:layout_end]

        self.assertIn("grid-template-columns: repeat(2, minmax(0, 1fr));", mobile_layout)
        self.assertIn("grid-auto-flow: row;", mobile_layout)
        self.assertIn(
            "grid-template-areas:\n"
            "            \"waves\"\n"
            "            \"ballmats\";",
            mobile_layout,
        )
        self.assertIn(
            "grid-template-areas:\n"
            "            \"refresh\"\n"
            "            \"waves\"\n"
            "            \"ballmats\";",
            mobile_layout,
        )
        self.assertIn(
            "grid-template-rows: minmax(66px, 0.15fr) minmax(0, 0.85fr);",
            mobile_layout,
        )
        self.assertIn(
            "grid-template-rows: minmax(32px, auto) minmax(66px, 0.15fr) minmax(0, 0.85fr);",
            mobile_layout,
        )
        self.assertIn(".counts-wrap.has-refresh-notice", mobile_layout)
        self.assertIn(
            "grid-template-rows: 20px repeat(3, minmax(52px, 1fr)) minmax(174px, 1.9fr);",
            mobile_layout,
        )
        self.assertIn("grid-template-rows: 18px repeat(3, minmax(48px, 1fr));", mobile_layout)
        self.assertIn("grid-template-rows: 12px minmax(30px, 1fr);", mobile_layout)
        self.assertNotIn("position: absolute", mobile_layout)
        self.assertNotIn("transform:", mobile_layout)
        self.assertNotIn("margin-top: -", mobile_layout)

    def test_mobile_ebm_and_wbm_reclaim_safe_space_for_equal_card_tracks(self):
        self._login_approved_user(role="simulator")

        responses = [
            self.client.get(path)
            for path in ("/neosektor/ebm", "/neosektor/wbm")
        ]
        css = stylesheet_source()
        layout_start = css.index("/* NeoSektor EBM/WBM mobile normal-flow layout. */")
        layout_end = css.index(
            "body.blueprint-neosektor.neosektor-tunnel-operator-page .tunnel-wrap",
            layout_start,
        )
        mobile_layout = css[layout_start:layout_end]

        for response in responses:
            self.assertEqual(response.status_code, 200)
            self.assertEqual(response.data.count(b'class="counter-card"'), 4)
            self.assertEqual(
                response.data.count(b'class="counter-card neosektor-open-bay-control"'),
                2,
            )
            self.assertEqual(response.data.count(b'class="bay-card"'), 5)

        # The shared dock now owns safe-area clearance, not a Ballmat override.
        drawer_css = Path(self.app.root_path, "static/css/mobile_drawer.css").read_text()
        self.assertIn(
            "body:has(> .neo-mobile-navigation):not(.operational-board-view) > .shell > .content { padding-bottom:var(--neo-dock-clearance); }",
            drawer_css,
        )
        operator_css = Path(self.app.root_path, "static/css/neosektor_ballmat_mobile.css").read_text()
        self.assertIn("grid-template-rows:subgrid", operator_css)
        self.assertIn("grid-template-rows:minmax(40px,auto) 0 repeat(3,46px)", operator_css)
        self.assertIn("grid-template-rows:minmax(40px,auto) 25px repeat(3,46px)", operator_css)
        self.assertIn(
            "grid-template-rows: 20px repeat(3, minmax(52px, 1fr)) minmax(174px, 1.9fr);",
            mobile_layout,
        )
        self.assertIn("grid-template-rows: 18px repeat(3, minmax(48px, 1fr));", mobile_layout)
        self.assertIn("height: 100%;", mobile_layout)
        self.assertNotIn("position: absolute", mobile_layout)
        self.assertNotIn("transform:", mobile_layout)
        self.assertNotIn("margin-top: -", mobile_layout)

    def test_mobile_ebm_and_wbm_center_status_values_in_equal_taller_bay_tracks(self):
        self._login_approved_user(role="simulator")

        responses = [
            self.client.get(path)
            for path in ("/neosektor/ebm", "/neosektor/wbm")
        ]
        css = stylesheet_source()
        layout_start = css.index("/* NeoSektor EBM/WBM mobile normal-flow layout. */")
        layout_end = css.index(
            "body.blueprint-neosektor.neosektor-tunnel-operator-page .tunnel-wrap",
            layout_start,
        )
        mobile_layout = css[layout_start:layout_end]

        for response in responses:
            self.assertEqual(response.status_code, 200)
            self.assertIn(b'data-wave="first" data-metric="left_to_arrive"', response.data)
            self.assertIn(b'data-wave="second" data-metric="left_to_arrive"', response.data)
            self.assertIn(b'data-wave="first" data-metric="left_to_unload"', response.data)
            self.assertIn(b'data-wave="second" data-metric="left_to_unload"', response.data)
            for bay_name in (b"Bay 1", b"Bay 2", b"Bay 3", b"Bay 4", b"Bay 5"):
                self.assertIn(bay_name, response.data)

        self.assertIn("grid-template-rows: auto auto;", mobile_layout)
        self.assertIn("place-content: center;", mobile_layout)
        self.assertIn("justify-items: center;", mobile_layout)
        self.assertIn("grid-template-rows: 18px minmax(0, 1fr);", mobile_layout)
        self.assertIn("grid-template-rows: 20px repeat(3, minmax(52px, 1fr)) minmax(174px, 1.9fr);", mobile_layout)
        self.assertIn("grid-template-rows: 18px repeat(3, minmax(48px, 1fr));", mobile_layout)
        self.assertIn("padding: 6px 7px;", mobile_layout)
        self.assertNotIn("position: absolute", mobile_layout)
        self.assertNotIn("transform:", mobile_layout)
        self.assertNotIn("margin-top: -", mobile_layout)

    def test_mobile_ebm_and_wbm_enlarge_centered_section_headings_and_bay_sliders(self):
        self._login_approved_user(role="simulator")

        responses = [
            self.client.get(path)
            for path in ("/neosektor/ebm", "/neosektor/wbm")
        ]
        css = stylesheet_source()
        layout_start = css.index("/* NeoSektor EBM/WBM mobile normal-flow layout. */")
        layout_end = css.index(
            "body.blueprint-neosektor.neosektor-tunnel-operator-page .tunnel-wrap",
            layout_start,
        )
        mobile_layout = css[layout_start:layout_end]

        for response in responses:
            self.assertEqual(response.status_code, 200)
            for heading in (
                b"1ST WAVE",
                b"2ND WAVE",
                b"East Ballmat",
                b"West Ballmat",
                b"East Bays",
                b"West Bays",
            ):
                self.assertIn(heading, response.data)

        self.assertGreaterEqual(mobile_layout.count("place-items: center;"), 3)
        self.assertIn("font-size: 0.74rem;", mobile_layout)
        self.assertIn("font-size: 0.72rem;", mobile_layout)
        self.assertIn("grid-template-rows: minmax(0, 1fr) 18px;", mobile_layout)
        self.assertIn("min-height: 16px;", mobile_layout)
        self.assertIn("height: 16px;", mobile_layout)
        self.assertNotIn("position: absolute", mobile_layout)
        self.assertNotIn("transform:", mobile_layout)
        self.assertNotIn("margin-top: -", mobile_layout)

    def test_mobile_ebm_and_wbm_wave_labels_use_reserved_normal_flow_rows(self):
        self._login_approved_user(role="simulator")

        responses = [
            self.client.get(path)
            for path in ("/neosektor/ebm", "/neosektor/wbm")
        ]
        css = stylesheet_source()
        layout_start = css.index("/* NeoSektor EBM/WBM mobile normal-flow layout. */")
        layout_end = css.index(
            "body.blueprint-neosektor.neosektor-tunnel-operator-page .tunnel-wrap",
            layout_start,
        )
        mobile_layout = css[layout_start:layout_end]

        for response in responses:
            self.assertEqual(response.status_code, 200)
            self.assertEqual(
                response.data.count(b'class="wave-metric-label">Left to Arrive'),
                2,
            )
            self.assertEqual(
                response.data.count(b'class="wave-metric-label">Left to Unload'),
                2,
            )

        self.assertIn("grid-template-rows: auto auto;", mobile_layout)
        self.assertIn("gap: 4px;", mobile_layout)
        self.assertIn("padding: 5px 3px;", mobile_layout)
        self.assertIn("font-size: 0.54rem;", mobile_layout)
        self.assertIn("font-weight: 800;", mobile_layout)
        self.assertIn("white-space: nowrap;", mobile_layout)
        self.assertNotIn("position: absolute", mobile_layout)
        self.assertNotIn("transform:", mobile_layout)
        self.assertNotIn("margin-top: -", mobile_layout)

    def test_mobile_ebm_and_wbm_frame_only_edit_controls(self):
        self._login_approved_user(role="simulator")

        responses = [
            self.client.get(path)
            for path in ("/neosektor/ebm", "/neosektor/wbm")
        ]
        css = stylesheet_source()

        for response in responses:
            self.assertEqual(response.status_code, 200)
            self.assertIn(b'class="counter-number neosektor-numeric-input"', response.data)
            self.assertIn(b'data-bay-status=', response.data)
            self.assertIn(b'class="readonly-count"', response.data)

        self.assertIn(
            "body.blueprint-neosektor.neosektor-ballmat-operator-page .wave-card .wave-metrics div,\n"
            "    body.blueprint-neosektor.neosektor-ballmat-operator-page .counter-card,\n"
            "    body.blueprint-neosektor.neosektor-ballmat-operator-page .counter-control,\n"
            "    body.blueprint-neosektor.neosektor-ballmat-operator-page .bay-card,\n"
            "    body.blueprint-neosektor.neosektor-ballmat-operator-page .readonly-count {\n"
            "        border: 0;\n"
            "        border-radius: 0;\n"
            "        background: transparent;\n"
            "        box-shadow: none;\n"
            "    }",
            css,
        )

    def test_mobile_ebm_and_wbm_reserve_an_operation_notice_row(self):
        self._login_approved_user(role="simulator")
        self.app.config["CURRENT_GATEWAY_LOCAL_DATETIME_OVERRIDE"] = datetime(2026, 6, 29, 10, 0)
        self._add_sort_operation(date(2026, 6, 29), "night")
        self._set_sort_window("night", time(22, 0), time(4, 0))

        responses = [
            self.client.get(path)
            for path in ("/neosektor/ebm", "/neosektor/wbm")
        ]
        template = Path("app/templates/neonodes/neosektor/ballmat.html").read_text()
        css = stylesheet_source()
        layout_start = css.index("/* NeoSektor EBM/WBM mobile normal-flow layout. */")
        layout_end = css.index(
            "body.blueprint-neosektor.neosektor-tunnel-operator-page .tunnel-wrap",
            layout_start,
        )
        mobile_layout = css[layout_start:layout_end]

        for response in responses:
            self.assertEqual(response.status_code, 200)
            self.assertIn(b'class="counts-wrap has-refresh-notice"', response.data)
            self.assertIn(b"Live updates off - outside Ops window", response.data)
            self.assertIn(b"RFD NIGHT 6/29/26", response.data)

        self.assertIn(
            'countsWrap?.classList.toggle("has-refresh-notice", !isActive);',
            template,
        )
        self.assertIn("grid-area: refresh;", mobile_layout)
        self.assertIn(
            "minmax(32px, auto) minmax(66px, 0.15fr) minmax(0, 0.85fr);",
            mobile_layout,
        )

    def test_tunnel_mobile_workspace_assigns_each_panel_a_normal_flow_row(self):
        self._login_approved_user(role="simulator")

        response = self.client.get("/neosektor/tunnel-conductor")
        css = stylesheet_source()

        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            response.data.count(b'class="tunnel-readonly-card tunnel-ballmat-card'),
            6,
        )
        self.assertEqual(
            response.data.count(b'<span class="tunnel-mobile-label">1ST WAVE</span>'),
            2,
        )
        self.assertEqual(
            response.data.count(b'<span class="tunnel-mobile-label">2ND WAVE</span>'),
            2,
        )
        self.assertEqual(
            response.data.count(b'<span class="tunnel-mobile-label">Open Bays</span>'),
            2,
        )
        layout_start = css.index(
            "The desktop workspace is flattened for mobile.  Assign every resulting"
        )
        layout_end = css.index(
            "body.blueprint-neosektor.neosektor-tunnel-operator-page .tunnel-operations-card",
            layout_start,
        )
        mobile_layout = css[layout_start:layout_end]

        self.assertIn(
            '"notice"\n            "waves"\n            "counts"\n            "bays"\n            "operations"\n            "offset";',
            mobile_layout,
        )
        self.assertIn("grid-area: notice;", mobile_layout)
        self.assertIn("grid-area: waves;", mobile_layout)
        self.assertIn("grid-area: counts;", mobile_layout)
        self.assertIn("grid-area: bays;", mobile_layout)
        self.assertNotIn("padding-bottom: calc(76px + env(safe-area-inset-bottom));", mobile_layout)
        self.assertNotIn("position: absolute", mobile_layout)
        self.assertNotIn("transform:", mobile_layout)
        self.assertNotIn("margin-top: -", mobile_layout)

        count_layout_start = css.index(
            "/* Equal normal-flow tracks keep the six editable count cards legible. */"
        )
        count_layout_end = css.index(
            "body.blueprint-neosektor.neosektor-tunnel-operator-page .tunnel-operations-card",
            count_layout_start,
        )
        count_layout = css[count_layout_start:count_layout_end]
        self.assertIn("grid-template-rows: 16px minmax(0, 1fr);", count_layout)
        self.assertIn("grid-auto-flow: row;", count_layout)
        self.assertIn("grid-template-rows: 14px repeat(3, minmax(0, 1fr));", count_layout)
        self.assertIn("grid-template-rows: 11px minmax(28px, 1fr);", count_layout)
        self.assertIn("place-items: center;", count_layout)

    def test_tunnel_mobile_option_row_uses_shared_label_and_control_tracks(self):
        self._login_approved_user(role="simulator")

        response = self.client.get("/neosektor/tunnel-conductor")
        css = stylesheet_source()

        self.assertEqual(response.status_code, 200)
        self.assertIn(b'class="tunnel-mobile-label">West Offset', response.data)
        self.assertIn(b'data-tunnel-setting="first_modifier"', response.data)
        self.assertIn(b'data-tunnel-setting="second_modifier"', response.data)
        self.assertIn(b'data-tunnel-setting="down_timer_minutes"', response.data)
        self.assertIn(b"<span>DOWN TIMER <em>MIN</em></span>", response.data)
        self.assertIn('"modifier-one modifier-two timer";', css)
        self.assertIn("grid-template-rows: 11px minmax(30px, 1fr);", css)
        self.assertIn("grid-area: offset;", css)
        self.assertIn("grid-area: modifier-one;", css)
        self.assertIn("grid-area: modifier-two;", css)
        self.assertIn("grid-area: timer;", css)
        self.assertIn("grid-row: 1;\n        align-self: start;", css)
        self.assertIn("grid-row: 2;\n        align-self: center;", css)
        self.assertIn("vertical-align: baseline;", css)

    def test_neosektor_numeric_inputs_render_no_spinner_class_and_css(self):
        self._login_approved_user(role="simulator")

        tunnel = self.client.get("/neosektor/tunnel-conductor")
        self.client.get("/neosektor/ebm")
        ballmat = self.client.get("/neosektor/ebm")
        css = stylesheet_source()

        self.assertIn(b"neosektor-numeric-input", tunnel.data)
        self.assertIn(b"neosektor-numeric-input", ballmat.data)
        self.assertIn(".neosektor-numeric-input::-webkit-inner-spin-button", css)
        self.assertIn("-moz-appearance: textfield;", css)

    def test_neosektor_edit_scripts_guard_pending_values_from_stale_polling(self):
        tunnel_template = Path(
            "app/templates/neonodes/neosektor/tunnel_conductor.html"
        ).read_text()
        ballmat_template = Path(
            "app/templates/neonodes/neosektor/ballmat.html"
        ).read_text()

        for template in (tunnel_template, ballmat_template):
            self.assertIn("const pendingEdits = new Map();", template)
            self.assertIn("const setEditableValue = (input, value)", template)
            self.assertIn("restoreAfterFailure", template)
            self.assertIn("Restored the latest server value", template)

        self.assertIn("queueOffsetSave", tunnel_template)
        self.assertIn("queueWaveSave", tunnel_template)
        self.assertGreaterEqual(tunnel_template.count("1000);"), 3)
        self.assertIn("flushWaveSave", tunnel_template)
        self.assertIn("flushBallmatSave", tunnel_template)
        self.assertIn("flushOffsetSave", tunnel_template)
        self.assertIn("hasPending(control)", ballmat_template)
        self.assertIn("window.setTimeout(saveSelectedSide, 1000);", ballmat_template)
        self.assertIn("const flushSave = () =>", ballmat_template)

    def test_count_mutations_advance_revision_before_stale_polls_can_apply(self):
        """A pre-mutation poll must not be able to replace its saved count."""
        self._login_approved_user(role="simulator")
        self._add_sort_operation(date.today(), "night")
        self._set_sort_window("night", time(0, 0), time(23, 59, 59))

        ballmat_page = self.client.get("/neosektor/ebm")
        ballmat_revision = re.search(
            rb'data-neosektor-revision="([^"]+)"',
            ballmat_page.data,
        ).group(1).decode()
        ballmat_update = self.client.post(
            "/neosektor/ballmat/update?side=east",
            json={
                "side": "east",
                "waves": {"first": {"count": 1}},
                "open_bays": 0,
                "bay_statuses": {},
            },
        ).get_json()
        ballmat_refresh = self.client.get(
            f"/neosektor/ballmat/state?revision={ballmat_revision}"
        ).get_json()

        tunnel_page = self.client.get("/neosektor/tunnel-conductor")
        tunnel_revision = re.search(
            rb'data-neosektor-revision="([^"]+)"',
            tunnel_page.data,
        ).group(1).decode()
        tunnel_update = self.client.post(
            "/neosektor/tunnel-conductor/ballmat",
            json={
                "side": "east",
                "waves": {"first": {"count": 2}},
                "open_bays": 0,
                "bay_statuses": {},
            },
        ).get_json()
        tunnel_refresh = self.client.get(
            f"/neosektor/tunnel-conductor/state?revision={tunnel_revision}"
        ).get_json()

        self.assertTrue(ballmat_refresh["changed"])
        self.assertNotEqual(ballmat_refresh["revision"], ballmat_revision)
        self.assertEqual(
            ballmat_update["state"]["sides"]["east"]["waves"][0]["count"],
            1,
        )
        self.assertTrue(tunnel_refresh["changed"])
        self.assertNotEqual(tunnel_refresh["revision"], tunnel_revision)
        self.assertEqual(
            tunnel_update["state"]["sides"]["east"]["waves"][0]["count"],
            2,
        )

        for template_path in (
            "app/templates/neonodes/neosektor/ballmat.html",
            "app/templates/neonodes/neosektor/tunnel_conductor.html",
        ):
            source = Path(template_path).read_text()
            with self.subTest(template=template_path):
                self.assertIn("const revisionAtRequest = currentRevision;", source)
                self.assertIn("const mutationEpochAtRequest = mutationEpoch;", source)
                self.assertIn("revisionAtRequest !== currentRevision", source)
                self.assertIn("mutationEpochAtRequest !== mutationEpoch", source)
                self.assertIn("mutationEpoch += 1;", source)
                self.assertIn("applyMutationState(payload, requestSequence);", source)

    def test_bay_slider_ignores_older_mutation_responses(self):
        """An earlier full-side save cannot replace a later bay-state selection."""
        self._login_approved_user(role="simulator")
        self._add_sort_operation(date.today(), "night")
        self._set_sort_window("night", time(0, 0), time(23, 59, 59))

        earlier = self.client.post(
            "/neosektor/ballmat/update?side=east",
            json={
                "side": "east",
                "waves": {},
                "open_bays": 0,
                "bay_statuses": {"Bay 1": "Light"},
            },
        ).get_json()
        later = self.client.post(
            "/neosektor/ballmat/update?side=east",
            json={
                "side": "east",
                "waves": {},
                "open_bays": 0,
                "bay_statuses": {"Bay 1": "Full"},
            },
        ).get_json()
        canonical = self.client.get("/neosektor/ballmat/state").get_json()

        self.assertEqual(earlier["state"]["sides"]["east"]["bays"][0]["status"], "Light")
        self.assertEqual(later["state"]["sides"]["east"]["bays"][0]["status"], "Full")
        self.assertEqual(canonical["state"]["sides"]["east"]["bays"][0]["status"], "Full")

        source = Path("app/templates/neonodes/neosektor/ballmat.html").read_text()
        self.assertIn("let mutationRequestSequence = 0;", source)
        self.assertIn("let latestMutationRequest = 0;", source)
        self.assertIn("const requestSequence = ++mutationRequestSequence;", source)
        self.assertIn("latestMutationRequest = requestSequence;", source)
        self.assertIn("if (requestSequence !== latestMutationRequest)", source)
        self.assertIn("applyMutationState(payload, requestSequence);", source)
        self.assertIn("if (readout && (!control || !hasPending(control)))", source)

    def test_watcher_can_view_tunnel_conductor_read_only(self):
        self._login_approved_user(role="watcher")

        response = self.client.get("/neosektor/tunnel-conductor", follow_redirects=False)

        self.assertEqual(response.status_code, 200)
        denied = self.client.post(
            "/neosektor/tunnel-conductor/wave",
            json={"wave": "first", "delta": 1},
        )
        self.assertEqual(denied.status_code, 403)

    def test_view_only_tunnel_conductor_user_cannot_update_counts(self):
        edit_rule = PermissionRule.query.filter_by(
            permission_key="neosektor.tunnel_conductor.edit"
        ).one()
        edit_rule.minimum_role = "master"
        db.session.commit()
        self._login_approved_user(role="simulator")

        wave_response = self.client.post(
            "/neosektor/tunnel-conductor/wave",
            json={"wave": "first", "delta": 1},
        )
        offset_response = self.client.post(
            "/neosektor/tunnel-conductor/offset",
            json={"west_offset": 4},
        )

        self.assertEqual(wave_response.status_code, 403)
        self.assertEqual(offset_response.status_code, 403)
        self.assertEqual(NeoSektorDriverRouteSetting.query.count(), 0)
        ballmat_response = self.client.post(
            "/neosektor/tunnel-conductor/ballmat",
            json={
                "side": "east",
                "waves": {"first": {"count": 6}},
                "open_bays": 2,
                "bay_statuses": {},
            },
        )

        self.assertEqual(ballmat_response.status_code, 403)
        self.assertEqual(NeoSektorBallmatWaveCount.query.count(), 0)

    def test_tunnel_conductor_wave_delta_updates_left_to_arrive(self):
        self._login_approved_user(role="simulator")

        response = self.client.post(
            "/neosektor/tunnel-conductor/wave",
            json={"wave": "first", "delta": 6},
        )

        self.assertEqual(response.status_code, 200)
        payload = response.get_json()
        self.assertEqual(payload["state"]["waves"][0]["planned"], 6)
        self.assertEqual(
            NeoSektorWaveState.query.filter_by(wave_name="1ST WAVE").one().planned_count,
            6,
        )

    def test_tunnel_conductor_wave_value_sets_left_to_arrive_from_typed_input(self):
        self._login_approved_user(role="simulator")

        response = self.client.post(
            "/neosektor/tunnel-conductor/wave",
            json={"wave": "first", "value": 42},
        )

        self.assertEqual(response.status_code, 200)
        payload = response.get_json()
        self.assertEqual(payload["state"]["waves"][0]["planned"], 42)
        self.assertEqual(
            NeoSektorWaveState.query.filter_by(wave_name="1ST WAVE").one().planned_count,
            42,
        )

    def test_neosektor_settings_points_global_authority_to_system_settings(self):
        self._login_approved_user(role="master")

        response = self.client.get("/neosektor/settings")

        self.assertEqual(response.status_code, 200)
        self.assertIn(
            b'<small>SETTINGS</small>',
            response.data,
        )
        self.assertIn(
            b'href="/motherbrain/system-settings/integrations?origin=neosektor-settings"',
            response.data,
        )
        self.assertIn(
            b"Gateway-wide Google/Neo authority is managed in MotherBrain System Settings",
            response.data,
        )
        self.assertNotIn(b"Google Sheets Compatibility", response.data)
        self.assertNotIn(b'name="action" value="enable"', response.data)

    def test_neosektor_integration_link_allows_motherbrain_authorized_user_and_returns_denied_user(self):
        self._login_approved_user(role="master")

        denied = self.client.get(
            "/motherbrain/system-settings/integrations?origin=neosektor-settings",
            follow_redirects=False,
        )

        self.assertEqual(denied.status_code, 302)
        self.assertEqual(denied.location, "/neosektor/settings")
        returned = self.client.get(denied.location)
        self.assertIn(b"Access denied.", returned.data)

        user = User.query.filter_by(username="sektor_master_user").one()
        membership = GatewayMembership.query.filter_by(
            user_id=user.id,
            gateway_id=self.gateway.id,
        ).one()
        motherbrain = NeoNode.query.filter_by(code="motherbrain").one()
        motherbrain_role = GatewayNodeRole.query.filter_by(
            gateway_membership_id=membership.id,
            node_id=motherbrain.id,
        ).one()
        motherbrain_role.role = "operator"
        motherbrain_role.is_active = True
        db.session.commit()

        authorized = self.client.get(
            "/motherbrain/system-settings/integrations?origin=neosektor-settings"
        )

        self.assertEqual(authorized.status_code, 200)
        self.assertIn(b"Integrations &amp; Migration", authorized.data)
    def test_neosektor_operational_settings_default_when_missing(self):
        self._login_approved_user(role="simulator")

        response = self.client.get("/neosektor/tunnel-conductor/state")

        self.assertEqual(response.status_code, 200)
        settings = response.get_json()["state"]["operational_settings"]
        self.assertEqual(settings["first_modifier"], 45)
        self.assertEqual(settings["second_modifier"], 37)
        self.assertEqual(settings["down_timer_minutes"], 15)
        self.assertEqual(NeoSektorOperationalSetting.query.count(), 1)

    def test_neosektor_operational_settings_save_persists_values(self):
        self._login_approved_user(role="simulator")

        response = self.client.post(
            "/neosektor/tunnel-conductor/settings",
            json={
                "first_modifier": 52,
                "second_modifier": 31,
                "down_timer_minutes": 22,
            },
        )

        self.assertEqual(response.status_code, 200)
        settings = response.get_json()["state"]["operational_settings"]
        self.assertEqual(settings["first_modifier"], 52)
        self.assertEqual(settings["second_modifier"], 31)
        self.assertEqual(settings["down_timer_minutes"], 22)
        saved = NeoSektorOperationalSetting.query.one()
        self.assertEqual(saved.first_wave_unload_modifier, 52)
        self.assertEqual(saved.second_wave_unload_modifier, 31)
        self.assertEqual(saved.all_up_to_down_minutes, 22)

    def test_neosektor_operational_settings_clamp_invalid_values(self):
        self._login_approved_user(role="simulator")

        response = self.client.post(
            "/neosektor/tunnel-conductor/settings",
            json={
                "first_modifier": -10,
                "second_modifier": 5000,
                "down_timer_minutes": 0,
            },
        )

        self.assertEqual(response.status_code, 200)
        settings = response.get_json()["state"]["operational_settings"]
        self.assertEqual(settings["first_modifier"], 0)
        self.assertEqual(settings["second_modifier"], 999)
        self.assertEqual(settings["down_timer_minutes"], 1)

    def test_view_only_tunnel_conductor_user_cannot_update_settings(self):
        edit_rule = PermissionRule.query.filter_by(
            permission_key="neosektor.tunnel_conductor.edit"
        ).one()
        edit_rule.minimum_role = "master"
        db.session.commit()
        self._login_approved_user(role="simulator")

        response = self.client.post(
            "/neosektor/tunnel-conductor/settings",
            json={
                "first_modifier": 12,
                "second_modifier": 13,
                "down_timer_minutes": 14,
            },
        )

        self.assertEqual(response.status_code, 403)
        settings = NeoSektorOperationalSetting.query.one()
        self.assertEqual(settings.first_wave_unload_modifier, 45)
        self.assertEqual(settings.second_wave_unload_modifier, 37)
        self.assertEqual(settings.all_up_to_down_minutes, 15)

    def test_left_to_unload_uses_custom_first_modifier(self):
        self._login_approved_user(role="simulator")
        self.client.post(
            "/neosektor/tunnel-conductor/settings",
            json={
                "first_modifier": 20,
                "second_modifier": 37,
                "down_timer_minutes": 15,
            },
        )
        self.client.post(
            "/neosektor/tunnel-conductor/wave",
            json={"wave": "first", "delta": 10},
        )
        self.client.post(
            "/neosektor/tunnel-conductor/ballmat",
            json={
                "side": "east",
                "waves": {"first": {"count": 3}, "second": {"count": 0}},
                "open_bays": 2,
                "bay_statuses": {},
            },
        )
        response = self.client.post(
            "/neosektor/tunnel-conductor/ballmat",
            json={
                "side": "west",
                "waves": {"first": {"count": 4}, "second": {"count": 0}},
                "open_bays": 1,
                "bay_statuses": {},
            },
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.get_json()["state"]["waves"][0]["left"], 34)

    def test_active_wave_ltu_offsets_modifier_with_opposite_open_ballmat(self):
        # LTA 11 + West waiting 2 + (modifier 45 - East openings 4) = 54.
        self.assertEqual(
            _numeric_wave_left_to_unload(11, 0, 2, 4, 0, 45),
            54,
        )

    def test_active_wave_ltu_offsets_modifier_for_opposite_ballmat_equivalent(self):
        # LTA 11 + East waiting 2 + (modifier 45 - West openings 4) = 54.
        self.assertEqual(
            _numeric_wave_left_to_unload(11, 2, 0, 0, 4, 45),
            54,
        )

    def test_active_wave_ltu_uses_full_modifier_when_both_ballmats_wait(self):
        # The numeric helper now receives raw rows: 6-4=2 and 8-5=3 waiting.
        self.assertEqual(
            _numeric_wave_left_to_unload(11, 6, 8, 4, 5, 45),
            61,
        )

    def test_numeric_wave_ltu_keeps_modifier_less_spare_when_neither_ballmat_waits(self):
        self.assertEqual(
            _numeric_wave_left_to_unload(11, 0, 0, 4, 5, 45),
            47,
        )

    def test_second_wave_uses_custom_second_modifier_after_first_down(self):
        self._login_approved_user(role="simulator")
        self.client.post(
            "/neosektor/tunnel-conductor/settings",
            json={
                "first_modifier": 45,
                "second_modifier": 11,
                "down_timer_minutes": 15,
            },
        )
        self.client.get("/neosektor/live-counts/state")
        first_wave = NeoSektorWaveState.query.filter_by(wave_name="1ST WAVE").one()
        first_wave.all_up_started_at = datetime.utcnow() - timedelta(minutes=16)
        db.session.commit()
        self.client.post(
            "/neosektor/tunnel-conductor/wave",
            json={"wave": "second", "delta": 10},
        )
        self.client.post(
            "/neosektor/tunnel-conductor/ballmat",
            json={
                "side": "east",
                "waves": {"first": {"count": 0}, "second": {"count": 5}},
                "open_bays": 2,
                "bay_statuses": {},
            },
        )
        response = self.client.post(
            "/neosektor/tunnel-conductor/ballmat",
            json={
                "side": "west",
                "waves": {"first": {"count": 0}, "second": {"count": 5}},
                "open_bays": 1,
                "bay_statuses": {},
            },
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.get_json()["state"]["waves"][1]["left"], 28)

    def test_active_second_wave_uses_conditional_opposite_opening_modifier(self):
        self._login_approved_user(role="simulator")
        self.client.post(
            "/neosektor/tunnel-conductor/settings",
            json={
                "first_modifier": 45,
                "second_modifier": 45,
                "down_timer_minutes": 15,
            },
        )
        self.client.get("/neosektor/live-counts")
        first_wave = NeoSektorWaveState.query.filter_by(wave_name="1ST WAVE").one()
        first_wave.all_up_started_at = datetime.utcnow() - timedelta(minutes=16)
        db.session.commit()
        self.client.post(
            "/neosektor/tunnel-conductor/wave",
            json={"wave": "second", "delta": 11},
        )
        self.client.post(
            "/neosektor/tunnel-conductor/ballmat",
            json={
                "side": "east",
                "waves": {"first": {"count": 0}, "second": {"count": 0}},
                "open_bays": 4,
                "bay_statuses": {},
            },
        )
        response = self.client.post(
            "/neosektor/tunnel-conductor/ballmat",
            json={
                "side": "west",
                "waves": {"first": {"count": 0}, "second": {"count": 2}},
                "open_bays": 0,
                "bay_statuses": {},
            },
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.get_json()["state"]["waves"][0]["left"], "DOWN")
        self.assertEqual(response.get_json()["state"]["waves"][1]["left"], 54)

    def test_all_up_to_down_transition_uses_custom_timer_minutes(self):
        self._login_approved_user(role="simulator")
        self.client.post(
            "/neosektor/tunnel-conductor/settings",
            json={
                "first_modifier": 45,
                "second_modifier": 37,
                "down_timer_minutes": 20,
            },
        )
        self.client.get("/neosektor/live-counts/state")
        first_wave = NeoSektorWaveState.query.filter_by(wave_name="1ST WAVE").one()
        first_wave.all_up_started_at = datetime.utcnow() - timedelta(minutes=19)
        db.session.commit()

        early_response = self.client.get("/neosektor/live-counts/state")
        self.assertEqual(early_response.get_json()["state"]["waves"][0]["left"], "ALL UP")

        first_wave.all_up_started_at = datetime.utcnow() - timedelta(minutes=21)
        db.session.commit()
        late_response = self.client.get("/neosektor/live-counts/state")

        self.assertEqual(late_response.get_json()["state"]["waves"][0]["left"], "DOWN")

    def test_first_wave_all_up_when_matching_open_bays_cover_back_rows(self):
        self._login_approved_user(role="simulator")
        self.client.post(
            "/neosektor/tunnel-conductor/ballmat",
            json={
                "side": "east",
                "waves": {"first": {"count": 0}, "second": {"count": 0}},
                "open_bays": 0,
                "bay_statuses": {},
            },
        )
        response = self.client.post(
            "/neosektor/tunnel-conductor/ballmat",
            json={
                "side": "west",
                "waves": {"first": {"count": 3}, "second": {"count": 0}},
                "open_bays": 3,
                "bay_statuses": {},
            },
        )

        first_wave = response.get_json()["state"]["waves"][0]
        self.assertEqual(response.status_code, 200)
        self.assertEqual(first_wave["left_to_arrive"], "ALL IN")
        self.assertEqual(first_wave["left"], "ALL UP")

    def test_second_wave_all_up_when_matching_open_bays_cover_back_rows(self):
        self._login_approved_user(role="simulator")
        self.client.post('/neosektor/tunnel-conductor/wave', json={'wave': 'first', 'value': 0})
        self.client.get("/neosektor/live-counts")
        first_wave = NeoSektorWaveState.query.filter_by(wave_name="1ST WAVE").one()
        first_wave.all_up_started_at = datetime.utcnow() - timedelta(minutes=16)
        db.session.commit()
        self.client.post(
            "/neosektor/tunnel-conductor/ballmat",
            json={
                "side": "east",
                "waves": {"first": {"count": 0}, "second": {"count": 0}},
                "open_bays": 0,
                "bay_statuses": {},
            },
        )
        response = self.client.post(
            "/neosektor/tunnel-conductor/ballmat",
            json={
                "side": "west",
                "waves": {"first": {"count": 0}, "second": {"count": 3}},
                "open_bays": 3,
                "bay_statuses": {},
            },
        )

        second_wave = response.get_json()["state"]["waves"][1]
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.get_json()["state"]["waves"][0]["left"], "DOWN")
        self.assertEqual(second_wave["left_to_arrive"], "ALL IN")
        self.assertEqual(second_wave["left"], "ALL UP")

    def test_tunnel_conductor_can_update_shared_ballmat_counts(self):
        self._login_approved_user(role="simulator")

        east_response = self.client.post(
            "/neosektor/tunnel-conductor/ballmat",
            json={
                "side": "east",
                "waves": {
                    "first": {"count": 4},
                    "second": {"count": 2},
                },
                "open_bays": 3,
                "bay_statuses": {},
            },
        )
        west_response = self.client.post(
            "/neosektor/tunnel-conductor/ballmat",
            json={
                "side": "west",
                "waves": {
                    "first": {"count": 7},
                    "second": {"count": 1},
                },
                "open_bays": 2,
                "bay_statuses": {},
            },
        )

        self.assertEqual(east_response.status_code, 200)
        self.assertEqual(west_response.status_code, 200)
        state = west_response.get_json()["state"]
        self.assertEqual(state["sides"]["east"]["waves"][0]["count"], 4)
        self.assertEqual(state["sides"]["east"]["waves"][1]["count"], 2)
        self.assertEqual(state["sides"]["east"]["open_bays"], 3)
        self.assertEqual(state["sides"]["west"]["waves"][0]["count"], 7)
        self.assertEqual(state["sides"]["west"]["waves"][1]["count"], 1)
        self.assertEqual(state["sides"]["west"]["open_bays"], 2)
        self.assertEqual(
            NeoSektorBallmatWaveCount.query.filter_by(
                side="EAST",
                wave_name="1ST WAVE",
            ).one().count,
            4,
        )
        self.assertEqual(
            NeoSektorOpenBayState.query.filter_by(side="WEST").one().open_count,
            2,
        )

    def test_ebm_and_wbm_updates_propagate_to_tunnel_conductor(self):
        self._login_approved_user(role="simulator")
        self.client.post(
            "/neosektor/ballmat/update?side=east",
            json={
                "side": "east",
                "waves": {
                    "first": {"count": 5, "status": "Light"},
                    "second": {"count": 6, "status": "Moderate"},
                },
                "open_bays": 4,
                "bay_statuses": {},
            },
        )
        self.client.post(
            "/neosektor/ballmat/update?side=west",
            json={
                "side": "west",
                "waves": {
                    "first": {"count": 8, "status": "Moderate"},
                    "second": {"count": 9, "status": "Full"},
                },
                "open_bays": 1,
                "bay_statuses": {},
            },
        )

        response = self.client.get("/neosektor/tunnel-conductor/state")

        self.assertEqual(response.status_code, 200)
        state = response.get_json()["state"]
        self.assertEqual(state["sides"]["east"]["waves"][0]["count"], 5)
        self.assertEqual(state["sides"]["east"]["waves"][1]["count"], 6)
        self.assertEqual(state["sides"]["east"]["open_bays"], 4)
        self.assertEqual(state["sides"]["west"]["waves"][0]["count"], 8)
        self.assertEqual(state["sides"]["west"]["waves"][1]["count"], 9)
        self.assertEqual(state["sides"]["west"]["open_bays"], 1)

    def test_tunnel_conductor_updates_propagate_to_ballmat_live_counts_and_driver_routing(self):
        self._login_approved_user(role="simulator")
        self.client.post(
            "/neosektor/tunnel-conductor/ballmat",
            json={
                "side": "east",
                "waves": {
                    "first": {"count": 11},
                    "second": {"count": 3},
                },
                "open_bays": 0,
                "bay_statuses": {},
            },
        )
        self.client.post(
            "/neosektor/tunnel-conductor/ballmat",
            json={
                "side": "west",
                "waves": {
                    "first": {"count": 6},
                    "second": {"count": 4},
                },
                "open_bays": 2,
                "bay_statuses": {},
            },
        )

        ballmat_state = self.client.get("/neosektor/ballmat/state").get_json()["state"]
        live_counts = self.client.get("/neosektor/live-counts")
        driver_state = self.client.get("/neosektor/driver-routing/state").get_json()["state"]
        ebm_page = self.client.get("/neosektor/ebm")
        wbm_page = self.client.get("/neosektor/wbm")

        self.assertEqual(ballmat_state["sides"]["east"]["waves"][0]["count"], 11)
        self.assertEqual(ballmat_state["sides"]["west"]["waves"][0]["count"], 6)
        self.assertEqual(ballmat_state["waves"][0]["unloaded"], 17)
        self.assertEqual(live_counts.status_code, 200)
        self.assertIn(b">11<", live_counts.data)
        self.assertIn(b">6<", live_counts.data)
        self.assertEqual(driver_state["routing"]["routes"]["first"]["east_count"], 11)
        self.assertEqual(driver_state["routing"]["routes"]["first"]["west_count"], 6)
        self.assertIn(b'value="11"', ebm_page.data)
        self.assertIn(b'value="6"', wbm_page.data)

    def test_tunnel_conductor_no_longer_exposes_ballmat_count_delta_endpoint(self):
        self._login_approved_user(role="simulator")

        response = self.client.post(
            "/neosektor/tunnel-conductor/delta",
            json={"side": "east", "wave": "first", "delta": 1},
        )

        self.assertEqual(response.status_code, 404)
        self.assertEqual(NeoSektorBallmatWaveCount.query.count(), 0)

    def test_neosektor_dashboard_and_header_link_to_real_tunnel_conductor(self):
        self._login_approved_user(role="simulator")

        dashboard = self.client.get("/neosektor")
        tunnel = self.client.get("/neosektor/tunnel-conductor")

        self.assertEqual(dashboard.status_code, 200)
        self.assertIn(b'href="/neosektor/tunnel-conductor"', dashboard.data)
        self.assertEqual(tunnel.status_code, 200)
        self.assertIn(b"neosektor-tunnel-operator-page", tunnel.data)
        self.assertIn(b"data-wave-url=\"/neosektor/tunnel-conductor/wave\"", tunnel.data)
        self.assertIn(b"data-offset-url=\"/neosektor/tunnel-conductor/offset\"", tunnel.data)

    def test_ebm_and_wbm_open_shared_ballmat_operations_screen(self):
        self._login_approved_user(role="operator")

        ebm = self.client.get("/neosektor/ebm")
        wbm = self.client.get("/neosektor/wbm")
        east_compat = self.client.get("/neosektor/ballmat?side=east", follow_redirects=False)
        west_compat = self.client.get("/neosektor/ballmat?side=west", follow_redirects=False)

        self.assertEqual(ebm.status_code, 200)
        self.assertIn(b"Live Counts", ebm.data)
        self.assertIn(b"EBM | EDIT ENABLED", ebm.data)
        self.assertIn(b"data-selected-side=\"east\"", ebm.data)
        self.assertIn(b"East Ballmat", ebm.data)
        self.assertIn(b"West Ballmat", ebm.data)
        self.assertIn(b"data-can-edit=\"true\"", ebm.data)
        self.assertIn(b'action="/logout"', ebm.data)
        self.assertNotIn(b'aria-label="BACK TO NeoSektor MENU"', ebm.data)
        self.assertNotIn(b"motherbrain-header-nav", ebm.data)
        self.assertIn(b"neosektor-ballmat-operator-page", ebm.data)
        self.assertIn(b"neosektor-count-screen-compact", ebm.data)
        self.assertIn(b"data-open-bays", ebm.data)
        self.assertEqual(wbm.status_code, 200)
        self.assertIn(b"WBM | EDIT ENABLED", wbm.data)
        self.assertIn(b"data-selected-side=\"west\"", wbm.data)
        self.assertIn(b"neosektor-count-screen-compact", wbm.data)
        self.assertEqual(east_compat.status_code, 302)
        self.assertEqual(east_compat.location, "/neosektor/ebm")
        self.assertEqual(west_compat.status_code, 302)
        self.assertEqual(west_compat.location, "/neosektor/wbm")

    def test_view_only_ballmat_user_cannot_update_counts(self):
        edit_rule = PermissionRule.query.filter_by(
            permission_key="neosektor.ebm.edit"
        ).one()
        edit_rule.minimum_role = "simulator"
        db.session.commit()
        self._login_approved_user(role="operator")

        response = self.client.post(
            "/neosektor/ballmat/update?side=east",
            json={
                "side": "east",
                "waves": {"first": {"count": 12, "status": "Light"}},
                "open_bays": 2,
                "bay_statuses": {},
            },
        )

        self.assertEqual(response.status_code, 403)
        self.assertEqual(NeoSektorBallmatWaveCount.query.count(), 0)

    def test_ebm_uses_node_access_for_read_only_screen_access(self):
        view_rule = PermissionRule.query.filter_by(
            permission_key="neosektor.ebm.view"
        ).one()
        edit_rule = PermissionRule.query.filter_by(
            permission_key="neosektor.ebm.edit"
        ).one()
        view_rule.minimum_role = "simulator"
        edit_rule.minimum_role = "simulator"
        db.session.commit()
        self._login_approved_user(role="operator")

        response = self.client.get("/neosektor/ebm", follow_redirects=False)

        self.assertEqual(response.status_code, 200)

    def test_wbm_view_only_user_sees_disabled_controls_and_cannot_update(self):
        edit_rule = PermissionRule.query.filter_by(
            permission_key="neosektor.wbm.edit"
        ).one()
        edit_rule.minimum_role = "simulator"
        db.session.commit()
        self._login_approved_user(role="operator")

        page = self.client.get("/neosektor/wbm")
        update = self.client.post(
            "/neosektor/ballmat/update?side=west",
            json={
                "side": "west",
                "waves": {"first": {"count": 5, "status": "Light"}},
                "open_bays": 1,
                "bay_statuses": {},
            },
        )

        self.assertEqual(page.status_code, 200)
        self.assertIn(b"data-can-edit=\"false\"", page.data)
        self.assertIn(b"VIEW ONLY", page.data)
        self.assertEqual(update.status_code, 403)
        # A read-only page and rejected write must not create default rows.
        self.assertEqual(NeoSektorBallmatWaveCount.query.count(), 0)
        self.assertEqual(
            sum(row.count for row in NeoSektorBallmatWaveCount.query.all()),
            0,
        )

    def test_edit_authorized_user_updates_selected_side_only(self):
        self._login_approved_user(role="operator")
        self.client.get("/neosektor/ebm")

        response = self.client.post(
            "/neosektor/ballmat/update?side=east",
            json={
                "side": "east",
                "waves": {
                    "first": {"count": 12, "status": "Light"},
                    "second": {"count": 4, "status": "Moderate"},
                },
                "open_bays": 3,
                "bay_statuses": {"Bay 1": "Full", "Bay 2": "Light"},
            },
        )

        self.assertEqual(response.status_code, 200)
        payload = response.get_json()
        self.assertTrue(payload["ok"])
        east_state = payload["state"]["sides"]["east"]
        west_state = payload["state"]["sides"]["west"]
        self.assertEqual(east_state["total_count"], 16)
        self.assertEqual(east_state["open_bays"], 3)
        self.assertEqual(west_state["total_count"], 0)
        self.assertEqual(
            NeoSektorBallmatWaveCount.query.filter_by(
                side="EAST",
                wave_name="1ST WAVE",
            ).one().count,
            12,
        )
        self.assertEqual(
            NeoSektorOpenBayState.query.filter_by(side="EAST").one().open_count,
            3,
        )
        self.assertEqual(
            NeoSektorBayStatus.query.filter_by(bay_name="Bay 1").one().status,
            "Full",
        )
        self.assertEqual(
            NeoSektorWaveState.query.filter_by(wave_name="1ST WAVE").one().unloaded_count,
            12,
        )
        self.assertEqual(NeoSektorSortState.query.one().unloaded_total, 16)

    def test_edit_authorized_user_cannot_update_unselected_side(self):
        self._login_approved_user(role="operator")
        self.client.get("/neosektor/ebm")

        response = self.client.post(
            "/neosektor/ballmat/update?side=east",
            json={
                "side": "west",
                "waves": {"first": {"count": 99, "status": "Full"}},
                "open_bays": 1,
                "bay_statuses": {},
            },
        )

        self.assertEqual(response.status_code, 403)
        self.assertEqual(
            sum(row.count for row in NeoSektorBallmatWaveCount.query.all()),
            0,
        )

    def test_ballmat_update_counts_clamp_at_zero(self):
        self._login_approved_user(role="operator")
        self.client.get("/neosektor/ebm")

        response = self.client.post(
            "/neosektor/ballmat/update?side=east",
            json={
                "side": "east",
                "waves": {
                    "first": {"count": -4, "status": "Light"},
                    "second": {"count": 0, "status": "Empty"},
                },
                "open_bays": -1,
                "bay_statuses": {},
            },
        )

        self.assertEqual(response.status_code, 200)
        payload = response.get_json()
        east_state = payload["state"]["sides"]["east"]
        self.assertEqual(east_state["waves"][0]["count"], 0)
        self.assertEqual(east_state["open_bays"], 0)

    def test_ballmat_main_counts_and_open_bays_clamp_to_99(self):
        self._login_approved_user(role="operator")
        self.client.get("/neosektor/ebm")

        response = self.client.post(
            "/neosektor/ballmat/update?side=east",
            json={
                "side": "east",
                "waves": {
                    "first": {"count": 250, "status": "Light"},
                    "second": {"count": 125, "status": "Moderate"},
                },
                "open_bays": 150,
                "bay_statuses": {},
            },
        )

        self.assertEqual(response.status_code, 200)
        east_state = response.get_json()["state"]["sides"]["east"]
        self.assertEqual(east_state["waves"][0]["count"], 99)
        self.assertEqual(east_state["waves"][1]["count"], 99)
        self.assertEqual(east_state["open_bays"], 99)

    def test_tunnel_left_to_arrive_clamps_to_999_and_offset_to_20(self):
        self._login_approved_user(role="simulator")

        wave_response = self.client.post(
            "/neosektor/tunnel-conductor/wave",
            json={"wave": "first", "delta": 1500},
        )
        offset_response = self.client.post(
            "/neosektor/tunnel-conductor/offset",
            json={"west_offset": 99},
        )

        self.assertEqual(wave_response.status_code, 200)
        self.assertEqual(wave_response.get_json()["state"]["waves"][0]["planned"], 999)
        self.assertEqual(offset_response.status_code, 200)
        self.assertEqual(offset_response.get_json()["state"]["routing"]["west_offset"], 20)

    def test_left_to_unload_matches_standalone_open_bay_modifier_math(self):
        self._login_approved_user(role="simulator")
        self.client.post(
            "/neosektor/tunnel-conductor/wave",
            json={"wave": "first", "delta": 10},
        )
        self.client.post(
            "/neosektor/tunnel-conductor/ballmat",
            json={
                "side": "east",
                "waves": {"first": {"count": 3}, "second": {"count": 0}},
                "open_bays": 2,
                "bay_statuses": {},
            },
        )
        response = self.client.post(
            "/neosektor/tunnel-conductor/ballmat",
            json={
                "side": "west",
                "waves": {"first": {"count": 4}, "second": {"count": 0}},
                "open_bays": 1,
                "bay_statuses": {},
            },
        )

        self.assertEqual(response.status_code, 200)
        first_wave = response.get_json()["state"]["waves"][0]
        self.assertEqual(first_wave["left"], 59)

    def test_all_up_transitions_to_down_after_15_minutes(self):
        # Initialization is an explicit write, never a read-only page side effect.
        NeoSektorOperationalStateBundle.load(self.gateway).ballmat_state_payload()
        db.session.commit()
        self._login_approved_user(role="watcher")
        page_response = self.client.get("/neosektor/live-counts")
        self.assertEqual(page_response.status_code, 200)
        initial_response = self.client.get("/neosektor/live-counts/state")
        self.assertEqual(initial_response.status_code, 200)
        self.assertEqual(initial_response.get_json()["state"]["waves"][0]["left"], "ALL UP")

        first_wave = NeoSektorWaveState.query.filter_by(wave_name="1ST WAVE").one()
        first_wave.all_up_started_at = datetime.utcnow() - timedelta(minutes=16)
        db.session.commit()

        response = self.client.get("/neosektor/live-counts/state")

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.get_json()["state"]["waves"][0]["left"], "DOWN")

    def test_second_wave_waits_on_first_wave_all_up_timer(self):
        self._login_approved_user(role="simulator")
        self.client.get("/neosektor/live-counts/state")
        self.client.post(
            "/neosektor/tunnel-conductor/wave",
            json={"wave": "second", "delta": 5},
        )

        response = self.client.get("/neosektor/live-counts/state")

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.get_json()["state"]["waves"][1]["left"], "PENDING")

    def test_open_bays_offset_only_the_matching_ballmat_back_row(self):
        self._login_approved_user(role="simulator")
        self.client.post(
            "/neosektor/tunnel-conductor/ballmat",
            json={
                "side": "east",
                "waves": {"first": {"count": 5}, "second": {"count": 0}},
                "open_bays": 0,
                "bay_statuses": {},
            },
        )
        response = self.client.post(
            "/neosektor/tunnel-conductor/ballmat",
            json={
                "side": "west",
                "waves": {"first": {"count": 0}, "second": {"count": 0}},
                "open_bays": 5,
                "bay_statuses": {},
            },
        )

        first_wave = response.get_json()["state"]["waves"][0]
        self.assertEqual(first_wave["left_to_arrive"], "ALL IN")
        self.assertEqual(first_wave["left"], 45)
        east_row = NeoSektorBallmatWaveCount.query.filter_by(
            side="EAST", wave_name="1ST WAVE"
        ).one()
        self.assertEqual(east_row.count, 5)

    def test_second_wave_timer_starts_only_after_first_wave_is_down(self):
        self._login_approved_user(role="simulator")
        self.client.post(
            "/neosektor/tunnel-conductor/wave",
            json={"wave": "first", "delta": 1},
        )
        self.client.get("/neosektor/live-counts/state")
        second_wave = NeoSektorWaveState.query.filter_by(wave_name="2ND WAVE").one()
        self.assertIsNone(second_wave.all_up_started_at)

        self.client.post(
            "/neosektor/tunnel-conductor/wave",
            json={"wave": "first", "delta": -1},
        )
        first_wave = NeoSektorWaveState.query.filter_by(wave_name="1ST WAVE").one()
        first_wave.all_up_started_at = datetime.utcnow() - timedelta(minutes=16)
        db.session.commit()

        page_response = self.client.get("/neosektor/live-counts")
        response = self.client.get("/neosektor/live-counts/state")

        self.assertEqual(page_response.status_code, 200)
        self.assertEqual(response.get_json()["state"]["waves"][0]["left"], "DOWN")
        self.assertEqual(response.get_json()["state"]["waves"][1]["left"], "ALL UP")
        db.session.refresh(second_wave)
        self.assertIsNone(second_wave.all_up_started_at)
        self.assertEqual(self.client.post('/neosektor/tunnel-conductor/wave',
            json={'wave': 'first', 'value': 0}).status_code, 200)
        db.session.refresh(second_wave)
        self.assertIsNotNone(second_wave.all_up_started_at)

    def test_second_wave_uses_open_bays_and_modifier_after_first_wave_down(self):
        self._login_approved_user(role="simulator")
        self.client.post('/neosektor/tunnel-conductor/wave', json={'wave': 'first', 'value': 0})
        self.client.get("/neosektor/live-counts")
        first_wave = NeoSektorWaveState.query.filter_by(wave_name="1ST WAVE").one()
        first_wave.all_up_started_at = datetime.utcnow() - timedelta(minutes=16)
        db.session.commit()
        self.client.post(
            "/neosektor/tunnel-conductor/wave",
            json={"wave": "second", "delta": 10},
        )
        self.client.post(
            "/neosektor/tunnel-conductor/ballmat",
            json={
                "side": "east",
                "waves": {"first": {"count": 0}, "second": {"count": 5}},
                "open_bays": 2,
                "bay_statuses": {},
            },
        )
        response = self.client.post(
            "/neosektor/tunnel-conductor/ballmat",
            json={
                "side": "west",
                "waves": {"first": {"count": 0}, "second": {"count": 5}},
                "open_bays": 1,
                "bay_statuses": {},
            },
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.get_json()["state"]["waves"][0]["left"], "DOWN")
        self.assertEqual(response.get_json()["state"]["waves"][1]["left"], 54)

    def test_live_json_endpoint_returns_updated_ballmat_state(self):
        self._login_approved_user(role="operator")
        self.client.post(
            "/neosektor/ballmat/update?side=west",
            json={
                "side": "west",
                "waves": {
                    "first": {"count": 7, "status": "Light"},
                    "second": {"count": 8, "status": "Moderate"},
                },
                "open_bays": 2,
                "bay_statuses": {"Bay 4": "Full"},
            },
        )

        response = self.client.get("/neosektor/ballmat/state")

        self.assertEqual(response.status_code, 200)
        payload = response.get_json()
        self.assertTrue(payload["ok"])
        self.assertEqual(payload["state"]["sides"]["west"]["total_count"], 15)
        self.assertEqual(payload["state"]["sides"]["west"]["open_bays"], 2)
        self.assertEqual(payload["state"]["waves"][0]["unloaded"], 7)

    def test_live_counts_loads_default_database_backed_state(self):
        self._login_approved_user(role="watcher")

        response = self.client.get("/neosektor/live-counts")

        self.assertEqual(response.status_code, 200)
        self.assertIn(b"Live Counts", response.data)
        self.assertIn(b"data-live-counts", response.data)
        self.assertIn(b"ALL IN", response.data)
        self.assertIn(b"ALL UP", response.data)
        self.assertEqual(response.data.count(b'class="is-word"'), 4)
        self.assertIn(b"Left to Unload", response.data)
        self.assertIn(b"1ST WAVE", response.data)
        self.assertIn(b"2ND WAVE", response.data)
        self.assertIn(b"East Ballmat", response.data)
        self.assertIn(b"West Ballmat", response.data)
        self.assertIn(b"East Bays", response.data)
        self.assertIn(b"West Bays", response.data)
        self.assertIn(b"Empty", response.data)
        self.assertIn(b'action="/logout"', response.data)
        self.assertIn(b'data-state-url="/neosektor/live-counts/state"', response.data)
        self.assertNotIn(b"Operations Menu", response.data)
        self.assertNotIn(b"view-bay-dashboard", response.data)
        self.assertNotIn(b"header-link-static", response.data)
        self.assertNotIn(b"SCREEN LOGIC WILL BE COPIED", response.data)
        # Initial display uses the same sparse defaults as read-only live state.
        for model in (NeoSektorSortState, NeoSektorWaveState, NeoSektorBallmatCount,
                      NeoSektorBallmatWaveCount, NeoSektorOpenBayState,
                      NeoSektorBayStatus, NeoSektorDriverRouteSetting):
            self.assertEqual(model.query.count(), 0)

    def test_changed_routing_state_reuses_loaded_sort_without_changing_payload(self):
        from app.services import neosektor_live_counts as service

        self._login_approved_user(role="simulator")
        self._add_sort_operation(date.today(), "night")
        self._set_sort_window("night", time(0), time(23, 59, 59))
        self.app.config["CURRENT_GATEWAY_LOCAL_DATETIME_OVERRIDE"] = datetime.combine(
            date.today(), time(23)
        )
        self.assertEqual(self.client.get("/neosektor/live-counts").status_code, 200)

        # Establish mutation-owned state explicitly; the page GET no longer seeds it.
        service.NeoSektorOperationalStateBundle.load(self.gateway, include_routing=True)

        for index, row in enumerate(NeoSektorBallmatWaveCount.query.all(), start=1):
            row.count = index + 2
            row.status = "Moderate"
        for index, row in enumerate(NeoSektorOpenBayState.query.all(), start=1):
            row.open_count = index
        for row in NeoSektorBayStatus.query.all():
            row.status = "Full"
        for row in NeoSektorWaveState.query.all():
            row.planned_count = 13
            row.unloaded_count = 8
            row.all_up_started_at = datetime(2026, 9, 1, 12, 34, 56, 123456)
            row.status = "Moderate"
        for row in NeoSektorBallmatCount.query.all():
            row.spotter_mode = 2
            row.right_first = 1
            row.right_second = 2
            row.right_open = 1
        for row in NeoSektorDriverRouteSetting.query.all():
            if row.route_name == service.DRIVER_ROUTE_FIRST_WAVE_OVERRIDE_NAME:
                row.route_value = "east"
            elif row.route_name == service.DRIVER_ROUTE_WEST_OFFSET_NAME:
                row.route_value = "4"
        db.session.commit()
        self.assertEqual(self.client.get("/neosektor/live-counts/state").status_code, 200)

        def separate_child_reads(sort_state_id, *, include_routing=False):
            rows = {
                kind: service._rows_for_sort_state(model, sort_state_id)
                for kind, model in (
                    ("wave", NeoSektorBallmatWaveCount),
                    ("open", NeoSektorOpenBayState),
                    ("bay", NeoSektorBayStatus),
                    ("timer", NeoSektorWaveState),
                    ("ballmat", NeoSektorBallmatCount),
                )
            }
            rows["route"] = service._rows_for_sort_state(NeoSektorDriverRouteSetting, sort_state_id) if include_routing else []
            return rows

        def prior_child_reads(sort_state_id, *, include_routing=False):
            # Actual starting-main query shape: three count collections in one
            # UNION, then separate wave, spotter and (when requested) route reads.
            from types import SimpleNamespace
            from sqlalchemy import literal, select, union_all
            rows = {key: [] for key in ("wave", "open", "bay", "timer", "ballmat", "route")}
            if sort_state_id is None:
                return rows
            wave, opened, bay = NeoSektorBallmatWaveCount, NeoSektorOpenBayState, NeoSektorBayStatus
            query = union_all(
                select(literal("wave"), wave.side, wave.wave_name, wave.count, wave.status).where(wave.sort_state_id == sort_state_id),
                select(literal("open"), opened.side, literal(""), opened.open_count, literal("Empty")).where(opened.sort_state_id == sort_state_id),
                select(literal("bay"), bay.side, bay.bay_name, literal(0), bay.status).where(bay.sort_state_id == sort_state_id),
            )
            for kind, side, name, count, status in db.session.execute(query):
                rows[kind].append(SimpleNamespace(side=side, wave_name=name, bay_name=name, count=count, open_count=count, status=status))
            rows["timer"] = service._rows_for_sort_state(NeoSektorWaveState, sort_state_id)
            rows["ballmat"] = service._rows_for_sort_state(NeoSektorBallmatCount, sort_state_id)
            rows["route"] = service._rows_for_sort_state(NeoSektorDriverRouteSetting, sort_state_id) if include_routing else []
            return rows

        def separate_sort_read(loader):
            def load(gateway, sort_date, sort_name, *, include_routing=False):
                persisted = service._existing_sort_state(gateway, sort_date, sort_name)
                rows = loader(getattr(persisted, "id", None), include_routing=include_routing)
                rows["sort"] = [persisted] if persisted is not None else []
                return rows
            return load

        paths = (
            ("/neosektor/live-counts/state", 9),
            ("/neosektor/driver-routing/state", 9),
            ("/neosektor/tunnel-conductor/state", 9),
            ("/neosektor/ballmat/state?side=east", 9),
            ("/neosektor/ballmat/state?side=west", 9),
        )
        for path, select_budget in paths:
            with self.subTest(path=path):
                url = path + ("&" if "?" in path else "?") + "revision=stale"
                with patch.object(service, "_read_only_state_rows", separate_sort_read(prior_child_reads)):
                    legacy, legacy_sql, _, _ = self._capture_get_metrics(url)
                with patch.object(service, "_read_only_state_rows", separate_sort_read(separate_child_reads)):
                    separate, separate_sql, _, _ = self._capture_get_metrics(url)
                with patch.object(service, "_read_only_state_rows", separate_sort_read(service._read_only_count_rows)):
                    old_sort, old_sort_sql, _, _ = self._capture_get_metrics(url)
                # Reproduce the prior independent revision/bundle settings reads.
                with patch.object(service, "request_cached", side_effect=lambda namespace, key, resolve: resolve()):
                    old_settings, old_settings_sql, _, _ = self._capture_get_metrics(url)
                response, sql, commits, _ = self._capture_get_metrics(url)
                self.assertEqual(response.status_code, 200)
                self.assertTrue(response.get_json()["changed"])
                self.assertEqual(response.get_json(), legacy.get_json())
                self.assertEqual(response.get_json(), separate.get_json())
                self.assertEqual(response.get_json(), old_settings.get_json())
                self.assertEqual(response.get_json(), old_sort.get_json())
                self.assertIn("ballmat_routing", response.get_json()["state"])
                # WITH introduces a read-only CTE, still one SELECT round trip.
                reads = [s for s in sql if s.startswith(("select", "with"))]
                self._assert_read_budget(reads, select_budget)
                self._assert_read_budget(old_settings_sql, select_budget + 1)
                self._assert_read_budget(old_sort_sql, select_budget + 1)
                self.assertEqual(sum(s.startswith("with sektor_read_sort as") for s in reads), 1)
                self.assertEqual(sum("from neosektor_operational_settings " in s for s in old_settings_sql), 2)
                self.assertEqual(sum("from neosektor_operational_settings " in s for s in reads), 1)
                self.assertEqual(len(reads) + 6, sum(
                    s.startswith(("select", "with")) for s in separate_sql
                ))
                self.assertEqual(len(reads) + 4, sum(
                    s.startswith(("select", "with")) for s in legacy_sql
                ))
                self.assertEqual(sum(s.startswith(
                    "select neosektor_sort_states.id as"
                ) for s in reads), 0)
                self.assertFalse(any(s.startswith(("insert", "update", "delete")) for s in sql))
                self.assertEqual(commits, 0)

    def test_batched_child_reads_preserve_sparse_defaults_and_sort_scope(self):
        from app.services import neosektor_live_counts as service

        states = [service.get_or_create_sort_state(
            self.gateway, date.today() + timedelta(days=offset), "night"
        ) for offset in (0, 1)]
        for state, value in zip(states, (3, 99)):
            db.session.add_all([
                NeoSektorBallmatWaveCount(sort_state_id=state.id, side="EAST",
                                         wave_name="1ST WAVE", count=value, status="Light"),
                NeoSektorOpenBayState(sort_state_id=state.id, side="WEST", open_count=value),
                NeoSektorBayStatus(sort_state_id=state.id, side="EAST", bay_name="Bay 1",
                                  status="Full"),
                NeoSektorWaveState(sort_state_id=state.id, wave_name="1ST WAVE",
                                   planned_count=value, unloaded_count=2, status="Light",
                                   all_up_started_at=datetime(2026, 9, 1, 12, 34, 56, 123456)),
                NeoSektorBallmatCount(sort_state_id=state.id, side="WEST", count=value,
                                      spotter_mode=2, right_first=1, right_second=2, right_open=3),
                NeoSektorDriverRouteSetting(sort_state_id=state.id,
                                             route_name=service.DRIVER_ROUTE_FIRST_WAVE_OVERRIDE_NAME,
                                             route_value="east"),
            ])
        db.session.commit()
        for state_id in (states[0].id, states[1].id, None):
            with self.subTest(sort_state_id=state_id):
                batch = service._read_only_count_rows(state_id, include_routing=True)
                for key, model, convert in (
                    ("wave", NeoSektorBallmatWaveCount, service._read_only_wave_counts),
                    ("open", NeoSektorOpenBayState, service._read_only_open_bays),
                    ("bay", NeoSektorBayStatus, service._read_only_bay_statuses),
                    ("timer", NeoSektorWaveState, service._read_only_waves),
                    ("ballmat", NeoSektorBallmatCount, service._read_only_ballmats),
                    ("route", NeoSektorDriverRouteSetting, service._driver_routes_from_rows),
                ):
                    separate = service._rows_for_sort_state(model, state_id)
                    self.assertEqual(convert(batch[key]), convert(separate))
                    self.assertEqual(len(batch[key]), int(state_id is not None))
        from sqlalchemy.dialects import postgresql
        state_id = states[0].id
        for routing in (False, True):
            with patch.object(db.session, "execute", wraps=db.session.execute) as execute:
                batch = service._read_only_count_rows(state_id, include_routing=routing)
            self.assertEqual(execute.call_count, 1)
            sql = str(execute.call_args.args[0].compile(dialect=postgresql.dialect()))
            self.assertEqual("FROM neosektor_driver_route_settings" in sql, routing)
            self.assertIn("CAST(NULL AS TIMESTAMP WITHOUT TIME ZONE)", sql)
            self.assertIn("CAST(NULL AS INTEGER)", sql)
            self.assertEqual(len(batch["route"]), int(routing))
        self.assertFalse(db.session.new)
        self.assertFalse(db.session.dirty)

    def test_established_neosektor_gets_do_not_commit_or_repeat_access_queries(self):
        self._login_approved_user(role="simulator")
        paths = (
            "/neosektor/live-counts",
            "/neosektor/ebm",
            "/neosektor/wbm",
            "/neosektor/tunnel-conductor",
            "/neosektor/driver-routing",
            "/neosektor/discharge",
        )
        for path in paths:
            self.assertEqual(self.client.get(path).status_code, 200)

        for path in paths:
            with self.subTest(path=path):
                response, statements, commits, query_keys = self._capture_get_metrics(
                    path
                )
                writes = [
                    row
                    for row in statements
                    if row.startswith(("insert", "update", "delete"))
                ]

                self.assertEqual(response.status_code, 200)
                self.assertEqual(writes, [])
                self.assertEqual(commits, 0)
                access_query_keys = [
                    key
                    for key in query_keys
                    if any(
                        table_name in key[0]
                        for table_name in (
                            "gateway_memberships",
                            "portal_app_accesses",
                            "gateway_node_roles",
                        )
                    )
                ]
                self.assertEqual(len(access_query_keys), len(set(access_query_keys)))

    def test_neosektor_cold_get_is_read_only_and_first_write_initializes(self):
        NeoSektorOperationalSetting.query.delete()
        db.session.commit()
        self._login_approved_user(role="simulator")
        # Provision shared app access separately; operational state stays cold.
        self.client.get("/neosektor")
        db.session.commit()

        with (
            patch(
                "app.services.neosektor_live_counts._neosektor_integration_mode",
                return_value="neo_only",
            ),
            patch(
                "app.services.neosektor_live_refresh._mode_from_settings",
                return_value="neo_only",
            ),
        ):
            response, statements, commits, _query_keys = self._capture_get_metrics(
                "/neosektor/tunnel-conductor"
            )
        writes = [
            row
            for row in statements
            if row.startswith(("insert", "update", "delete"))
        ]

        self.assertEqual(response.status_code, 200)
        self.assertEqual(writes, [])
        self.assertEqual(commits, 0)
        for model in (NeoSektorOperationalSetting, NeoSektorSortState, NeoSektorWaveState,
                      NeoSektorBallmatWaveCount, NeoSektorBallmatCount, NeoSektorOpenBayState,
                      NeoSektorBayStatus, NeoSektorDriverRouteSetting):
            self.assertEqual(model.query.count(), 0, model.__name__)

        # Initialization still belongs to the explicit, authorized write path.
        with patch("app.services.neosektor_live_counts._neosektor_integration_mode", return_value="neo_only"), \
             patch("app.services.neosektor_live_refresh._mode_from_settings", return_value="neo_only"):
            saved = self.client.post("/neosektor/tunnel-conductor/wave", json={"wave": "first", "delta": 1})
        self.assertEqual(saved.status_code, 200)
        self.assertEqual(NeoSektorOperationalSetting.query.count(), 1)
        self.assertEqual(NeoSektorSortState.query.count(), 1)
        self.assertEqual(NeoSektorWaveState.query.count(), 2)
        self.assertEqual(NeoSektorBallmatWaveCount.query.count(), 4)
        self.assertEqual(NeoSektorBallmatCount.query.count(), 2)
        self.assertEqual(NeoSektorOpenBayState.query.count(), 2)
        self.assertEqual(NeoSektorBayStatus.query.count(), 5)
        # Five route/override settings plus five per-bay priority switches.
        self.assertEqual(NeoSektorDriverRouteSetting.query.count(), 10)

        with (
            patch(
                "app.services.neosektor_live_counts._neosektor_integration_mode",
                return_value="neo_only",
            ),
            patch(
                "app.services.neosektor_live_refresh._mode_from_settings",
                return_value="neo_only",
            ),
        ):
            warmed, warmed_statements, warmed_commits, _query_keys = (
                self._capture_get_metrics("/neosektor/tunnel-conductor")
            )
        self.assertEqual(warmed.status_code, 200)
        self.assertFalse(
            any(
                row.startswith(("insert", "update", "delete"))
                for row in warmed_statements
            )
        )
        self.assertEqual(warmed_commits, 0)

    def test_established_neosektor_get_commits_access_initialization_once(self):
        from app.services.neosektor_live_counts import ballmat_state_payload

        ballmat_state_payload(self.gateway)
        db.session.commit()
        self._login_approved_user(role="watcher")

        first, _statements, first_commits, _query_keys = self._capture_get_metrics(
            "/neosektor/live-counts"
        )
        second, second_statements, second_commits, _query_keys = (
            self._capture_get_metrics("/neosektor/live-counts")
        )

        self.assertEqual(first.status_code, 200)
        self.assertEqual(first_commits, 1)
        self.assertEqual(
            PortalAppAccess.query.filter_by(app_code="neogateway").count(),
            1,
        )
        self.assertGreater(GatewayNodeRole.query.count(), 0)
        self.assertEqual(second.status_code, 200)
        self.assertEqual(second_commits, 0)
        self.assertFalse(
            any(
                row.startswith(("insert", "update", "delete"))
                for row in second_statements
            )
        )

    def test_live_counts_state_endpoint_is_available_to_watcher(self):
        self._login_approved_user(role="watcher")

        response = self.client.get("/neosektor/live-counts/state")

        self.assertEqual(response.status_code, 200)
        payload = response.get_json()
        self.assertTrue(payload["ok"])
        self.assertIn("waves", payload["state"])
        self.assertIn("sides", payload["state"])
        self.assertEqual(payload["state"]["sides"]["east"]["bays"][0]["bay_name"], "Bay 1")
        self.assertIn("refresh", payload["state"])

    def test_direct_lightweight_state_request_does_not_seed_access_rows(self):
        self._login_approved_user(role="watcher")
        original_grants = PortalAppAccess.query.count(), GatewayNodeRole.query.count()
        statements = {"writes": 0, "commits": 0}

        def track_statement(_conn, _cursor, statement, _params, _context, _many):
            if statement.lstrip().split(None, 1)[0].upper() in {
                "INSERT",
                "UPDATE",
                "DELETE",
            }:
                statements["writes"] += 1

        def track_commit(_session):
            statements["commits"] += 1

        engine = db.engine
        event.listen(engine, "before_cursor_execute", track_statement)
        event.listen(Session, "after_commit", track_commit)
        try:
            response = self.client.get("/neosektor/live-counts/state")
        finally:
            event.remove(engine, "before_cursor_execute", track_statement)
            event.remove(Session, "after_commit", track_commit)

        self.assertEqual(response.status_code, 200)
        self.assertEqual(statements["writes"], 0)
        self.assertEqual(statements["commits"], 0)
        self.assertEqual((PortalAppAccess.query.count(), GatewayNodeRole.query.count()), original_grants)

    def test_read_only_polls_skip_unused_edit_permission_and_preserve_view_gate(self):
        from app.neonodes.neosektor import routes

        self._login_approved_user(role="operator")
        self._add_sort_operation(date.today(), "night")
        self._set_sort_window("night", time(0), time(23, 59, 59))
        self.app.config["CURRENT_GATEWAY_LOCAL_DATETIME_OVERRIDE"] = datetime.combine(date.today(), time(23))
        self.client.get("/neosektor/live-counts")
        original_access = routes._neosektor_access
        for path, view, edit in (
            ("/neosektor/tunnel-conductor/state", routes.TUNNEL_CONDUCTOR_VIEW_PERMISSION, routes.TUNNEL_CONDUCTOR_EDIT_PERMISSION),
            ("/neosektor/ballmat/state?side=east", routes.EBM_VIEW_PERMISSION, routes.EBM_EDIT_PERMISSION),
            ("/neosektor/ballmat/state?side=west", routes.WBM_VIEW_PERMISSION, routes.WBM_EDIT_PERMISSION),
        ):
            with self.subTest(path=path):
                revision = self.client.get(path).get_json()["revision"]
                for suffix in ("", ("&" if "?" in path else "?") + "revision=" + revision):
                    url = path + suffix
                    with patch.object(routes, "_neosektor_access", side_effect=lambda permission, edit_permission=None: original_access(permission, edit)):
                        before, old_sql, _, _ = self._capture_get_metrics(url)
                    with patch.object(routes, "user_can", wraps=routes.user_can) as permissions:
                        after, sql, commits, _ = self._capture_get_metrics(url)
                    self.assertEqual(after.status_code, 200)
                    self.assertEqual(after.get_json(), before.get_json())
                    permissions.assert_any_call(view)
                    self.assertNotIn(edit, [call.args[0] for call in permissions.call_args_list])
                    self.assertEqual(sum(s.startswith(("select", "with")) for s in old_sql),
                                     sum(s.startswith(("select", "with")) for s in sql) + 1)
                    self.assertEqual(commits, 0)
                    self.assertFalse(any(s.startswith(("insert", "update", "delete")) for s in sql))
                with patch.object(routes, "user_can", return_value=False):
                    denied = self.client.get(path)
                self.assertEqual(denied.status_code, 403)
                self.assertEqual(denied.get_json(), {"ok": False, "error": "Access denied."})

    def test_unchanged_polls_reuse_operation_candidates_without_changing_revision(self):
        from app.services.request_cache import MISSING

        self._login_approved_user(role="simulator")
        self._add_sort_operation(date.today(), "night")
        self._set_sort_window("night", time(0), time(23, 59, 59))
        self.app.config["CURRENT_GATEWAY_LOCAL_DATETIME_OVERRIDE"] = datetime.combine(
            date.today(), time(23)
        )
        self.client.get("/neosektor/live-counts")
        for path, budget in (
            ("/neosektor/live-counts/state", 7),
            ("/neosektor/driver-routing/state", 7),
            ("/neosektor/tunnel-conductor/state", 7),
            ("/neosektor/ballmat/state?side=east", 7),
            ("/neosektor/ballmat/state?side=west", 7),
        ):
            with self.subTest(path=path):
                initial = self.client.get(path).get_json()
                url = path + ("&" if "?" in path else "?") + "revision=" + initial["revision"]
                with patch("app.services.operation_lifecycle.get_request_cached", return_value=MISSING):
                    separate, separate_sql, _, _ = self._capture_get_metrics(url)
                response, sql, commits, _ = self._capture_get_metrics(url)
                self.assertEqual(response.status_code, 200)
                self.assertEqual(response.get_json(), separate.get_json())
                self.assertFalse(response.get_json()["changed"])
                self.assertTrue(response.get_json()["refresh"]["auto_refresh_enabled"])
                self.assertNotIn("state", response.get_json())
                self._assert_read_budget(sql, budget)
                self._assert_read_budget(separate_sql, budget + 1)
                self.assertEqual(sum(s.startswith("select sort_date_operations.id as") for s in sql), 1)
                self.assertFalse(any(s.startswith("select neosektor_wave_states.wave_name") for s in sql))
                self.assertFalse(any(s.startswith(("insert", "update", "delete")) for s in sql))
                self.assertEqual(commits, 0)

    def test_combined_timer_query_keeps_legacy_revision_for_sparse_rows_and_expiry(self):
        from sqlalchemy import select
        from app.services import neosektor_live_refresh as revision
        from app.services.neosektor_live_counts import NeoSektorOperationalStateBundle

        bundle = NeoSektorOperationalStateBundle.load(self.gateway, include_routing=True)
        settings = bundle.operational_settings
        settings.all_up_to_down_minutes = 20
        started = datetime(2026, 9, 8, 12)
        bundle.waves[0].all_up_started_at = started
        bundle.waves[1].all_up_started_at = None
        db.session.commit()
        # Compare the full hash against the original aggregate + separate timer
        # query contract, not just against a new-format revision from this code.
        for sparse in (False, True):
            if sparse:
                NeoSektorWaveState.query.filter_by(sort_state_id=bundle.sort_state.id).delete()
                db.session.commit()
            for scope in (revision.COUNT_STATE_SCOPE, revision.ROUTING_STATE_SCOPE):
                sources = [
                    ("ballmats", NeoSektorBallmatCount),
                    ("waves", NeoSektorWaveState),
                    ("wave_counts", NeoSektorBallmatWaveCount),
                    ("open_bays", NeoSektorOpenBayState),
                    ("bay_statuses", NeoSektorBayStatus),
                ]
                if scope == revision.ROUTING_STATE_SCOPE:
                    sources.append(("driver_routes", NeoSektorDriverRouteSetting))
                queries = [revision._aggregate_query(name, model,
                    model.sort_state_id == bundle.sort_state.id) for name, model in sources]
                queries.append(revision._aggregate_query("sort_state", NeoSektorSortState,
                    NeoSektorSortState.id == bundle.sort_state.id))
                if scope == revision.ROUTING_STATE_SCOPE:
                    queries.append(revision._aggregate_query("first_wave_arrivals", SortDateMission,
                        SortDateMission.sort_date_operation_id == -1,
                        SortDateMission.mission_type == "arrival",
                        SortDateMission.wave.in_(("1", "1st Wave")),
                        SortDateMission.actual_block_in_datetime_utc.isnot(None)))
                    queries.append(revision._aggregate_query("second_wave_arrivals", SortDateMission,
                        SortDateMission.sort_date_operation_id == -1,
                        SortDateMission.mission_type == "arrival",
                        SortDateMission.wave.in_(("2", "2nd Wave")),
                        SortDateMission.actual_block_in_datetime_utc.isnot(None)))
                aggregates = sorted([db.session.execute(q).one() for q in queries], key=lambda row: row.source)
                timers = db.session.execute(select(NeoSektorWaveState.wave_name,
                    NeoSektorWaveState.all_up_started_at).where(
                    NeoSektorWaveState.sort_state_id == bundle.sort_state.id)).all()
                for elapsed in (timedelta(minutes=20) - timedelta(microseconds=1),
                                timedelta(minutes=20), timedelta(minutes=21)):
                    with self.subTest(sparse=sparse, scope=scope, elapsed=elapsed):
                        now = started + elapsed
                        expected = revision._digest({
                            "ltu_formula": "active-wave-spare-openings-v3",
                            "gateway_id": self.gateway.id, "scope": scope,
                            "sort_date": date.today().isoformat(), "sort_name": "night",
                            "mode": "neo_only", "google_values": None,
                            "settings": revision._settings_revision_values(settings),
                            "timer_phases": revision._timer_phase_tokens(timers, settings, now),
                            "inputs": [revision._aggregate_values(row) for row in aggregates],
                        })
                        self.assertEqual(revision.neosektor_state_revision(
                            self.gateway, scope, now_utc=now), expected)

    def test_unchanged_poll_becomes_changed_when_all_up_timer_expires(self):
        from app.services.neosektor_live_counts import NeoSektorOperationalStateBundle

        self._login_approved_user(role="simulator")
        self._add_sort_operation(date.today(), "night")
        self._set_sort_window("night", time(0), time(23, 59, 59))
        self.app.config["CURRENT_GATEWAY_LOCAL_DATETIME_OVERRIDE"] = datetime.combine(date.today(), time(23))
        self.client.get("/neosektor/live-counts")
        NeoSektorOperationalStateBundle.load(self.gateway, include_routing=True)
        started = datetime(2026, 9, 8, 12)
        NeoSektorWaveState.query.filter_by(wave_name="1ST WAVE").one().all_up_started_at = started
        NeoSektorOperationalSetting.query.one().all_up_to_down_minutes = 20
        db.session.commit()
        with patch("app.services.neosektor_live_refresh._naive_utc") as revision_clock, patch(
            "app.services.neosektor_live_counts.datetime", wraps=datetime
        ) as state_clock:
            revision_clock.return_value = started + timedelta(minutes=19)
            state_clock.utcnow.return_value = revision_clock.return_value
            initial = self.client.get("/neosektor/live-counts/state").get_json()
            self.assertEqual(initial["state"]["waves"][0]["left"], "ALL UP")
            url = "/neosektor/live-counts/state?revision=" + initial["revision"]
            self.assertFalse(self.client.get(url).get_json()["changed"])
            revision_clock.return_value = started + timedelta(minutes=21)
            state_clock.utcnow.return_value = revision_clock.return_value
            response, sql, commits, _ = self._capture_get_metrics(url)
            self.assertTrue(response.get_json()["changed"])
            self.assertNotEqual(response.get_json()["revision"], initial["revision"])
            self.assertEqual(response.get_json()["state"]["waves"][0]["left"], "DOWN")
            self.assertFalse(any(s.startswith(("insert", "update", "delete")) for s in sql))
            self.assertEqual(commits, 0)

    def test_reused_operation_candidates_keep_legacy_id_and_refresh_code_scopes(self):
        from app.services import gateway_matrix, operation_lifecycle
        from app.services.request_cache import MISSING

        self._login_approved_user(role="simulator")
        operation = self._add_sort_operation(date.today(), "night")
        operation.gateway_code = "LEGACY"
        operation.gateway_id = self.gateway.id
        operation.generated_by_user_id = User.query.first().id
        db.session.commit()
        now = datetime.combine(date.today(), time(23))
        with self.app.test_request_context("/neosektor/live-counts/state"), patch.object(
            gateway_matrix, "current_request_is_lightweight_live_state", return_value=True
        ):
            # Refresh remains code-scoped; lifecycle must still see ID-matched
            # legacy operations even when refresh's selected list is empty.
            self.assertEqual(gateway_matrix.current_operations_for_gateway(self.gateway, now=now), [])
            cached = operation_lifecycle.current_existing_operational_sort_operations(self.gateway, now=now)
            with patch.object(operation_lifecycle, "get_request_cached", return_value=MISSING), patch.object(
                operation_lifecycle, "request_cached", side_effect=lambda _ns, _key, resolve: resolve()
            ):
                separate = operation_lifecycle.current_existing_operational_sort_operations(self.gateway, now=now)
            self.assertEqual([row.id for row in cached], [operation.id])
            self.assertEqual([row.id for row in cached], [row.id for row in separate])

    def test_live_state_revisions_short_circuit_all_neosektor_screens(self):
        self._login_approved_user(role="simulator")
        self._add_sort_operation(date.today(), "night")
        self._set_sort_window("night", time(0, 0), time(23, 59, 59))
        screens = (
            (
                "/neosektor/live-counts",
                "/neosektor/live-counts/state",
                "app.neonodes.neosektor.routes.driver_routing_state_payload",
            ),
            (
                "/neosektor/ebm",
                "/neosektor/ballmat/state?side=east",
                "app.neonodes.neosektor.routes.ballmat_operator_state_payload",
            ),
            (
                "/neosektor/tunnel-conductor",
                "/neosektor/tunnel-conductor/state",
                "app.neonodes.neosektor.routes.driver_routing_state_payload",
            ),
            (
                "/neosektor/driver-routing",
                "/neosektor/driver-routing/state",
                "app.neonodes.neosektor.routes.driver_routing_state_payload",
            ),
            (
                "/neosektor/discharge",
                "/neosektor/discharge/state",
                "app.neonodes.neosektor.routes.discharge_state_payload",
            ),
        )
        revisions = {}
        for page_url, _state_url, _builder in screens:
            page = self.client.get(page_url)
            match = re.search(
                rb'data-neosektor-revision="([^"]+)"',
                page.data,
            )
            self.assertEqual(page.status_code, 200)
            self.assertIsNotNone(match)
            revision_source = (
                b"revisionAtRequest"
                if page_url in {"/neosektor/ebm", "/neosektor/tunnel-conductor"}
                else b"currentRevision"
            )
            self.assertIn(
                b"stateUrl, revision: " + revision_source + b",",
                page.data,
            )
            revisions[page_url] = match.group(1).decode()

        statements = {"selects": 0, "writes": 0, "commits": 0}

        def track_statement(_conn, _cursor, statement, _params, _context, _many):
            kind = statement.lstrip().split(None, 1)[0].upper()
            if kind in {"SELECT", "WITH"}:
                statements["selects"] += 1
            elif kind in {"INSERT", "UPDATE", "DELETE"}:
                statements["writes"] += 1

        def track_commit(_session):
            statements["commits"] += 1

        engine = db.engine
        event.listen(engine, "before_cursor_execute", track_statement)
        event.listen(Session, "after_commit", track_commit)
        try:
            for page_url, state_url, builder in screens:
                with self.subTest(state_url=state_url):
                    statements.update(selects=0, writes=0, commits=0)
                    separator = "&" if "?" in state_url else "?"
                    with patch(builder, side_effect=AssertionError("full state built")):
                        response = self.client.get(
                            f"{state_url}{separator}revision={revisions[page_url]}"
                        )

                    payload = response.get_json()
                    self.assertEqual(response.status_code, 200)
                    self.assertTrue(payload["ok"])
                    self.assertFalse(payload["changed"])
                    self.assertEqual(payload["revision"], revisions[page_url])
                    self.assertNotIn("state", payload)
                    self.assertLessEqual(statements["selects"], 15)
                    self.assertEqual(statements["writes"], 0)
                    self.assertEqual(statements["commits"], 0)
                    self.assertLess(len(response.data), 1000)
        finally:
            event.remove(engine, "before_cursor_execute", track_statement)
            event.remove(Session, "after_commit", track_commit)

    def test_live_state_revision_invalidates_for_settings_and_counts(self):
        self._login_approved_user(role="simulator")
        self._add_sort_operation(date.today(), "night")
        self._set_sort_window("night", time(0, 0), time(23, 59, 59))
        page = self.client.get("/neosektor/live-counts")
        revision = re.search(
            rb'data-neosektor-revision="([^"]+)"',
            page.data,
        ).group(1).decode()

        settings = NeoSektorOperationalSetting.query.one()
        settings.first_wave_unload_modifier += 1
        db.session.commit()
        settings_response = self.client.get(
            f"/neosektor/live-counts/state?revision={revision}"
        ).get_json()

        self.assertTrue(settings_response["changed"])
        self.assertNotEqual(settings_response["revision"], revision)
        self.assertIn("state", settings_response)

        count_revision = settings_response["revision"]
        update = self.client.post(
            "/neosektor/ballmat/update?side=east",
            json={
                "side": "east",
                "waves": {"first": {"count": 4}},
                "open_bays": 1,
                "bay_statuses": {"Bay 1": "Light"},
            },
        )
        count_response = self.client.get(
            f"/neosektor/live-counts/state?revision={count_revision}"
        ).get_json()

        self.assertEqual(update.status_code, 200)
        self.assertTrue(count_response["changed"])
        self.assertNotEqual(count_response["revision"], count_revision)
        self.assertEqual(
            count_response["state"]["sides"]["east"]["waves"][0]["count"],
            4,
        )

    def test_discharge_workflow_change_invalidates_live_revision(self):
        self._login_approved_user(role="operator")
        operation = self._add_sort_operation(date.today(), "night")
        self._set_sort_window("night", time(0, 0), time(23, 59, 59))
        page = self.client.get("/neosektor/discharge")
        revision = re.search(
            rb'data-neosektor-revision="([^"]+)"',
            page.data,
        ).group(1).decode()

        request_record = self._add_uld_request("D13", a2_count=2)
        request_record.sort_date_operation_id = operation.id
        db.session.commit()
        response = self.client.get(
            f"/neosektor/discharge/state?revision={revision}"
        )
        payload = response.get_json()

        self.assertEqual(response.status_code, 200)
        self.assertTrue(payload["changed"])
        self.assertNotEqual(payload["revision"], revision)
        self.assertEqual(payload["state"]["requests"][0]["id"], request_record.id)

    def test_neosektor_refresh_pauses_outside_operation_window(self):
        self._login_approved_user(role="watcher")
        self.app.config["CURRENT_GATEWAY_LOCAL_DATETIME_OVERRIDE"] = datetime(2026, 6, 29, 10, 0)
        operation = self._add_sort_operation(date(2026, 6, 29), "night")
        self._set_sort_window("night", time(22, 0), time(4, 0))

        response = self.client.get("/neosektor/live-counts")
        state_response = self.client.get("/neosektor/live-counts/state")

        self.assertEqual(response.status_code, 200)
        self.assertIn(b'data-refresh-active="false"', response.data)
        self.assertIn(b"neosektor-refresh-paused", response.data)
        self.assertIn(b"Live updates off - outside Ops window", response.data)
        self.assertIn(b"RFD NIGHT 6/29/26", response.data)
        self.assertIn(b"22:00-04:00", response.data)
        self.assertIn(b"window.NeoLiveUpdates.create", response.data)
        self.assertIn(b"intervalMs: 5000", response.data)
        self.assertIn(b"setRefreshStatus(initialRefreshStatus)", response.data)

        payload = state_response.get_json()
        self.assertFalse(payload["state"]["refresh"]["auto_refresh_enabled"])
        self.assertEqual(payload["state"]["refresh"]["operation_id"], operation.id)
        self.assertIsNone(payload["state"]["refresh"]["next_check_seconds"])
        self.assertNotIn(b"window.setInterval(refreshState", response.data)
        self.assertNotIn(b"resumeTimer", response.data)

    def test_neosektor_live_views_use_the_shared_operation_refresh_banner(self):
        self._login_approved_user(role="simulator")
        self.app.config["CURRENT_GATEWAY_LOCAL_DATETIME_OVERRIDE"] = datetime(2026, 6, 29, 10, 0)
        self._add_sort_operation(date(2026, 6, 29), "night")
        self._set_sort_window("night", time(22, 0), time(4, 0))

        for path in (
            "/neosektor/live-counts",
            "/neosektor/tunnel-conductor",
            "/neosektor/ebm",
            "/neosektor/wbm",
            "/neosektor/discharge",
        ):
            with self.subTest(path=path):
                response = self.client.get(path)

                self.assertEqual(response.status_code, 200)
                self.assertIn(b"operation-refresh-banner", response.data)
                self.assertIn(b"neosektor-refresh-paused", response.data)
                self.assertIn(b"data-operation-refresh-banner", response.data)
                self.assertIn(b"data-neosektor-refresh-paused", response.data)

        stylesheet = stylesheet_source()
        self.assertIn(".operation-refresh-banner {", stylesheet)
        self.assertIn("border: 1px solid rgba(var(--node-rgb), 0.42);", stylesheet)
        self.assertNotIn(".blueprint-neosektor .neosektor-refresh-paused {", stylesheet)

    def test_driver_routing_waits_for_the_next_canonical_ops_window_without_a_banner(self):
        self._login_approved_user(role="watcher")
        self.app.config["CURRENT_GATEWAY_LOCAL_DATETIME_OVERRIDE"] = datetime(2026, 6, 29, 10, 0)
        operation = self._add_sort_operation(date(2026, 6, 29), "night")
        self._set_sort_window("night", time(22, 0), time(4, 0))
        save_gateway_matrix(self.gateway, {("monday", "night")})

        page = self.client.get("/neosektor/driver-routing")
        state_response = self.client.get("/neosektor/driver-routing/state")
        payload = state_response.get_json()

        self.assertEqual(page.status_code, 200)
        self.assertNotIn(b"operation-refresh-banner", page.data)
        self.assertIn(b"next_check_seconds", page.data)
        self.assertIn(b"continuousWhileVisible: true", page.data)
        self.assertFalse(payload["state"]["refresh"]["auto_refresh_enabled"])
        self.assertEqual(payload["state"]["refresh"]["operation_id"], operation.id)
        self.assertEqual(payload["state"]["refresh"]["next_check_seconds"], 12 * 60 * 60)
        self.assertEqual(
            payload["state"]["refresh"]["next_window_start_local"],
            "2026-06-29T22:00:00",
        )

    def test_passive_routing_wakes_only_within_explicit_sort_and_ops_hours(self):
        from app.services.neosektor_live_counts import driver_routing_refresh_status
        from tests.test_neorain_sort_refresh import configure_sort_window
        day = date(2026, 6, 29)
        self._add_sort_operation(day, "night")
        night, _ = configure_sort_window(self.gateway, day)
        save_gateway_matrix(self.gateway, {("monday", "night")})
        for local, active, wake in (
            (datetime(2026, 6, 29, 18), False, 3 * 3600),
            (datetime(2026, 6, 29, 21), True, None),
            (datetime(2026, 6, 30, 4, 59), True, None),
            (datetime(2026, 6, 30, 5), False, 6 * 86400 + 16 * 3600),
        ):
            status = driver_routing_refresh_status(self.gateway, now=local)
            self.assertEqual((status["auto_refresh_enabled"], status["next_check_seconds"]), (active, wake))
        night.sort_window_end_local = None
        db.session.commit()
        closed = driver_routing_refresh_status(self.gateway, now=datetime(2026, 6, 29, 22))
        self.assertFalse(closed["auto_refresh_enabled"])
        self.assertEqual(closed["poll_windows"], [])

    def test_live_counts_and_discharge_use_the_tunnel_refresh_banner_standard(self):
        self._login_approved_user(role="simulator")
        self.app.config["CURRENT_GATEWAY_LOCAL_DATETIME_OVERRIDE"] = datetime(2026, 6, 29, 10, 0)
        self._add_sort_operation(date(2026, 6, 29), "night")
        self._set_sort_window("night", time(22, 0), time(4, 0))

        for path in ("/neosektor/live-counts", "/neosektor/discharge"):
            with self.subTest(path=path):
                response = self.client.get(path)

                self.assertEqual(response.status_code, 200)
                self.assertIn(b"data-operation-refresh-banner", response.data)
                self.assertIn(
                    b"operation-refresh-banner--neosektor-tunnel-standard",
                    response.data,
                )
                self.assertNotIn(b"<div class=\"neosektor-refresh-paused\"", response.data)

        templates_root = Path("app/templates/neonodes/neosektor")
        for template_name in ("live_counts.html", "discharge.html"):
            template = (templates_root / template_name).read_text(encoding="utf-8")
            self.assertIn('operation_refresh_variant = "operation-refresh-banner--neosektor-tunnel-standard"', template)
            self.assertIn('include "neonodes/_operation_refresh_banner.html"', template)

        stylesheet = stylesheet_source()
        self.assertIn(".operation-refresh-banner--neosektor-tunnel-standard {", stylesheet)
        self.assertIn("padding: 5px 8px;", stylesheet)
        self.assertIn("font-size: 0.58rem;", stylesheet)
        self.assertNotIn("neosektor-live-counts-grid > .neosektor-refresh-paused", stylesheet)
        self.assertNotIn("neosektor-discharge-wrap > .neosektor-refresh-paused", stylesheet)

    def test_neosektor_auto_refresh_is_limited_to_live_operation_pages(self):
        self._login_approved_user(role="simulator")
        self.app.config["CURRENT_GATEWAY_LOCAL_DATETIME_OVERRIDE"] = datetime(2026, 6, 30, 1, 0)
        self._add_sort_operation(date(2026, 6, 29), "night")
        self._set_sort_window("night", time(22, 0), time(4, 0))

        refresh_pages = (
            "/neosektor/live-counts",
            "/neosektor/tunnel-conductor",
            "/neosektor/ebm",
            "/neosektor/wbm",
            "/neosektor/driver-routing",
            "/neosektor/discharge",
        )
        for path in refresh_pages:
            with self.subTest(path=path):
                response = self.client.get(path)
                self.assertEqual(response.status_code, 200)
                self.assertIn(b'data-refresh-active="true"', response.data)
                self.assertIn(b"window.NeoLiveUpdates.create", response.data)
                self.assertIn(b"intervalMs: 5000", response.data)
                self.assertNotIn(b"window.setInterval(refreshState", response.data)

        dashboard_response = self.client.get("/neosektor")
        self.assertEqual(dashboard_response.status_code, 200)
        self.assertNotIn(b"data-state-url=", dashboard_response.data)
        self.assertNotIn(b"window.NeoLiveUpdates.create", dashboard_response.data)

    def test_operational_state_and_revision_keep_chicago_night_across_utc_midnight(self):
        from app.services import neosektor_live_counts as counts
        from app.services import neosektor_live_refresh as revision

        self._login_approved_user(role="simulator")
        prior = date(2026, 9, 8)
        host_date = date(2026, 9, 9)
        self._add_sort_operation(prior, "night")
        self._set_sort_window("night", time(22), time(4))
        for sort_date, count in ((prior, 7), (host_date, 99)):
            counts.apply_standalone_compat_values(self.gateway, {"B2": count}, sort_date=sort_date)
        db.session.commit()
        # UTC/server is September 9 at both instants: Chicago is first September
        # 8 at 22:00, then September 9 at 02:00 with September 8's night active.
        with patch.object(counts, "date", wraps=date) as server_date, patch.object(
            revision, "date", wraps=date, create=True
        ) as revision_server_date:
            server_date.today.return_value = host_date
            revision_server_date.today.return_value = host_date
            for hour in (3, 7):
                self.app.config["CURRENT_GATEWAY_LOCAL_DATETIME_OVERRIDE"] = datetime(
                    2026, 9, 9, hour, tzinfo=timezone.utc
                )
                expected = revision.neosektor_state_revision(
                    self.gateway, revision.ROUTING_STATE_SCOPE, sort_date=prior
                )
                for path in ("/neosektor/live-counts/state", "/neosektor/driver-routing/state",
                             "/neosektor/tunnel-conductor/state", "/neosektor/ballmat/state?side=east",
                             "/neosektor/ballmat/state?side=west"):
                    with self.subTest(utc_hour=hour, path=path):
                        response, sql, commits, _ = self._capture_get_metrics(path)
                        self.assertEqual(response.status_code, 200)
                        payload = response.get_json()
                        self.assertEqual(payload["state"]["summary"]["sort_date"], prior.isoformat())
                        self.assertEqual(payload["state"]["sides"]["east"]["waves"][0]["count"], 7)
                        self.assertEqual(payload["revision"], expected)
                        poll = path + ("&" if "?" in path else "?") + "revision=" + expected
                        self.assertFalse(self.client.get(poll).get_json()["changed"])
                        self.assertFalse(any(s.startswith(("insert", "update", "delete")) for s in sql))
                        self.assertEqual(commits, 0)
                self.assertEqual(counts.canonical_neosektor_compat_values(self.gateway)["B2"], 7)
            saved = self.client.post("/neosektor/tunnel-conductor/wave", json={"wave": "first", "delta": 1})
            self.assertEqual(saved.status_code, 200)
            self.assertEqual(saved.get_json()["state"]["summary"]["sort_date"], prior.isoformat())
            self.assertEqual(counts.canonical_neosektor_compat_values(self.gateway, sort_date=prior)["D2"], 1)
            self.assertEqual(counts.canonical_neosektor_compat_values(self.gateway, sort_date=host_date)["D2"], 0)

    def test_operational_date_fallback_explicit_dates_and_compat_writes(self):
        from app.services import neosektor_live_counts as counts

        prior = date(2026, 9, 8)
        self.app.config["CURRENT_GATEWAY_LOCAL_DATETIME_OVERRIDE"] = datetime(
            2026, 9, 9, 3, tzinfo=timezone.utc
        )
        self.assertEqual(counts.current_neosektor_sort_date(self.gateway), prior)
        self._add_sort_operation(prior, "night")
        self._set_sort_window("night", time(22), time(4))
        self.app.config["CURRENT_GATEWAY_LOCAL_DATETIME_OVERRIDE"] = datetime(
            2026, 9, 9, 7, tzinfo=timezone.utc
        )
        self.assertEqual(counts.current_neosektor_sort_date(self.gateway), prior)
        self.assertEqual(counts.current_neosektor_sort_date(self.gateway, "twilight"), prior + timedelta(days=1))
        counts.apply_standalone_compat_values(self.gateway, {"B2": 8})
        counts.apply_standalone_compat_values(self.gateway, {"B2": 91}, sort_date=prior + timedelta(days=1))
        db.session.commit()
        self.assertEqual(counts.canonical_neosektor_compat_values(self.gateway)["B2"], 8)
        self.assertEqual(counts.canonical_neosektor_compat_values(
            self.gateway, sort_date=prior + timedelta(days=1))["B2"], 91)
        self.app.config["CURRENT_GATEWAY_LOCAL_DATETIME_OVERRIDE"] = datetime(
            2026, 9, 9, 10, tzinfo=timezone.utc
        )
        self.assertEqual(counts.current_neosektor_sort_date(self.gateway), prior + timedelta(days=1))

    def test_neosektor_refresh_active_for_midnight_crossing_operation_window(self):
        self._login_approved_user(role="watcher")
        self.app.config["CURRENT_GATEWAY_LOCAL_DATETIME_OVERRIDE"] = datetime(2026, 6, 30, 1, 0)
        operation = self._add_sort_operation(date(2026, 6, 29), "night")
        self._set_sort_window("night", time(22, 0), time(4, 0))

        response = self.client.get("/neosektor/live-counts/state")

        self.assertEqual(response.status_code, 200)
        refresh = response.get_json()["state"]["refresh"]
        self.assertTrue(refresh["auto_refresh_enabled"])
        self.assertEqual(refresh["operation_id"], operation.id)
        self.assertEqual(refresh["window_start_local"], "22:00")
        self.assertEqual(refresh["window_end_local"], "04:00")
        self.assertEqual(refresh["reason"], "active")

    def test_mobile_live_counts_wave_cards_match_the_ballmat_two_card_structure(self):
        self._login_approved_user(role="watcher")

        response = self.client.get("/neosektor/live-counts")
        css = stylesheet_source()
        layout_start = css.index(
            "body.blueprint-neosektor.neosektor-live-counts-page .neosektor-live-counts-grid {\n"
            "        grid-template-rows: minmax(78px, 0.26fr) minmax(0, 1.74fr);"
        )
        layout_end = css.index(
            "body.blueprint-neosektor.neosektor-live-counts-page .neosektor-live-ballmat-row .ops-column",
            layout_start,
        )
        mobile_wave_layout = css[layout_start:layout_end]

        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            response.data.count(b'class="wave-metric-label">Left to Arrive'),
            2,
        )
        self.assertEqual(
            response.data.count(b'class="wave-metric-label">Left to Unload'),
            2,
        )
        self.assertIn("grid-template-columns: repeat(2, minmax(0, 1fr));", mobile_wave_layout)
        self.assertIn("grid-template-rows: 18px minmax(0, 1fr);", mobile_wave_layout)
        self.assertIn("grid-template-rows: auto auto;", mobile_wave_layout)
        self.assertIn("place-content: center;", mobile_wave_layout)
        self.assertIn("justify-items: center;", mobile_wave_layout)
        self.assertIn("font-size: 0.54rem;", mobile_wave_layout)
        self.assertIn("font-size: clamp(0.9rem, 4.65vw, 1.2rem);", mobile_wave_layout)
        self.assertNotIn("position: absolute", mobile_wave_layout)
        self.assertNotIn("transform:", mobile_wave_layout)
        self.assertNotIn("margin-top: -", mobile_wave_layout)

    def test_discharge_auto_refresh_uses_operation_window(self):
        self._login_approved_user(role="operator")
        self.app.config["CURRENT_GATEWAY_LOCAL_DATETIME_OVERRIDE"] = datetime(2026, 6, 30, 1, 0)
        operation = self._add_sort_operation(date(2026, 6, 29), "night")
        self._set_sort_window("night", time(22, 0), time(4, 0))

        response = self.client.get("/neosektor/discharge")
        state_response = self.client.get("/neosektor/discharge/state")

        self.assertEqual(response.status_code, 200)
        self.assertIn(b'data-state-url="/neosektor/discharge/state"', response.data)
        self.assertIn(b'data-refresh-active="true"', response.data)
        self.assertIn(b"window.NeoLiveUpdates.create", response.data)
        self.assertIn(b"intervalMs: 5000", response.data)
        refresh = state_response.get_json()["state"]["refresh"]
        self.assertTrue(refresh["auto_refresh_enabled"])
        self.assertEqual(refresh["operation_id"], operation.id)

    def test_neosektor_dashboard_does_not_auto_refresh(self):
        self._login_approved_user(role="operator")

        response = self.client.get("/neosektor")

        self.assertEqual(response.status_code, 200)
        self.assertNotIn(b"data-state-url=", response.data)
        self.assertNotIn(b"window.NeoLiveUpdates.create", response.data)

    def test_live_counts_css_keeps_bay_status_cards_readable(self):
        css = stylesheet_source()
        wave_metric_block = css.split(
            ".blueprint-neosektor .neosektor-live-wave-row .wave-metrics div {",
            1,
        )[1].split("}", 1)[0]
        live_label_block = css.split(
            ".blueprint-neosektor .neosektor-live-ballmat-row .counter-card > span,",
            1,
        )[1].split("}", 1)[0]
        ballmat_column_block = css.split(
            ".blueprint-neosektor .neosektor-live-ballmat-row .ops-column {\n"
            "    display: grid;",
            1,
        )[1].split("}", 1)[0]
        ballmat_card_block = css.split(
            ".blueprint-neosektor .neosektor-live-ballmat-row .counter-card {",
            1,
        )[1].split("}", 1)[0]
        ballmat_count_block = css.split(
            ".blueprint-neosektor .neosektor-live-ballmat-row .readonly-count {",
            1,
        )[1].split("}", 1)[0]
        column_bays_block = css.split(
            ".blueprint-neosektor .neosektor-live-column-bays {",
            1,
        )[1].split("}", 1)[0]
        bay_card_block = css.split(
            ".blueprint-neosektor .neosektor-live-column-bays .bay-card {\n"
            "    box-sizing: border-box;",
            1,
        )[1].split("}", 1)[0]
        bay_status_block = css.split(
            ".blueprint-neosektor .neosektor-live-column-bays .bay-card strong {",
            1,
        )[1].split("}", 1)[0]

        self.assertIn("--neosektor-live-board-width: 590px;", css)
        self.assertIn("width: min(100%, var(--neosektor-live-board-width));", css)
        self.assertIn("grid-template-rows: auto minmax(0, 1fr);", css)
        self.assertIn("min-height: calc(100svh - 84px);", css)
        self.assertIn(
            ".blueprint-neosektor .neosektor-live-wave-row .wave-metrics strong",
            css,
        )
        self.assertIn("grid-template-columns: repeat(2, minmax(0, 1fr));", css)
        self.assertNotIn("neosektor-live-bay-row", css)
        self.assertIn("grid-template-rows: auto repeat(3, minmax(56px, auto)) minmax(0, 1fr);", ballmat_column_block)
        self.assertIn("min-height: 58px;", ballmat_card_block)
        self.assertIn("line-height: 0.9;", ballmat_count_block)
        self.assertIn("display: flex;", wave_metric_block)
        self.assertIn("flex-direction: row;", wave_metric_block)
        self.assertIn("align-items: center;", wave_metric_block)
        self.assertIn("justify-content: space-between;", wave_metric_block)
        self.assertIn("width: 100%;", bay_card_block)
        self.assertIn("overflow: hidden;", bay_card_block)
        self.assertIn("align-content: start;", column_bays_block)
        self.assertIn("width: 100%;", column_bays_block)
        self.assertIn("color: var(--neo-silver);", live_label_block)
        self.assertIn("width: 100%;", ballmat_count_block)
        self.assertIn("text-align: center;", ballmat_count_block)
        self.assertIn("white-space: nowrap;", bay_status_block)
        self.assertIn("overflow-wrap: normal;", bay_status_block)
        self.assertIn("font-size: clamp(0.72rem, 1.8vw, 0.96rem);", bay_status_block)
        self.assertNotIn("overflow-wrap: anywhere;", bay_status_block)
        self.assertIn("text-transform: none;", bay_status_block)

    def test_neosektor_mobile_viewport_layout_hooks_cover_all_operation_screens(self):
        self._login_approved_user(role="simulator")

        responses = {
            "dashboard": self.client.get("/neosektor"),
            "live": self.client.get("/neosektor/live-counts"),
            "ebm": self.client.get("/neosektor/ebm"),
            "wbm": self.client.get("/neosektor/wbm"),
            "tunnel": self.client.get("/neosektor/tunnel-conductor"),
        }
        css = stylesheet_source()

        for response in responses.values():
            self.assertEqual(response.status_code, 200)

        self.assertIn(b"sektor-command-grid", responses["dashboard"].data)
        self.assertIn(b"id=\"neosektor-live-title\">Live Counts</h1>", responses["live"].data)
        self.assertIn(b"data-live-bay=\"Bay 1\"", responses["live"].data)
        self.assertIn(b"data-live-bay=\"Bay 5\"", responses["live"].data)
        self.assertIn(b"data-ballmat-side=\"east\"", responses["ebm"].data)
        self.assertIn(b"data-ballmat-side=\"west\"", responses["wbm"].data)
        self.assertIn(b"data-tunnel-wave-key=\"first\"", responses["tunnel"].data)
        self.assertIn(b"data-tunnel-wave-key=\"second\"", responses["tunnel"].data)
        self.assertIn(b"data-tunnel-setting=\"down_timer_minutes\"", responses["tunnel"].data)

        self.assertIn("/* Compact operational content; viewport ownership remains shared. */", css)
        self.assertNotIn("html:has(body.blueprint-neosektor):not(:has(.sektor-command))", css)
        self.assertIn("overflow: hidden;", css)
        self.assertIn("grid-template-columns: 42px minmax(0, 1fr);", css)
        self.assertIn("width: 38px;", css)
        self.assertIn("font-size: clamp(0.8rem, 3.55vw, 0.94rem);", css)
        self.assertIn(
            "body.blueprint-neosektor.neosektor-live-counts-page .mobile-topbar-page-name {",
            css,
        )
        self.assertIn("text-overflow: clip;", css)
        self.assertIn(
            "grid-template-rows: minmax(78px, 0.26fr) minmax(0, 1.74fr);",
            css,
        )
        self.assertIn("grid-auto-rows: minmax(0, 1fr);", css)
        self.assertIn(
            "grid-template-rows: auto repeat(3, minmax(0, 1fr)) minmax(0, 1.42fr);",
            css,
        )
        self.assertIn("grid-template-columns: 30px minmax(0, 1fr) 30px;", css)
        self.assertIn("minmax(0, 0.78fr)", css)
        self.assertIn("minmax(0, 1.42fr)", css)
        self.assertIn("grid-template-rows: auto minmax(0, 1fr) minmax(0, 0.68fr);", css)
        self.assertIn("min-height: 32px;", css)
        self.assertIn("height: 30px;", css)

    def test_neosektor_visual_standardization_colors_are_scoped(self):
        self._login_approved_user(role="simulator")
        tunnel = self.client.get("/neosektor/tunnel-conductor")
        live_counts = self.client.get("/neosektor/live-counts")
        css = stylesheet_source()
        settings_panel_block = css.rsplit(
            ".blueprint-neosektor .tunnel-settings-panel {",
            1,
        )[1].split("}", 1)[0]
        live_container_block = css.rsplit(
            ".blueprint-neosektor .neosektor-live-ballmat-row .ops-column,",
            1,
        )[1].split("}", 1)[0]
        data_entry_block = css.split(
            ".blueprint-neosektor .counter-control,",
            1,
        )[1].split("}", 1)[0]

        self.assertEqual(tunnel.status_code, 200)
        self.assertEqual(live_counts.status_code, 200)
        self.assertIn(b'data-metric="left_to_arrive"', tunnel.data)
        self.assertIn(b'data-metric="left_to_unload"', tunnel.data)
        self.assertIn(b'class="counter-number neosektor-numeric-input"', tunnel.data)
        self.assertIn(b'data-live-counts', live_counts.data)
        self.assertIn(b'class="readonly-count"', live_counts.data)
        self.assertIn(
            ".blueprint-neosektor [data-metric=\"left_to_arrive\"],",
            css,
        )
        self.assertIn(
            ".blueprint-neosektor [data-metric=\"left_to_unload\"]",
            css,
        )
        self.assertIn("color: var(--node-sektor-highlight);", css)
        self.assertIn(
            ".blueprint-neosektor .neosektor-live-ballmat-row .readonly-count,",
            css,
        )
        self.assertIn(
            ".blueprint-neosektor .neosektor-live-column-bays .bay-card strong,",
            css,
        )
        self.assertIn("color: #fff;", css)
        self.assertIn("linear-gradient(180deg, rgba(18, 22, 28, 0.92), rgba(4, 7, 11, 0.98));", data_entry_block)
        self.assertIn("border: 0;", settings_panel_block)
        self.assertIn("background: transparent;", settings_panel_block)
        self.assertIn("box-shadow: none;", settings_panel_block)
        self.assertIn("linear-gradient(180deg, rgba(12, 15, 20, 0.96), rgba(3, 5, 8, 0.98));", live_container_block)
        self.assertIn(
            ".blueprint-neosektor .neosektor-live-ballmat-row .readonly-count {\n"
            "    color: #fff;",
            css,
        )
        self.assertIn(
            ".blueprint-neosektor .tunnel-wave-panel .tunnel-arrive-control "
            ".counter-number[data-metric=\"left_to_arrive\"],",
            css,
        )
        self.assertIn("font-size: 2.35rem;", css)

    def test_neosektor_mobile_header_css_uses_compact_text_controls(self):
        css = stylesheet_source()
        topbar_block = css.rsplit(
            "body.blueprint-neosektor.neosektor-fixed-header .topbar {",
            1,
        )[1].split("}", 1)[0]
        logo_block = css.rsplit(
            "body.blueprint-neosektor.neosektor-fixed-header "
            ".motherbrain-header-logo-link {",
            1,
        )[1].split("}", 1)[0]
        switcher_block = css.rsplit(
            "body.blueprint-neosektor.neosektor-fixed-header .character-switcher {",
            1,
        )[1].split("}", 1)[0]
        logout_block = css.rsplit(
            "body.blueprint-neosektor.neosektor-fixed-header .logout-link {",
            1,
        )[1].split("}", 1)[0]
        menu_button_block = css.rsplit(
            "body.blueprint-neosektor.neosektor-fixed-header .motherbrain-menu-button {",
            1,
        )[1].split("}", 1)[0]
        operator_header_block = css.split(
            "body.blueprint-neosektor.neosektor-ballmat-operator-page "
            ".neosektor-standalone-header.app-header,",
            1,
        )[1].split("}", 1)[0]
        operator_switcher_block = css.split(
            "body.blueprint-neosektor.neosektor-ballmat-operator-page "
            ".character-switcher-standalone .character-switcher-trigger,",
            1,
        )[1].split("}", 1)[0]

        self.assertIn("grid-template-rows: auto;", topbar_block)
        self.assertIn("grid-template-columns: minmax(92px, 1fr) minmax(58px, 76px) minmax(68px, 84px) 40px;", topbar_block)
        self.assertIn("display: none;", logo_block)
        self.assertIn("grid-column: 3;", switcher_block)
        self.assertIn("grid-row: 1;", switcher_block)
        self.assertIn("width: auto;", switcher_block)
        self.assertIn("display: none;", logout_block)
        self.assertIn("grid-column: 4;", menu_button_block)
        self.assertIn("height: var(--mobile-node-banner-button-height);", menu_button_block)
        self.assertIn("min-width: 40px;", menu_button_block)
        self.assertIn("text-wrap: balance;", css)
        self.assertIn("white-space: normal;", css)
        self.assertIn("display: grid;", operator_header_block)
        self.assertIn("grid-template-columns: minmax(92px, 1fr)", operator_header_block)
        self.assertIn("minmax(68px, 84px) 40px;", operator_header_block)
        self.assertIn("grid-column: 3;", css)
        self.assertIn(".character-switcher-standalone .character-switcher-trigger::after", css)
        self.assertIn(".mobile-banner-logout {\n        display: none !important;", css)
        self.assertIn("text-wrap: balance;", operator_switcher_block)
        self.assertIn("white-space: normal;", operator_switcher_block)

    def test_ballmat_operator_css_keeps_open_bays_equal_to_wave_rows(self):
        css = stylesheet_source()
        variables_block = css.split(
            ".blueprint-neosektor.neosektor-ballmat-operator-page {",
            1,
        )[1].split("}", 1)[0]
        counter_card_block = css.split(
            ".blueprint-neosektor.neosektor-ballmat-operator-page .counter-card {",
            1,
        )[1].split("}", 1)[0]
        counter_control_block = css.split(
            ".blueprint-neosektor.neosektor-ballmat-operator-page .counter-control {",
            1,
        )[1].split("}", 1)[0]
        open_bay_control_block = css.split(
            ".blueprint-neosektor.neosektor-ballmat-operator-page "
            ".neosektor-open-bay-control .counter-control {",
            1,
        )[1].split("}", 1)[0]
        count_height_block = css.split(
            ".blueprint-neosektor.neosektor-ballmat-operator-page .counter-control button,\n"
            ".blueprint-neosektor.neosektor-ballmat-operator-page .counter-number,\n"
            ".blueprint-neosektor.neosektor-ballmat-operator-page .readonly-count,\n"
            ".blueprint-neosektor.neosektor-ballmat-operator-page "
            ".neosektor-open-bay-control .readonly-count {",
            1,
        )[1].split("}", 1)[0]
        count_size_block = css.rsplit(
            ".blueprint-neosektor.neosektor-ballmat-operator-page .counter-number,\n"
            ".blueprint-neosektor.neosektor-ballmat-operator-page .readonly-count,\n"
            ".blueprint-neosektor.neosektor-ballmat-operator-page "
            ".neosektor-open-bay-control .readonly-count {",
            1,
        )[1].split("}", 1)[0]

        self.assertIn("--neosektor-ballmat-count-card-height: 92px;", variables_block)
        self.assertIn("--neosektor-ballmat-count-control-height: 58px;", variables_block)
        self.assertIn("--neosektor-ballmat-count-size: clamp(1.82rem, 6vw, 2.42rem);", variables_block)
        self.assertIn("grid-template-rows: auto minmax(0, 1fr);", counter_card_block)
        self.assertIn("min-height: var(--neosektor-ballmat-count-card-height);", counter_card_block)
        self.assertIn("min-height: var(--neosektor-ballmat-count-control-height);", counter_control_block)
        self.assertIn("min-height: var(--neosektor-ballmat-count-control-height);", count_height_block)
        self.assertIn("grid-template-columns: 44px minmax(0, 1fr) 44px;", open_bay_control_block)
        self.assertIn("font-size: var(--neosektor-ballmat-count-size);", count_size_block)
        self.assertIn("line-height: 0.9;", count_size_block)

    def test_neosektor_dashboard_and_live_counts_are_separate_pages(self):
        self._login_approved_user(role="operator")

        dashboard = self.client.get("/neosektor")
        live_counts = self.client.get("/neosektor/live-counts", follow_redirects=False)

        self.assertEqual(dashboard.status_code, 200)
        self.assertNotIn(b"sektor-command-heading", dashboard.data)
        self.assertIn(b"data-neosektor-mobile-dashboard", dashboard.data)
        self.assertIn(b'href="/neosektor/live-counts"', dashboard.data)
        self.assertNotIn(b"data-live-counts", dashboard.data)
        self.assertNotIn(b"class=\"readonly-count\"", dashboard.data)
        self.assertEqual(live_counts.status_code, 200)
        self.assertIn(b"data-live-counts", live_counts.data)
        self.assertIn(b"neosektor-count-screen-compact", live_counts.data)
        self.assertNotIn(b"data-neosektor-mobile-dashboard", live_counts.data)

    def test_watcher_can_open_dashboard_and_live_counts_with_live_counts_view_default(self):
        self._login_approved_user(role="watcher")

        dashboard_rule = PermissionRule.query.filter_by(
            permission_key="neosektor.dashboard.view",
        ).one()
        live_counts_rule = PermissionRule.query.filter_by(
            permission_key="neosektor.live_counts.view",
        ).one()
        self.assertEqual(dashboard_rule.minimum_role, "watcher")
        self.assertEqual(live_counts_rule.minimum_role, "watcher")

        dashboard = self.client.get("/neosektor", follow_redirects=False)
        conductor = self.client.get("/neosektor/tunnel-conductor", follow_redirects=False)
        ebm = self.client.get("/neosektor/ebm", follow_redirects=False)
        wbm = self.client.get("/neosektor/wbm", follow_redirects=False)
        discharge = self.client.get("/neosektor/discharge", follow_redirects=False)
        live_counts = self.client.get("/neosektor/live-counts", follow_redirects=False)

        self.assertEqual(dashboard.status_code, 200)
        self.assertIn(b"NeoSektor", dashboard.data)
        self.assertEqual(conductor.status_code, 200)
        self.assertEqual(ebm.status_code, 200)
        self.assertEqual(wbm.status_code, 200)
        self.assertEqual(discharge.status_code, 200)
        self.assertEqual(live_counts.status_code, 200)
        self.assertIn(b"data-live-counts", live_counts.data)

    def test_rfd_sektor_still_points_to_standalone_service(self):
        self._login_approved_user(role="operator")

        response = self.client.get("/rfd/sektor", follow_redirects=False)

        self.assertEqual(response.status_code, 302)
        self.assertEqual(response.location, "https://neosektor.onrender.com/")

    def test_rfd_hub_neosektor_tile_points_to_internal_dashboard(self):
        self._login_approved_user(role="operator")

        response = self.client.get("/rfd")

        self.assertEqual(response.status_code, 200)
        self.assertIn(b"NeoSektor", response.data)
        self.assertIn(b'href="/neosektor"', response.data)
        self.assertNotIn(b'href="/rfd/sektor"', response.data)

    def _add_uld_request(
        self,
        door,
        a2_count=0,
        a1_count=0,
        amp_count=0,
        setup_needed=False,
    ):
        request_record = NeoErmacUldRequest(
            gateway_id=self.gateway.id,
            door=door,
            a2_count=a2_count,
            a1_count=a1_count,
            amp_count=amp_count,
            setup_needed=setup_needed,
        )
        db.session.add(request_record)
        db.session.flush()
        return request_record

    def _add_sort_operation(self, sort_date, sort_name="night"):
        operation = SortDateOperation(
            gateway_id=self.gateway.id,
            gateway_code=self.gateway.code,
            sort_date=sort_date,
            sort_name=sort_name,
        )
        db.session.add(operation)
        db.session.commit()
        return operation

    def _set_sort_window(self, sort_name, start_time, end_time):
        # Model scheduled operations explicitly. An existing Sort row alone
        # cannot authorize polling; tests of off-days can replace the matrix.
        scheduled = SortDateOperation.query.filter_by(gateway_id=self.gateway.id).all()
        save_gateway_matrix(self.gateway, {(op.sort_date.strftime('%A'), op.sort_name) for op in scheduled})
        settings = ensure_sort_timeline_settings(self.gateway)
        sort_setting = next(
            row
            for row in settings.sort_settings
            if row.sort_name == sort_name
        )
        sort_setting.sort_window_start_local = start_time
        sort_setting.sort_window_end_local = end_time
        db.session.commit()

    def _csrf_token(self, response):
        match = re.search(rb'name="csrf_token" value="([^"]+)"', response.data)
        if not match:
            self.fail("CSRF token not found in response.")
        return match.group(1).decode()

    def test_manage_employees_database_error_is_sanitized(self):
        from sqlalchemy.exc import IntegrityError
        from types import SimpleNamespace
        self._login_approved_user(role="grandmaster")
        user = User.query.filter_by(username="sektor_grandmaster_user").one()
        user.management_level = "manager"
        db.session.add(PortalAppAccess(user_id=user.id, app_code="neostaffing",
                                      status="approved", role="grandmaster", is_active=True))
        db.session.commit()
        error = IntegrityError("SECRET_SQL", {"private": "PRIVATE_PARAMETER"}, Exception("PRIVATE_CONSTRAINT"))
        with patch("app.neonodes.neosektor.routes.staffing_service.save_operational_manage_attendance", side_effect=error), \
             patch("app.neonodes.neosektor.routes._employee_attendance_scope", return_value=(None, {"ebm": [1], "wbm": [], "dis": []})), \
             patch("app.services.neostaffing_attendance_authority.node_attendance_authority", return_value=SimpleNamespace(work_area_ids=(1,))), \
             patch.object(db.session, "rollback", wraps=db.session.rollback) as rollback, \
             self.assertLogs(self.app.logger, level="ERROR") as logs:
            response = self.client.post("/neosektor/manage-employees?area=ebm", data={})
        self.assertEqual(response.status_code, 302)
        rollback.assert_called_once()
        with self.client.session_transaction() as session:
            self.assertIn(("error", "Unable to save attendance. Please try again."), session["_flashes"])
            evidence = str(session["_flashes"]) + " ".join(logs.output)
        for marker in ("SECRET_SQL", "PRIVATE_PARAMETER", "PRIVATE_CONSTRAINT"):
            self.assertNotIn(marker, evidence)

    def _login_approved_user(self, role):
        user = User(
            username=f"sektor_{role}_user",
            email=f"sektor_{role}@example.test",
            role="watcher",
            is_active=True,
        )
        set_user_password(user, "TestPassword123!")
        db.session.add(user)
        db.session.flush()

        membership = GatewayMembership(
            user_id=user.id,
            gateway_id=self.gateway.id,
            status="approved",
            is_active=True,
        )
        db.session.add(membership)
        db.session.flush()

        sektor = NeoNode.query.filter_by(code="sektor").one()
        if role != "watcher":
            db.session.add(
                GatewayNodeRole(
                    gateway_membership_id=membership.id,
                    node_id=sektor.id,
                    role=role,
                    is_active=True,
                )
            )
        db.session.commit()

        return self.client.post(
            "/login",
            data={"email": user.email, "password": "TestPassword123!"},
            follow_redirects=False,
        )

    def _capture_get_metrics(self, path):
        statements = []
        query_keys = []
        commits = [0]

        def capture_statement(_conn, _cursor, statement, params, _context, _many):
            normalized = " ".join(statement.lower().split())
            statements.append(normalized)
            query_keys.append((normalized, repr(params)))

        def count_commit(_session):
            # after_commit also fires for released provisioning SAVEPOINTs.
            # Count durable outer commits, not nested conflict-recovery scopes.
            if not _session.in_nested_transaction():
                commits[0] += 1

        event.listen(db.engine, "before_cursor_execute", capture_statement)
        event.listen(Session, "after_commit", count_commit)
        try:
            response = self.client.get(path)
        finally:
            event.remove(db.engine, "before_cursor_execute", capture_statement)
            event.remove(Session, "after_commit", count_commit)
        return response, statements, commits[0], query_keys

    def _assert_read_budget(self, statements, original_budget, *, shell_scope=False):
        reads = [s for s in statements if s.startswith(('select', 'with'))]
        # The deployed vendor-isolation gate performs exactly one extra read on
        # every request. Do not remove/bypass it to reproduce a pre-vendor budget.
        self.assertEqual(sum(is_vendor_identity_read(s) for s in reads), 1)
        if shell_scope:
            self.assertEqual(sum('from gateways ' in s and 'gateway_memberships' in s
                                 and 'gateway_node_roles' in s for s in reads), 1)
        self.assertEqual(len(reads), original_budget + 1 + int(shell_scope))


if __name__ == "__main__":
    unittest.main()
