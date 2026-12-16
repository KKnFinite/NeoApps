from io import BytesIO
from datetime import date, datetime, time, timedelta, timezone
from io import BytesIO
import json
import os
from pathlib import Path
import unittest
from urllib.error import HTTPError
from urllib.parse import parse_qsl, urlparse

from sqlalchemy import event
from sqlalchemy.orm import Session

from app import create_app
from app.extensions import db
from app.models import (
    FlightApiReviewItem,
    Gateway,
    GatewayMembership,
    GatewaySortMatrix,
    MasterFlightSchedule,
    PermissionRule,
    SortDateMission,
    SortDateOperation,
    SortTimelineSettings,
    SortTimelineUsageCounter,
    User,
)
from app.services.access_control import backfill_default_gateway_node_roles
from app.services.permission_rules import ensure_default_permission_rules
from app.services.password_policy import set_user_password
from app.services.gateway_matrix import current_gateway_local_datetime
from app.services import flight_api as flight_api_service
from app.neomotherbrain import routes as neomotherbrain_routes
from app.services.flight_api import (
    API_STATUS_ASSUMED_ARRIVED,
    API_STATUS_IN_AIR,
    API_STATUS_ON_GROUND,
    API_STATUS_SCHEDULED,
    FlightApiConfigurationError,
    FlightApiProviderError,
    RAPIDAPI_ACCEPT,
    RAPIDAPI_QUERY_PARAMS,
    RAPIDAPI_USER_AGENT,
    RapidApiFlightClient,
    accept_review_item,
    current_sort_operation,
    flight_api_auto_poll_preflight,
    flight_api_auto_poll_status,
    flight_api_last_poll_review,
    flight_api_operational_time_utc,
    format_flight_api_local_time,
    ignore_review_item,
    import_api_flights_for_operation,
    map_api_status,
    pending_review_items_for_operation,
    run_flight_api_import,
    run_flight_api_replay,
)
from app.services.sort_timeline import ensure_sort_timeline_settings, sort_timeline_context


class _BufferedResponse:
    def read(self, size=-1):
        if not hasattr(self, '_stream'):
            self._stream = BytesIO(self._payload_bytes())
        return self._stream.read(size)


class FakeFlightClient:
    def __init__(self, payload):
        self.payload = payload
        self.calls = []

    def fetch_fids(self, gateway_code, start_local, end_local, api_key):
        self.calls.append(
            {
                "gateway_code": gateway_code,
                "start_local": start_local,
                "end_local": end_local,
                "api_key": api_key,
            }
        )
        return self.payload


class ErrorFlightClient:
    def __init__(self, message="Provider returned 429 Too Many Requests."):
        self.message = message
        self.calls = []

    def fetch_fids(self, gateway_code, start_local, end_local, api_key):
        self.calls.append(
            {
                "gateway_code": gateway_code,
                "start_local": start_local,
                "end_local": end_local,
                "api_key": api_key,
            }
        )
        raise FlightApiConfigurationError(self.message)


class FlightApiImportTest(unittest.TestCase):
    def test_invalid_bounded_provider_response_preserves_canonical_mission(self):
        from unittest.mock import patch
        from tests.test_external_response_limits import Response
        mission = self._mission('arrival', '5X123', eta_datetime_utc=datetime(2026, 6, 1, 7, 5))
        db.session.add(mission)
        db.session.commit()
        for body in (b'x' * 101, b'{"arrivals":{}}', b'{'):
            response = Response(body)
            with patch.dict(os.environ, {'AERODATABOX_API_KEY': 'fixture-key'}), patch.object(
                    flight_api_service, 'urlopen', return_value=response), patch.object(
                    flight_api_service, 'MAX_FIDS_RESPONSE_BYTES', 100):
                result = run_flight_api_import(self.gateway, self.operation)
            self.assertTrue(result['provider_error'])
            self.assertEqual(SortDateMission.query.count(), 1)
            self.assertEqual(db.session.get(SortDateMission, mission.id).eta_datetime_utc, datetime(2026, 6, 1, 7, 5))
            self.assertTrue(response.closed)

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
        self.gateway = Gateway(code="RFD", name="Rockford")
        db.session.add(self.gateway)
        db.session.flush()
        self.operation = self._operation()
        db.session.add(self.operation)
        db.session.flush()
        self.settings = ensure_sort_timeline_settings(self.gateway)
        self.settings.provider_enabled = True
        self.settings.units_per_poll = 2
        self.settings.taxi_to_ramp_minutes = 10
        db.session.commit()

    def tearDown(self):
        if hasattr(self, "_auto_poll_original_api_key"):
            if self._auto_poll_original_api_key is None:
                os.environ.pop("AERODATABOX_API_KEY", None)
            else:
                os.environ["AERODATABOX_API_KEY"] = self._auto_poll_original_api_key
        db.session.remove()
        db.drop_all()
        self.context.pop()

    def test_provider_disabled_blocks_poll(self):
        self.settings.provider_enabled = False
        db.session.commit()
        client = FakeFlightClient({"arrivals": [self._api_flight()]})

        result = run_flight_api_import(self.gateway, self.operation, client=client)

        self.assertFalse(result["provider_enabled"])
        self.assertFalse(result["attempted"])
        self.assertEqual(client.calls, [])
        self.assertEqual(SortTimelineUsageCounter.query.count(), 0)

    def test_missing_api_key_returns_safe_failure_without_usage(self):
        previous = os.environ.pop("AERODATABOX_API_KEY", None)
        try:
            result = run_flight_api_import(self.gateway, self.operation)
        finally:
            if previous is not None:
                os.environ["AERODATABOX_API_KEY"] = previous

        self.assertFalse(result["attempted"])
        self.assertTrue(result["provider_error"])
        self.assertIn("AERODATABOX_API_KEY", result["message"])
        self.assertEqual(SortTimelineUsageCounter.query.count(), 0)
        self.assertEqual(SortDateMission.query.count(), 0)

    def test_rapidapi_client_builds_fids_request_shape(self):
        captured = {}

        class FakeResponse(_BufferedResponse):
            def __enter__(self):
                return self

            def __exit__(self, _exc_type, _exc, _tb):
                return False

            def _payload_bytes(self):
                return b'{"arrivals": [], "departures": []}'

        def fake_urlopen(request, timeout):
            captured["url"] = request.full_url
            captured["headers"] = {
                key.lower(): value for key, value in request.header_items()
            }
            captured["timeout"] = timeout
            return FakeResponse()

        original_urlopen = flight_api_service.urlopen
        flight_api_service.urlopen = fake_urlopen
        try:
            payload = RapidApiFlightClient().fetch_fids(
                "RFD",
                datetime(2026, 6, 1, 1, 15),
                datetime(2026, 6, 1, 3, 45),
                "RAPIDAPI-KEY",
            )
        finally:
            flight_api_service.urlopen = original_urlopen

        self.assertEqual(payload, {"arrivals": [], "departures": []})
        parsed_url = urlparse(captured["url"])
        query_params = parse_qsl(parsed_url.query)
        self.assertEqual(parsed_url.netloc, "aerodatabox.p.rapidapi.com")
        self.assertIn(
            "/flights/airports/iata/RFD/2026-06-01T01:15/2026-06-01T03:45",
            parsed_url.path,
        )
        self.assertEqual(query_params, list(RAPIDAPI_QUERY_PARAMS))
        self.assertEqual(captured["headers"]["user-agent"], RAPIDAPI_USER_AGENT)
        self.assertEqual(captured["headers"]["accept"], RAPIDAPI_ACCEPT)
        self.assertEqual(captured["headers"]["x-rapidapi-key"], "RAPIDAPI-KEY")
        self.assertEqual(captured["headers"]["x-rapidapi-host"], "aerodatabox.p.rapidapi.com")
        self.assertEqual(captured["timeout"], 20)

    def test_rapidapi_client_403_has_safe_diagnostics(self):
        captured = {}

        def fake_urlopen(request, timeout):
            captured["url"] = request.full_url
            captured["headers"] = {
                key.lower(): value for key, value in request.header_items()
            }
            raise HTTPError(request.full_url, 403, "Forbidden", hdrs=None, fp=None)

        original_urlopen = flight_api_service.urlopen
        flight_api_service.urlopen = fake_urlopen
        try:
            with self.assertRaises(FlightApiProviderError) as raised:
                RapidApiFlightClient().fetch_fids(
                    "RFD",
                    datetime(2026, 6, 1, 1, 15),
                    datetime(2026, 6, 1, 3, 45),
                    "SUPER-SECRET-RAPIDAPI-KEY",
                )
        finally:
            flight_api_service.urlopen = original_urlopen

        error = raised.exception
        self.assertIn("Provider returned 403 Forbidden", str(error))
        self.assertIn("RapidAPI playground may work", str(error))
        self.assertEqual(error.diagnostics["provider_status_code"], 403)
        self.assertEqual(error.diagnostics["request_host"], "aerodatabox.p.rapidapi.com")
        self.assertIn("/flights/airports/iata/RFD/", error.diagnostics["request_path_query"])
        self.assertTrue(error.diagnostics["user_agent_sent"])
        self.assertTrue(error.diagnostics["accept_header_sent"])
        self.assertTrue(error.diagnostics["api_key_present"])
        self.assertNotIn("SUPER-SECRET-RAPIDAPI-KEY", str(error))
        self.assertNotIn("SUPER-SECRET-RAPIDAPI-KEY", str(error.diagnostics))
        self.assertEqual(captured["headers"]["user-agent"], RAPIDAPI_USER_AGENT)
        self.assertEqual(captured["headers"]["accept"], RAPIDAPI_ACCEPT)
        self.assertEqual(captured["headers"]["x-rapidapi-key"], "SUPER-SECRET-RAPIDAPI-KEY")

    def test_rapidapi_client_strips_key_whitespace_before_sending(self):
        captured = {}

        class FakeResponse(_BufferedResponse):
            def __enter__(self):
                return self

            def __exit__(self, _exc_type, _exc, _tb):
                return False

            def _payload_bytes(self):
                return b'{"arrivals": [], "departures": []}'

        def fake_urlopen(request, timeout):
            captured["headers"] = {
                key.lower(): value for key, value in request.header_items()
            }
            return FakeResponse()

        original_urlopen = flight_api_service.urlopen
        flight_api_service.urlopen = fake_urlopen
        try:
            RapidApiFlightClient().fetch_fids(
                "RFD",
                datetime(2026, 6, 1, 1, 15),
                datetime(2026, 6, 1, 3, 45),
                "  RAPIDAPI-KEY\r\n",
            )
        finally:
            flight_api_service.urlopen = original_urlopen

        self.assertEqual(captured["headers"]["x-rapidapi-key"], "RAPIDAPI-KEY")
        self.assertEqual(captured["headers"]["user-agent"], RAPIDAPI_USER_AGENT)
        self.assertEqual(captured["headers"]["accept"], RAPIDAPI_ACCEPT)

    def test_rapidapi_client_reports_normalized_and_quoted_key_safely(self):
        def fake_urlopen(request, timeout):
            body = BytesIO(b'{"message":"invalid key"}')
            raise HTTPError(request.full_url, 403, "Forbidden", hdrs=None, fp=body)

        original_urlopen = flight_api_service.urlopen
        flight_api_service.urlopen = fake_urlopen
        try:
            with self.assertRaises(FlightApiProviderError) as raised:
                RapidApiFlightClient().fetch_fids(
                    "RFD",
                    datetime(2026, 6, 1, 1, 15),
                    datetime(2026, 6, 1, 3, 45),
                    ' "SUPER-SECRET-RAPIDAPI-KEY" \n',
                )
        finally:
            flight_api_service.urlopen = original_urlopen

        diagnostics = raised.exception.diagnostics
        self.assertTrue(diagnostics["api_key_normalized"])
        self.assertTrue(diagnostics["api_key_appears_quoted"])
        self.assertNotIn("SUPER-SECRET-RAPIDAPI-KEY", str(diagnostics))

    def test_provider_error_body_is_safely_truncated_and_redacted(self):
        def fake_urlopen(request, timeout):
            body = BytesIO(
                (
                    b'{"message":"bad key", "X-RapidAPI-Key":"SUPER-SECRET-RAPIDAPI-KEY", '
                    b'"detail":"' + (b"x" * 500) + b'"}'
                )
            )
            raise HTTPError(request.full_url, 403, "Forbidden", hdrs=None, fp=body)

        original_urlopen = flight_api_service.urlopen
        flight_api_service.urlopen = fake_urlopen
        try:
            with self.assertRaises(FlightApiProviderError) as raised:
                RapidApiFlightClient().fetch_fids(
                    "RFD",
                    datetime(2026, 6, 1, 1, 15),
                    datetime(2026, 6, 1, 3, 45),
                    "SUPER-SECRET-RAPIDAPI-KEY",
                )
        finally:
            flight_api_service.urlopen = original_urlopen

        snippet = raised.exception.diagnostics["provider_response_snippet"]
        self.assertIn("[redacted]", snippet)
        self.assertLessEqual(len(snippet), 303)
        self.assertTrue(snippet.endswith("..."))
        self.assertNotIn("SUPER-SECRET-RAPIDAPI-KEY", snippet)

    def test_provider_error_returns_safe_failure_and_records_usage(self):
        mission = self._mission("arrival", "5X123", eta_datetime_utc=datetime(2026, 6, 1, 7, 5))
        db.session.add(mission)
        db.session.commit()
        client = ErrorFlightClient("Provider returned 429 Too Many Requests.")

        result = run_flight_api_import(
            self.gateway,
            self.operation,
            client=client,
            now=datetime(2026, 6, 1, 12, 0, tzinfo=timezone.utc),
        )

        self.assertTrue(result["attempted"])
        self.assertTrue(result["provider_error"])
        self.assertIn("429", result["message"])
        self.assertEqual(result["usage_units_consumed"], 2)
        self.assertEqual(len(result["matched"]), 0)
        self.assertEqual(len(result["review_items"]), 0)
        self.assertEqual(SortDateMission.query.count(), 1)
        self.assertEqual(mission.eta_datetime_utc, datetime(2026, 6, 1, 7, 5))
        self.assertEqual(SortTimelineUsageCounter.query.one().units_consumed, 2)
        self.assertEqual(
            self.operation.flight_api_last_attempted_poll_at_utc,
            datetime(2026, 6, 1, 12, 0),
        )
        self.assertEqual(
            self.operation.flight_api_last_failed_poll_at_utc,
            datetime(2026, 6, 1, 12, 0),
        )
        self.assertEqual(self.operation.flight_api_last_poll_status, "failed")
        self.assertIn("429", self.operation.flight_api_last_poll_summary)

    def test_successful_manual_poll_tracks_poll_state(self):
        client = FakeFlightClient({"arrivals": [], "departures": []})

        result = run_flight_api_import(
            self.gateway,
            self.operation,
            client=client,
            now=datetime(2026, 6, 1, 12, 0, tzinfo=timezone.utc),
        )

        self.assertTrue(result["attempted"])
        self.assertFalse(result.get("provider_error", False))
        self.assertEqual(
            self.operation.flight_api_last_attempted_poll_at_utc,
            datetime(2026, 6, 1, 12, 0),
        )
        self.assertEqual(
            self.operation.flight_api_last_successful_poll_at_utc,
            datetime(2026, 6, 1, 12, 0),
        )
        self.assertIsNone(self.operation.flight_api_last_failed_poll_at_utc)
        self.assertEqual(self.operation.flight_api_last_poll_status, "success")
        self.assertEqual(
            self.operation.flight_api_next_auto_poll_eligible_at_utc,
            datetime(2026, 6, 1, 12, 10),
        )

    def test_successful_manual_poll_stores_last_polled_ups_snapshot(self):
        payload = {
            "arrivals": [
                self._api_flight(
                    number="5X777",
                    call_sign="UPS777",
                    origin="SDF",
                    destination="RFD",
                    revised_time="2026-06-01T02:25:00",
                    status="En Route",
                    tail="N777UP",
                ),
                self._api_flight(
                    number="AA123",
                    call_sign="AAL123",
                    airline_icao="AAL",
                    airline_iata="AA",
                    origin="ORD",
                    destination="RFD",
                    revised_time="2026-06-01T02:30:00",
                    tail="N123AA",
                ),
            ],
            "departures": [
                self._api_flight(
                    mission_type="departure",
                    number="5X888",
                    call_sign="UPS888",
                    origin="RFD",
                    destination="SDF",
                    revised_time="2026-06-01T03:05:00",
                    status="Boarding",
                    tail="N888UP",
                )
            ],
        }

        result = run_flight_api_import(
            self.gateway,
            self.operation,
            client=FakeFlightClient(payload),
            now=datetime(2026, 6, 1, 12, 0, tzinfo=timezone.utc),
        )
        db.session.flush()

        self.assertTrue(result["last_poll_snapshot"])
        snapshot = json.loads(self.operation.flight_api_last_poll_snapshot_json)
        self.assertEqual(snapshot["ups_arrivals_count"], 1)
        self.assertEqual(snapshot["ups_departures_count"], 1)
        self.assertEqual(snapshot["arrivals"][0]["flight_number"], "5X777")
        self.assertEqual(snapshot["arrivals"][0]["origin"], "SDF")
        self.assertEqual(snapshot["arrivals"][0]["tail_number"], "N777UP")
        self.assertEqual(snapshot["arrivals"][0]["provider_time_local"], "02:25")
        self.assertEqual(snapshot["arrivals"][0]["api_status"], "En Route")
        self.assertEqual(snapshot["departures"][0]["flight_number"], "5X888")
        self.assertEqual(snapshot["departures"][0]["destination"], "SDF")
        self.assertEqual(snapshot["departures"][0]["tail_number"], "N888UP")
        self.assertEqual(snapshot["departures"][0]["provider_time_local"], "03:05")
        self.assertEqual(snapshot["departures"][0]["api_status"], "Boarding")
        self.assertNotIn("AAL123", self.operation.flight_api_last_poll_snapshot_json)

        review = flight_api_last_poll_review(self.operation, self.gateway)
        self.assertTrue(review["has_snapshot"])
        self.assertEqual(review["ups_arrivals_count"], 1)
        self.assertEqual(review["ups_departures_count"], 1)
        self.assertEqual(review["last_successful_poll_local"], "07:00")

    def test_failed_provider_poll_preserves_last_successful_snapshot(self):
        payload = {"arrivals": [self._api_flight(number="5X777", call_sign="UPS777")]}
        run_flight_api_import(
            self.gateway,
            self.operation,
            client=FakeFlightClient(payload),
            now=datetime(2026, 6, 1, 12, 0, tzinfo=timezone.utc),
        )
        db.session.flush()
        saved_snapshot = self.operation.flight_api_last_poll_snapshot_json

        result = run_flight_api_import(
            self.gateway,
            self.operation,
            client=ErrorFlightClient("Provider returned 429 Too Many Requests."),
            now=datetime(2026, 6, 1, 12, 5, tzinfo=timezone.utc),
        )

        self.assertTrue(result["provider_error"])
        self.assertEqual(self.operation.flight_api_last_poll_snapshot_json, saved_snapshot)
        self.assertEqual(self.operation.flight_api_last_poll_status, "failed")

    def test_replay_mode_does_not_update_poll_state(self):
        result = run_flight_api_replay(
            self.gateway,
            self.operation,
            payload_text=json.dumps({"arrivals": [], "departures": []}),
            now=datetime(2026, 6, 1, 12, 0, tzinfo=timezone.utc),
        )

        self.assertTrue(result["replay_preview"])
        self.assertIsNone(self.operation.flight_api_last_attempted_poll_at_utc)
        self.assertIsNone(self.operation.flight_api_last_successful_poll_at_utc)
        self.assertIsNone(self.operation.flight_api_last_failed_poll_at_utc)
        self.assertIsNone(self.operation.flight_api_next_auto_poll_eligible_at_utc)
        self.assertEqual(SortTimelineUsageCounter.query.count(), 0)

    def test_auto_poll_status_is_eligible_inside_window_without_previous_attempt(self):
        self._configure_api_ready_sort()

        status = flight_api_auto_poll_status(
            self.gateway,
            operation=self.operation,
            now=datetime(2026, 6, 1, 19, 0, tzinfo=timezone.utc),
        )

        self.assertTrue(status["eligible"])
        self.assertEqual(status["reason"], "eligible")
        self.assertEqual(status["actual_interval_minutes"], 10)
        self.assertEqual(status["next_eligible_time_utc"], datetime(2026, 6, 1, 19, 0))
        self.assertEqual(status["operation_id"], self.operation.id)

    def test_auto_poll_requires_explicit_physical_edges_and_exports_an_exclusive_close(self):
        at = datetime(2026, 6, 1, 19, tzinfo=timezone.utc)
        for start, end in ((None, time(16)), (time(8), None), (time(8), time(8))):
            with self.subTest(start=start, end=end):
                self._configure_api_ready_sort(sort_start=start, sort_end=end)
                self.assertEqual(flight_api_auto_poll_preflight(self.gateway, now=at)["poll_action"], "stop")
                self.assertFalse(flight_api_auto_poll_status(self.gateway, operation=self.operation, now=at)["eligible"])
        self._configure_api_ready_sort(sort_start=time(14), sort_end=time(15))
        close = datetime(2026, 6, 1, 20, tzinfo=timezone.utc)
        for status in (flight_api_auto_poll_preflight(self.gateway, now=at),
                       flight_api_auto_poll_status(self.gateway, operation=self.operation, now=at)):
            self.assertEqual(status["physical_sort_end_ms"], int(close.timestamp() * 1000))
        self.assertEqual(flight_api_auto_poll_preflight(self.gateway, now=close)["poll_action"], "stop")

    def test_auto_poll_preflight_waits_until_exact_polling_window_start(self):
        self._configure_api_ready_sort()

        status = flight_api_auto_poll_preflight(
            self.gateway,
            now=datetime(2026, 6, 1, 12, 30, tzinfo=timezone.utc),
        )

        self.assertEqual(status["reason"], "before API Polling Window")
        self.assertEqual(status["poll_action"], "wait")
        self.assertFalse(status["terminal"])
        self.assertTrue(status["continue_polling"])
        self.assertEqual(status["next_check_at_utc"], datetime(2026, 6, 1, 13, 0))
        self.assertEqual(status["next_check_seconds"], 30 * 60)

    def test_auto_poll_preflight_stops_after_polling_window(self):
        self._configure_api_ready_sort()

        status = flight_api_auto_poll_preflight(
            self.gateway,
            now=datetime(2026, 6, 1, 22, 0, tzinfo=timezone.utc),
        )

        self.assertEqual(status["reason"], "outside API Polling Window")
        self.assertEqual(status["poll_action"], "stop")
        self.assertTrue(status["terminal"])
        self.assertFalse(status["continue_polling"])
        self.assertIsNone(status["next_check_seconds"])

    def test_auto_poll_preflight_waits_until_stored_next_eligible_time(self):
        self._configure_api_ready_sort()
        self.operation.flight_api_next_auto_poll_eligible_at_utc = datetime(
            2026,
            6,
            1,
            19,
            5,
        )
        db.session.commit()

        status = flight_api_auto_poll_preflight(
            self.gateway,
            now=datetime(2026, 6, 1, 19, 0, tzinfo=timezone.utc),
        )

        self.assertEqual(status["reason"], "waiting for auto poll interval")
        self.assertEqual(status["poll_action"], "wait")
        self.assertEqual(status["next_check_at_utc"], datetime(2026, 6, 1, 19, 5))
        self.assertEqual(status["next_check_seconds"], 5 * 60)

    def test_auto_poll_preflight_stops_when_no_current_operation_exists(self):
        self._configure_api_ready_sort()
        self.operation.archived_at_utc = datetime(2026, 6, 1, 0, 0)
        db.session.commit()

        status = flight_api_auto_poll_preflight(
            self.gateway,
            now=datetime(2026, 6, 1, 19, 0, tzinfo=timezone.utc),
        )

        self.assertEqual(status["reason"], "no current sort operation")
        self.assertEqual(status["poll_action"], "stop")
        self.assertTrue(status["terminal"])
        self.assertFalse(status["continue_polling"])

    def test_auto_poll_preflight_due_preserves_execution_contract(self):
        self._configure_api_ready_sort()

        status = flight_api_auto_poll_preflight(
            self.gateway,
            now=datetime(2026, 6, 1, 19, 0, tzinfo=timezone.utc),
        )

        self.assertTrue(status["eligible"])
        self.assertEqual(status["poll_action"], "execute")
        self.assertFalse(status["terminal"])
        self.assertTrue(status["continue_polling"])
        self.assertEqual(status["next_check_seconds"], 0)

    def test_auto_poll_due_preflight_does_not_initialize_or_commit_rows(self):
        self._configure_api_ready_sort()
        verbs = []
        commits = []

        def capture_statement(_conn, _cursor, statement, _params, _context, _many):
            verbs.append(statement.lstrip().split(None, 1)[0].upper())

        def capture_commit(_session):
            commits.append(True)

        event.listen(db.engine, "before_cursor_execute", capture_statement)
        event.listen(Session, "after_commit", capture_commit)
        try:
            status = flight_api_auto_poll_preflight(
                self.gateway,
                now=datetime(2026, 6, 1, 19, 0, tzinfo=timezone.utc),
            )
        finally:
            event.remove(db.engine, "before_cursor_execute", capture_statement)
            event.remove(Session, "after_commit", capture_commit)

        self.assertEqual(status["poll_action"], "execute")
        self.assertFalse(any(verb in {"INSERT", "UPDATE", "DELETE"} for verb in verbs))
        self.assertEqual(commits, [])

    def test_auto_poll_preflight_disabled_schedule_is_terminal(self):
        self._configure_api_ready_sort()
        db.session.query(GatewaySortMatrix).delete()
        db.session.commit()

        status = flight_api_auto_poll_preflight(
            self.gateway,
            now=datetime(2026, 6, 1, 19, 0, tzinfo=timezone.utc),
        )

        self.assertEqual(status["reason"], "API polling disabled for this sort/day")
        self.assertEqual(status["poll_action"], "stop")
        self.assertTrue(status["terminal"])
        self.assertFalse(status["continue_polling"])

    def test_auto_poll_preflight_missing_configuration_is_terminal(self):
        db.session.delete(self.settings)
        db.session.commit()

        status = flight_api_auto_poll_preflight(
            self.gateway,
            now=datetime(2026, 6, 1, 19, 0, tzinfo=timezone.utc),
        )

        self.assertEqual(
            status["reason"],
            "Flight API polling configuration unavailable",
        )
        self.assertEqual(status["poll_action"], "stop")
        self.assertTrue(status["terminal"])
        self.assertFalse(status["continue_polling"])

    def test_auto_poll_minimum_interval_blocks_until_enough_time_passes(self):
        self._configure_api_ready_sort(minimum_interval=15)
        self.operation.flight_api_last_attempted_poll_at_utc = datetime(2026, 6, 1, 18, 50)
        db.session.commit()

        blocked = flight_api_auto_poll_status(
            self.gateway,
            operation=self.operation,
            now=datetime(2026, 6, 1, 19, 0, tzinfo=timezone.utc),
        )
        allowed = flight_api_auto_poll_status(
            self.gateway,
            operation=self.operation,
            now=datetime(2026, 6, 1, 19, 5, tzinfo=timezone.utc),
        )

        self.assertFalse(blocked["eligible"])
        self.assertEqual(blocked["reason"], "waiting for auto poll interval")
        self.assertEqual(blocked["next_eligible_time_utc"], datetime(2026, 6, 1, 19, 5))
        self.assertTrue(allowed["eligible"])

    def test_failed_attempt_also_blocks_immediate_auto_poll_retry(self):
        self._configure_api_ready_sort(minimum_interval=20)
        self.operation.flight_api_last_attempted_poll_at_utc = datetime(2026, 6, 1, 18, 50)
        self.operation.flight_api_last_failed_poll_at_utc = datetime(2026, 6, 1, 18, 50)
        self.operation.flight_api_last_poll_status = "failed"
        db.session.commit()

        status = flight_api_auto_poll_status(
            self.gateway,
            operation=self.operation,
            now=datetime(2026, 6, 1, 19, 0, tzinfo=timezone.utc),
        )

        self.assertFalse(status["eligible"])
        self.assertEqual(status["reason"], "waiting for auto poll interval")
        self.assertEqual(status["next_eligible_time_utc"], datetime(2026, 6, 1, 19, 10))

    def test_auto_poll_without_previous_attempt_waits_for_polling_window_start(self):
        self._configure_api_ready_sort()

        status = flight_api_auto_poll_status(
            self.gateway,
            operation=self.operation,
            now=datetime(2026, 6, 1, 12, 30, tzinfo=timezone.utc),
        )

        self.assertFalse(status["eligible"])
        self.assertEqual(status["reason"], "before API Polling Window")
        self.assertEqual(status["next_eligible_time_utc"], datetime(2026, 6, 1, 13, 0))

    def test_auto_poll_outside_polling_window_is_not_eligible(self):
        self._configure_api_ready_sort()

        status = flight_api_auto_poll_status(
            self.gateway,
            operation=self.operation,
            now=datetime(2026, 6, 1, 22, 0, tzinfo=timezone.utc),
        )

        self.assertFalse(status["eligible"])
        self.assertEqual(status["reason"], "outside API Polling Window")

    def test_google_polling_window_does_not_change_flight_api_eligibility(self):
        self._configure_api_ready_sort()
        sort_setting = next(
            setting
            for setting in self.settings.sort_settings
            if setting.sort_name == "night"
        )
        sort_setting.google_polling_start_local = time(0, 0)
        sort_setting.google_polling_end_local = time(1, 0)
        db.session.commit()

        status = flight_api_auto_poll_status(
            self.gateway,
            operation=self.operation,
            now=datetime(2026, 6, 1, 19, 0, tzinfo=timezone.utc),
        )

        self.assertTrue(status["eligible"])
        self.assertEqual(status["reason"], "eligible")
        self.assertEqual(
            status["polling_window_start_local"],
            datetime(2026, 6, 1, 8, 0),
        )
        self.assertEqual(
            status["polling_window_end_local"],
            datetime(2026, 6, 1, 16, 0),
        )

    def test_auto_poll_disabled_provider_or_api_schedule_is_not_eligible(self):
        self._configure_api_ready_sort()
        self.settings.provider_enabled = False
        db.session.commit()

        provider_disabled = flight_api_auto_poll_status(
            self.gateway,
            operation=self.operation,
            now=datetime(2026, 6, 1, 19, 0, tzinfo=timezone.utc),
        )

        self.assertFalse(provider_disabled["eligible"])
        self.assertEqual(provider_disabled["reason"], "provider disabled")

        db.session.query(GatewaySortMatrix).delete()
        self.settings.provider_enabled = True
        db.session.commit()
        schedule_disabled = flight_api_auto_poll_status(
            self.gateway,
            operation=self.operation,
            now=datetime(2026, 6, 1, 19, 0, tzinfo=timezone.utc),
        )

        self.assertFalse(schedule_disabled["eligible"])
        self.assertEqual(schedule_disabled["reason"], "API polling disabled for this sort/day")

    def test_auto_poll_no_monthly_units_remaining_is_not_eligible(self):
        self._configure_api_ready_sort()
        db.session.add(
            SortTimelineUsageCounter(
                gateway_id=self.gateway.id,
                gateway_code=self.gateway.code,
                month_key="2026-06",
                attempted_call_count=300,
                units_consumed=600,
            )
        )
        db.session.commit()

        status = flight_api_auto_poll_status(
            self.gateway,
            operation=self.operation,
            now=datetime(2026, 6, 1, 19, 0, tzinfo=timezone.utc),
        )

        self.assertFalse(status["eligible"])
        self.assertEqual(status["reason"], "monthly API budget exhausted")
        self.assertEqual(status["polls_remaining"], 0)

    def test_auto_poll_overnight_operation_remains_eligible_after_midnight(self):
        self.operation.sort_date = date(2026, 6, 18)
        self._configure_api_ready_sort(
            schedule_day="thursday",
            sort_start=time(22, 0),
            sort_end=time(4, 0),
            poll_start=time(22, 30),
            poll_end=time(3, 30),
        )

        status = flight_api_auto_poll_status(
            self.gateway,
            operation=self.operation,
            now=datetime(2026, 6, 19, 5, 30, tzinfo=timezone.utc),
        )

        self.assertTrue(status["eligible"])
        self.assertEqual(status["reason"], "eligible")
        self.assertEqual(status["polling_window_start_local"], datetime(2026, 6, 18, 22, 30))
        self.assertEqual(status["polling_window_end_local"], datetime(2026, 6, 19, 3, 30))

    def test_auto_poll_readiness_helper_does_not_call_provider_or_log_usage(self):
        self._configure_api_ready_sort()

        status = flight_api_auto_poll_status(
            self.gateway,
            operation=self.operation,
            now=datetime(2026, 6, 1, 19, 0, tzinfo=timezone.utc),
        )

        self.assertTrue(status["eligible"])
        self.assertEqual(SortTimelineUsageCounter.query.count(), 0)
        self.assertIsNone(self.operation.flight_api_last_attempted_poll_at_utc)

    def test_provider_request_uses_sort_lookup_window_not_polling_window(self):
        night_setting = next(
            setting for setting in self.settings.sort_settings if setting.sort_name == "night"
        )
        night_setting.sort_window_start_local = time(22, 15)
        night_setting.sort_window_end_local = time(4, 30)
        night_setting.polling_start_local = time(1, 15)
        night_setting.polling_end_local = time(3, 45)
        db.session.commit()
        client = FakeFlightClient({"arrivals": []})

        result = run_flight_api_import(self.gateway, self.operation, client=client)

        self.assertEqual(len(client.calls), 1)
        self.assertEqual(client.calls[0]["gateway_code"], "RFD")
        self.assertEqual(client.calls[0]["start_local"], datetime(2026, 6, 1, 22, 15))
        self.assertEqual(client.calls[0]["end_local"], datetime(2026, 6, 2, 4, 30))
        self.assertEqual(result["operation_sort_start_local"], datetime(2026, 6, 1, 22, 15))
        self.assertEqual(result["operation_sort_end_local"], datetime(2026, 6, 2, 4, 30))
        self.assertEqual(result["provider_from_local"], datetime(2026, 6, 1, 22, 15))
        self.assertEqual(result["provider_to_local"], datetime(2026, 6, 2, 4, 30))
        self.assertIn(
            "/flights/airports/iata/RFD/2026-06-01T22:15/2026-06-02T04:30",
            result["request_url_redacted"],
        )

    def test_provider_request_uses_same_day_sort_lookup_window(self):
        night_setting = next(
            setting for setting in self.settings.sort_settings if setting.sort_name == "night"
        )
        night_setting.sort_window_start_local = time(10, 0)
        night_setting.sort_window_end_local = time(18, 0)
        db.session.commit()
        client = FakeFlightClient({"arrivals": [], "departures": []})

        result = run_flight_api_import(self.gateway, self.operation, client=client)

        self.assertEqual(client.calls[0]["start_local"], datetime(2026, 6, 1, 10, 0))
        self.assertEqual(client.calls[0]["end_local"], datetime(2026, 6, 1, 18, 0))
        self.assertEqual(result["provider_from_local"], datetime(2026, 6, 1, 10, 0))
        self.assertEqual(result["provider_to_local"], datetime(2026, 6, 1, 18, 0))
        self.assertIn(
            "/flights/airports/iata/RFD/2026-06-01T10:00/2026-06-01T18:00",
            result["request_path_query"],
        )

    def test_current_operation_resolver_returns_previous_day_overnight_sort_after_midnight(self):
        self.operation.sort_date = date(2026, 6, 18)
        night_setting = next(
            setting for setting in self.settings.sort_settings if setting.sort_name == "night"
        )
        night_setting.sort_window_start_local = time(22, 0)
        night_setting.sort_window_end_local = time(4, 0)
        self.app.config["CURRENT_GATEWAY_LOCAL_DATETIME_OVERRIDE"] = datetime(2026, 6, 19, 0, 30)
        db.session.commit()

        selected_operation = current_sort_operation(self.gateway)

        self.assertEqual(selected_operation.id, self.operation.id)
        self.assertEqual(selected_operation.sort_date, date(2026, 6, 18))

    def test_flight_api_default_selection_uses_active_overnight_sort_after_midnight(self):
        self.operation.sort_date = date(2026, 6, 18)
        night_setting = next(
            setting for setting in self.settings.sort_settings if setting.sort_name == "night"
        )
        night_setting.sort_window_start_local = time(22, 0)
        night_setting.sort_window_end_local = time(4, 0)
        self.app.config["CURRENT_GATEWAY_LOCAL_DATETIME_OVERRIDE"] = datetime(2026, 6, 19, 0, 30)
        db.session.commit()
        client = FakeFlightClient({"arrivals": []})

        result = run_flight_api_import(self.gateway, client=client)

        self.assertEqual(result["operation"].id, self.operation.id)
        self.assertEqual(client.calls[0]["start_local"], datetime(2026, 6, 18, 22, 0))
        self.assertEqual(client.calls[0]["end_local"], datetime(2026, 6, 19, 4, 0))
        self.assertEqual(result["provider_from_local"], datetime(2026, 6, 18, 22, 0))
        self.assertEqual(result["provider_to_local"], datetime(2026, 6, 19, 4, 0))

    def test_rapidapi_path_uses_local_sort_lookup_window_not_utc(self):
        self.operation.sort_date = date(2026, 6, 18)
        night_setting = next(
            setting for setting in self.settings.sort_settings if setting.sort_name == "night"
        )
        night_setting.sort_window_start_local = time(22, 0)
        night_setting.sort_window_end_local = time(4, 0)
        db.session.commit()
        captured = {}

        class FakeResponse(_BufferedResponse):
            def __enter__(self):
                return self

            def __exit__(self, _exc_type, _exc, _tb):
                return False

            def _payload_bytes(self):
                return b'{"arrivals": [], "departures": []}'

        def fake_urlopen(request, timeout):
            captured["url"] = request.full_url
            return FakeResponse()

        previous = os.environ.get("AERODATABOX_API_KEY")
        original_urlopen = flight_api_service.urlopen
        os.environ["AERODATABOX_API_KEY"] = "RAPIDAPI-KEY"
        flight_api_service.urlopen = fake_urlopen
        try:
            run_flight_api_import(self.gateway, self.operation)
        finally:
            flight_api_service.urlopen = original_urlopen
            if previous is None:
                os.environ.pop("AERODATABOX_API_KEY", None)
            else:
                os.environ["AERODATABOX_API_KEY"] = previous

        parsed_url = urlparse(captured["url"])
        self.assertIn(
            "/flights/airports/iata/RFD/2026-06-18T22:00/2026-06-19T04:00",
            parsed_url.path,
        )
        self.assertNotIn("Z", parsed_url.path)
        self.assertNotIn("+00:00", parsed_url.path)
        self.assertNotIn("2026-06-19T03:00", parsed_url.path)
        self.assertNotIn("2026-06-19T09:00", parsed_url.path)

    def test_repeated_manual_polls_use_same_full_sort_lookup_window(self):
        self.operation.sort_date = date(2026, 6, 18)
        night_setting = next(
            setting for setting in self.settings.sort_settings if setting.sort_name == "night"
        )
        night_setting.sort_window_start_local = time(22, 0)
        night_setting.sort_window_end_local = time(4, 0)
        night_setting.polling_start_local = time(0, 30)
        night_setting.polling_end_local = time(2, 0)
        night_setting.ops_window_start_local = time(23, 0)
        night_setting.ops_window_end_local = time(3, 0)
        db.session.commit()
        client = FakeFlightClient({"arrivals": [], "departures": []})

        for poll_time in (
            datetime(2026, 6, 19, 5, 30, tzinfo=timezone.utc),
            datetime(2026, 6, 19, 6, 30, tzinfo=timezone.utc),
            datetime(2026, 6, 19, 7, 30, tzinfo=timezone.utc),
        ):
            run_flight_api_import(
                self.gateway,
                self.operation,
                client=client,
                now=poll_time,
            )

        self.assertEqual(len(client.calls), 3)
        for call in client.calls:
            self.assertEqual(call["start_local"], datetime(2026, 6, 18, 22, 0))
            self.assertEqual(call["end_local"], datetime(2026, 6, 19, 4, 0))

    def test_default_budget_preview_uses_tier_two_units_per_poll(self):
        context = sort_timeline_context(
            self.gateway,
            "2026-06",
            now=datetime(2026, 6, 1, 12, 0, tzinfo=timezone.utc),
        )

        self.assertEqual(context["summary"]["monthly_api_units"], 600)
        self.assertEqual(context["summary"]["units_per_poll"], 2)
        self.assertEqual(context["summary"]["monthly_poll_limit"], 300)

    def test_ups_only_filter_ignores_non_ups_flights(self):
        client = FakeFlightClient(
            {
                "arrivals": [
                    self._api_flight(number="5X999", call_sign="UPS999"),
                    self._api_flight(number="AA123", call_sign="AAL123", airline_icao="AAL", airline_iata="AA"),
                ]
            }
        )

        result = run_flight_api_import(self.gateway, self.operation, client=client)

        self.assertEqual(result["non_ups_ignored"], 1)
        self.assertEqual(len(result["review_items"]), 1)
        self.assertEqual(FlightApiReviewItem.query.count(), 1)
        self.assertEqual(FlightApiReviewItem.query.first().flight_number, "5X999")

    def test_ups_numeric_identity_variants_match_together(self):
        variants = ("UPS0673", "UPS673", "5X0673", "5X673", "0673", "673")

        for stored_number in variants:
            for provider_number in variants:
                with self.subTest(stored=stored_number, provider=provider_number):
                    SortDateMission.query.delete()
                    FlightApiReviewItem.query.delete()
                    db.session.commit()
                    mission = self._mission("arrival", stored_number)
                    db.session.add(mission)
                    db.session.commit()

                    result = run_flight_api_import(
                        self.gateway,
                        self.operation,
                        client=FakeFlightClient(
                            {
                                "arrivals": [
                                    self._api_flight(number=provider_number, call_sign="")
                                ]
                            }
                        ),
                    )

                    self.assertEqual(len(result["matched"]), 1)
                    self.assertEqual(result["matched"][0]["mission"].id, mission.id)
                    self.assertEqual(len(result["review_items"]), 0)

    def test_ups_provider_and_mission_padding_examples_match(self):
        examples = (
            ("5X673", "UPS673", "UPS0673"),
            ("5X673", "UPS673", "0673"),
            ("5X0673", "", "UPS673"),
            ("", "UPS673", "5X0673"),
            ("5X947", "UPS947", "UPS0947"),
            ("5X909", "UPS909", "0909"),
            ("5X853", "UPS853", "UPS0853"),
            ("5X616", "UPS616", "UPS0616"),
        )

        for provider_number, call_sign, mission_number in examples:
            with self.subTest(
                provider_number=provider_number,
                call_sign=call_sign,
                mission_number=mission_number,
            ):
                SortDateMission.query.delete()
                FlightApiReviewItem.query.delete()
                db.session.commit()
                mission = self._mission("arrival", mission_number)
                db.session.add(mission)
                db.session.commit()

                result = run_flight_api_import(
                    self.gateway,
                    self.operation,
                    client=FakeFlightClient(
                        {
                            "arrivals": [
                                self._api_flight(
                                    number=provider_number,
                                    call_sign=call_sign,
                                )
                            ]
                        }
                    ),
                )

                self.assertEqual(len(result["matched"]), 1)
                self.assertEqual(result["matched"][0]["mission"].id, mission.id)
                self.assertEqual(len(result["review_items"]), 0)

    def test_non_ups_same_number_does_not_match(self):
        mission = self._mission("arrival", "UPS0673")
        db.session.add(mission)
        db.session.commit()

        result = run_flight_api_import(
            self.gateway,
            self.operation,
            client=FakeFlightClient(
                {
                    "arrivals": [
                        self._api_flight(
                            number="AA0673",
                            call_sign="AAL673",
                            airline_icao="AAL",
                            airline_iata="AA",
                        )
                    ]
                }
            ),
        )

        self.assertEqual(len(result["matched"]), 0)
        self.assertEqual(len(result["review_items"]), 0)
        self.assertEqual(result["non_ups_ignored"], 1)

    def test_provider_number_blocks_callsign_match_when_numbers_differ(self):
        mission = self._mission("arrival", "673")
        db.session.add(mission)
        db.session.commit()

        result = run_flight_api_import(
            self.gateway,
            self.operation,
            client=FakeFlightClient(
                {
                    "arrivals": [
                        self._api_flight(number="5X999", call_sign="UPS0673")
                    ]
                }
            ),
        )

        self.assertEqual(len(result["matched"]), 0)
        self.assertEqual(len(result["review_items"]), 1)
        self.assertEqual(result["review_items"][0].review_reason, "no matching mission")
        self.assertEqual(
            result["review_items"][0].identity_warning,
            "Provider number/callsign mismatch",
        )

    def test_arrival_near_flight_number_mismatch_gets_clear_diagnostic(self):
        mission = self._mission("arrival", "UPS0755", origin="DFW")
        db.session.add(mission)
        db.session.commit()

        result = run_flight_api_import(
            self.gateway,
            self.operation,
            client=FakeFlightClient(
                {
                    "arrivals": [
                        self._api_flight(
                            number="5X 753",
                            call_sign="UPS753",
                            origin="DFW",
                            tail="N438UP",
                            status="Arrived",
                        )
                    ]
                }
            ),
        )

        db.session.refresh(mission)
        self.assertEqual(len(result["matched"]), 0)
        self.assertEqual(len(result["review_items"]), 1)
        self.assertEqual(
            result["review_items"][0].review_reason,
            "Provider has UPS0753 / 5X753, current mission is UPS0755 — flight number mismatch.",
        )
        self.assertIsNone(mission.assigned_tail_number)

    def test_arrival_exact_matches_suppress_same_origin_near_mismatch(self):
        mission_753 = self._mission("arrival", "UPS0753", origin="DFW")
        mission_755 = self._mission("arrival", "UPS0755", origin="DFW")
        db.session.add_all([mission_753, mission_755])
        db.session.commit()

        result = run_flight_api_import(
            self.gateway,
            self.operation,
            client=FakeFlightClient(
                {
                    "arrivals": [
                        self._api_flight(
                            number="5X 753",
                            call_sign="UPS753",
                            origin="DFW",
                            tail="N438UP",
                        ),
                        self._api_flight(
                            number="5X 755",
                            call_sign="UPS755",
                            origin="DFW",
                            tail="N755UP",
                        ),
                    ]
                }
            ),
        )

        matched_ids = {match["mission"].id for match in result["matched"]}
        db.session.refresh(mission_753)
        db.session.refresh(mission_755)
        self.assertEqual(matched_ids, {mission_753.id, mission_755.id})
        self.assertEqual(len(result["review_items"]), 0)
        self.assertEqual(mission_753.assigned_tail_number, "N438UP")
        self.assertEqual(mission_755.assigned_tail_number, "N755UP")

    def test_arrival_exact_match_has_no_near_mismatch_diagnostic(self):
        mission = self._mission("arrival", "UPS0753", origin="DFW")
        db.session.add(mission)
        db.session.commit()

        result = run_flight_api_import(
            self.gateway,
            self.operation,
            client=FakeFlightClient(
                {
                    "arrivals": [
                        self._api_flight(
                            number="5X 753",
                            call_sign="UPS753",
                            origin="DFW",
                            tail="N438UP",
                        )
                    ]
                }
            ),
        )

        db.session.refresh(mission)
        self.assertEqual(len(result["matched"]), 1)
        self.assertEqual(result["matched"][0]["mission"].id, mission.id)
        self.assertEqual(len(result["review_items"]), 0)
        self.assertEqual(mission.assigned_tail_number, "N438UP")

    def test_callsign_fallback_runs_only_when_provider_flight_is_missing(self):
        mission = self._mission("arrival", "UPS753")
        db.session.add(mission)
        db.session.commit()

        result = run_flight_api_import(
            self.gateway,
            self.operation,
            client=FakeFlightClient(
                {
                    "arrivals": [
                        self._api_flight(number="", call_sign="UPS753")
                    ]
                }
            ),
        )

        self.assertEqual(len(result["matched"]), 1)
        self.assertEqual(result["matched"][0]["mission"].id, mission.id)
        self.assertEqual(
            result["matched"][0]["api_flight"]["normalized_cores_tried"],
            ["0753"],
        )

    def test_provider_number_wins_when_callsign_matches_other_mission(self):
        provider_mission = self._mission("arrival", "0755")
        callsign_mission = self._mission("arrival", "UPS753")
        db.session.add_all([provider_mission, callsign_mission])
        db.session.commit()

        result = run_flight_api_import(
            self.gateway,
            self.operation,
            client=FakeFlightClient(
                {
                    "arrivals": [
                        self._api_flight(number="5X755", call_sign="UPS753")
                    ]
                }
            ),
        )

        self.assertEqual(len(result["matched"]), 1)
        self.assertEqual(result["matched"][0]["mission"].id, provider_mission.id)
        self.assertEqual(
            result["matched"][0]["api_flight"]["identity_warning"],
            "Provider number/callsign mismatch",
        )
        self.assertEqual(len(result["review_items"]), 0)

    def test_provider_priority_for_1075_when_callsign_differs(self):
        provider_mission = self._mission("arrival", "1075")
        callsign_mission = self._mission("arrival", "UPS1085")
        db.session.add_all([provider_mission, callsign_mission])
        db.session.commit()

        result = run_flight_api_import(
            self.gateway,
            self.operation,
            client=FakeFlightClient(
                {
                    "arrivals": [
                        self._api_flight(number="5X1075", call_sign="UPS1085")
                    ]
                }
            ),
        )

        self.assertEqual(len(result["matched"]), 1)
        self.assertEqual(result["matched"][0]["mission"].id, provider_mission.id)
        self.assertEqual(
            result["matched"][0]["api_flight"]["identity_warning"],
            "Provider number/callsign mismatch",
        )
        self.assertEqual(len(result["review_items"]), 0)

    def test_provider_priority_for_616_when_callsign_differs(self):
        provider_mission = self._mission("arrival", "UPS0616")
        callsign_mission = self._mission("arrival", "UPS0612")
        db.session.add_all([provider_mission, callsign_mission])
        db.session.commit()

        result = run_flight_api_import(
            self.gateway,
            self.operation,
            client=FakeFlightClient(
                {
                    "arrivals": [
                        self._api_flight(number="5X616", call_sign="UPS612")
                    ]
                }
            ),
        )

        self.assertEqual(len(result["matched"]), 1)
        self.assertEqual(result["matched"][0]["mission"].id, provider_mission.id)
        self.assertEqual(
            result["matched"][0]["api_flight"]["identity_warning"],
            "Provider number/callsign mismatch",
        )
        self.assertEqual(len(result["review_items"]), 0)

    def test_provider_priority_for_755_when_callsign_differs(self):
        provider_mission = self._mission("arrival", "UPS0755")
        callsign_mission = self._mission("arrival", "UPS0753")
        db.session.add_all([provider_mission, callsign_mission])
        db.session.commit()

        result = run_flight_api_import(
            self.gateway,
            self.operation,
            client=FakeFlightClient(
                {
                    "arrivals": [
                        self._api_flight(number="5X755", call_sign="UPS753")
                    ]
                }
            ),
        )

        self.assertEqual(len(result["matched"]), 1)
        self.assertEqual(result["matched"][0]["mission"].id, provider_mission.id)
        self.assertEqual(
            result["matched"][0]["api_flight"]["identity_warning"],
            "Provider number/callsign mismatch",
        )
        self.assertEqual(len(result["review_items"]), 0)

    def test_duplicate_callsign_key_stays_unmatched(self):
        db.session.add_all(
            [
                self._mission("arrival", "UPS0673"),
                self._mission("arrival", "5X673"),
            ]
        )
        db.session.commit()

        result = run_flight_api_import(
            self.gateway,
            self.operation,
            client=FakeFlightClient(
                {"arrivals": [self._api_flight(number="5X0673", call_sign="UPS673")]}
            ),
        )

        self.assertEqual(len(result["matched"]), 0)
        self.assertEqual(len(result["review_items"]), 1)
        self.assertEqual(result["review_items"][0].review_reason, "ambiguous flight number match")
        pending_items = pending_review_items_for_operation(self.operation)
        self.assertEqual(pending_items[0].review_reason, "ambiguous flight number match")

    def test_duplicate_callsign_fallback_key_stays_unmatched(self):
        db.session.add_all(
            [
                self._mission("arrival", "UPS0753"),
                self._mission("arrival", "5X753"),
            ]
        )
        db.session.commit()

        result = run_flight_api_import(
            self.gateway,
            self.operation,
            client=FakeFlightClient(
                {"arrivals": [self._api_flight(number="", call_sign="UPS753")]}
            ),
        )

        self.assertEqual(len(result["matched"]), 0)
        self.assertEqual(len(result["review_items"]), 1)
        self.assertEqual(result["review_items"][0].review_reason, "ambiguous callsign match")

    def test_unsupported_blank_ups_identity_stays_unmatched_with_reason(self):
        result = run_flight_api_import(
            self.gateway,
            self.operation,
            client=FakeFlightClient(
                {"arrivals": [self._api_flight(number="", call_sign="UPS")]}
            ),
        )

        self.assertEqual(len(result["matched"]), 0)
        self.assertEqual(len(result["review_items"]), 1)
        self.assertEqual(
            result["review_items"][0].review_reason,
            "unsupported/blank flight identity",
        )

    def test_matching_is_current_sort_only(self):
        other_operation = self._operation()
        other_operation.sort_date = date(2026, 6, 2)
        db.session.add(other_operation)
        db.session.flush()
        other_mission = self._mission("arrival", "UPS0673", sort_date_operation=other_operation)
        other_mission.sort_date = other_operation.sort_date
        db.session.add(other_mission)
        db.session.commit()

        result = run_flight_api_import(
            self.gateway,
            self.operation,
            client=FakeFlightClient(
                {"arrivals": [self._api_flight(number="5X673", call_sign="UPS673")]}
            ),
        )

        self.assertEqual(len(result["matched"]), 0)
        self.assertEqual(len(result["review_items"]), 1)
        self.assertEqual(result["review_items"][0].review_reason, "no matching mission")

    def test_master_schedule_is_not_edited_by_api_match(self):
        master_row = MasterFlightSchedule(
            gateway_id=self.gateway.id,
            gateway_code="RFD",
            sort_name="night",
            mission_type="arrival",
            wave="1",
            flight_number="UPS0947",
            origin="SDF",
            destination="RFD",
            active=True,
            active_days="monday",
            planned_time_local=time(2, 0),
            timezone="America/Chicago",
        )
        db.session.add(master_row)
        db.session.flush()
        mission = self._mission(
            "arrival",
            "UPS0947",
            master_flight_schedule_id=master_row.id,
            eta_datetime_utc=datetime(2026, 6, 1, 7, 0),
        )
        db.session.add(mission)
        db.session.commit()
        original_master_flight = master_row.flight_number
        original_master_time = master_row.planned_time_local

        result = run_flight_api_import(
            self.gateway,
            self.operation,
            client=FakeFlightClient(
                {"arrivals": [self._api_flight(number="5X947", call_sign="UPS947")]}
            ),
        )

        self.assertEqual(len(result["matched"]), 1)
        db.session.refresh(master_row)
        db.session.refresh(mission)
        self.assertEqual(MasterFlightSchedule.query.count(), 1)
        self.assertEqual(master_row.flight_number, original_master_flight)
        self.assertEqual(master_row.planned_time_local, original_master_time)
        self.assertEqual(mission.flight_number, "UPS0947")

    def test_zero_padded_api_match_does_not_overwrite_manual_arrived(self):
        mission = self._mission("arrival", "UPS0673", arrival_status="arrived")
        db.session.add(mission)
        db.session.commit()

        result = run_flight_api_import(
            self.gateway,
            self.operation,
            client=FakeFlightClient(
                {
                    "arrivals": [
                        self._api_flight(
                            number="5X673",
                            call_sign="UPS673",
                            runway_time="2026-06-01T02:30:00",
                            status="Arrived",
                        )
                    ]
                }
            ),
        )

        self.assertEqual(len(result["matched"]), 1)
        self.assertEqual(mission.arrival_status, "arrived")

    def test_import_result_includes_arrival_departure_count_diagnostics(self):
        arrival_mission = self._mission("arrival", "5X123")
        departure_mission = self._mission("departure", "5X456")
        db.session.add_all([arrival_mission, departure_mission])
        db.session.commit()
        client = FakeFlightClient(
            {
                "arrivals": [
                    self._api_flight(number="5X123", call_sign="UPS123"),
                    self._api_flight(number="5X999", call_sign="UPS999"),
                    self._api_flight(number="AA123", call_sign="AAL123", airline_icao="AAL", airline_iata="AA"),
                ],
                "departures": [
                    self._api_flight(
                        mission_type="departure",
                        number="5X456",
                        call_sign="UPS456",
                        origin="RFD",
                        destination="SDF",
                    ),
                    self._api_flight(
                        mission_type="departure",
                        number="DL456",
                        call_sign="DAL456",
                        airline_icao="DAL",
                        airline_iata="DL",
                        origin="RFD",
                        destination="ATL",
                    ),
                ],
            }
        )

        result = run_flight_api_import(self.gateway, self.operation, client=client)

        self.assertEqual(result["raw_arrivals_count"], 3)
        self.assertEqual(result["raw_departures_count"], 2)
        self.assertEqual(result["ups_arrivals_count"], 2)
        self.assertEqual(result["ups_departures_count"], 1)
        self.assertEqual(result["matched_arrivals_count"], 1)
        self.assertEqual(result["matched_departures_count"], 1)
        self.assertEqual(result["unmatched_arrivals_count"], 1)
        self.assertEqual(result["unmatched_departures_count"], 0)
        self.assertEqual(result["non_ups_ignored_arrivals_count"], 1)
        self.assertEqual(result["non_ups_ignored_departures_count"], 1)

    def test_departures_parse_into_diagnostics_for_matched_and_unmatched(self):
        departure_mission = self._mission("departure", "UPS0456")
        db.session.add(departure_mission)
        db.session.commit()

        result = run_flight_api_import(
            self.gateway,
            self.operation,
            client=FakeFlightClient(
                {
                    "departures": [
                        self._api_flight(
                            mission_type="departure",
                            number="5X456",
                            call_sign="UPS456",
                            origin="RFD",
                            destination="SDF",
                        ),
                        self._api_flight(
                            mission_type="departure",
                            number="5X999",
                            call_sign="UPS999",
                            origin="RFD",
                            destination="ONT",
                        ),
                    ]
                }
            ),
        )

        self.assertEqual(result["raw_departures_count"], 2)
        self.assertEqual(result["ups_departures_count"], 2)
        self.assertEqual(result["matched_departures_count"], 1)
        self.assertEqual(result["unmatched_departures_count"], 1)
        self.assertEqual(result["non_ups_ignored_departures_count"], 0)
        self.assertEqual(result["review_items"][0].mission_type, "departure")
        self.assertEqual(result["review_items"][0].review_reason, "no matching mission")

    def test_empty_provider_response_is_safe(self):
        result = run_flight_api_import(
            self.gateway,
            self.operation,
            client=FakeFlightClient({"arrivals": None, "departures": []}),
        )

        self.assertTrue(result["attempted"])
        self.assertEqual(len(result["matched"]), 0)
        self.assertEqual(len(result["review_items"]), 0)
        self.assertEqual(result["non_ups_ignored"], 0)

    def test_realish_nested_payload_shape_updates_matched_arrival(self):
        mission = self._mission("arrival", "5X321")
        db.session.add(mission)
        db.session.commit()

        result = run_flight_api_import(
            self.gateway,
            self.operation,
            client=FakeFlightClient(
                {
                    "data": {
                        "arrivals": [
                            {
                                "flight": {
                                    "iataNumber": "5X321",
                                    "icaoNumber": "UPS321",
                                    "airline": {"icao": "UPS", "iata": "5X"},
                                },
                                "departure": {"airport": "SDF"},
                                "arrival": {
                                    "airport": "RFD",
                                    "revisedTimeLocal": "2026-06-01 02:35",
                                    "runwayTimeLocal": "2026-06-01T02:40:00",
                                },
                                "aircraft": {"registration": "N321UP", "modelCode": "B763"},
                                "status": "Departed",
                            }
                        ]
                    }
                }
            ),
            now=datetime(2026, 6, 1, 7, 45, tzinfo=timezone.utc),
        )

        self.assertEqual(len(result["matched"]), 1)
        self.assertEqual(mission.eta_datetime_utc, datetime(2026, 6, 1, 7, 35))
        self.assertEqual(mission.api_runway_time_utc, datetime(2026, 6, 1, 7, 40))
        self.assertEqual(mission.api_status, API_STATUS_ON_GROUND)
        self.assertEqual(mission.api_status_raw, "Departed")
        self.assertEqual(mission.assigned_tail_number, "N321UP")
        self.assertEqual(mission.api_aircraft_model, "B763")

    def test_ups_filter_works_with_nested_flight_airline_shape(self):
        result = run_flight_api_import(
            self.gateway,
            self.operation,
            client=FakeFlightClient(
                {
                    "flights": [
                        {
                            "direction": "Arrival",
                            "flight": {
                                "iataNumber": "5X555",
                                "icaoNumber": "UPS555",
                                "airline": {"icao": "UPS", "iata": "5X"},
                            },
                            "arrival": {"airport": "RFD", "revisedTimeLocal": "2026-06-01T02:25:00"},
                            "departure": {"airport": "SDF"},
                        },
                        {
                            "direction": "Departure",
                            "flight": {
                                "iataNumber": "AA123",
                                "icaoNumber": "AAL123",
                                "airline": {"icao": "AAL", "iata": "AA"},
                            },
                        },
                    ]
                }
            ),
        )

        self.assertEqual(result["non_ups_ignored"], 1)
        self.assertEqual(len(result["review_items"]), 1)
        self.assertEqual(result["review_items"][0].flight_number, "5X555")

    def test_matched_arrival_updates_api_fields_without_overwriting_manual_truth(self):
        mission = self._mission(
            "arrival",
            "5X123",
            arrival_status="arrived",
            planned_datetime_local=datetime(2026, 6, 1, 2, 0),
            planned_datetime_utc=datetime(2026, 6, 1, 7, 0),
        )
        db.session.add(mission)
        db.session.commit()

        result = run_flight_api_import(
            self.gateway,
            self.operation,
            client=FakeFlightClient(
                {
                    "arrivals": [
                        self._api_flight(
                            revised_time="2026-06-01T02:25:00",
                            runway_time="2026-06-01T02:30:00",
                            status="Arrived",
                            tail="N123UP",
                            model="A300",
                        )
                    ]
                }
            ),
            now=datetime(2026, 6, 1, 7, 32, tzinfo=timezone.utc),
        )

        self.assertEqual(len(result["matched"]), 1)
        self.assertEqual(mission.eta_datetime_utc, datetime(2026, 6, 1, 7, 25))
        self.assertEqual(mission.eta_source, "api")
        self.assertEqual(mission.api_runway_time_utc, datetime(2026, 6, 1, 7, 30))
        self.assertEqual(mission.api_assumed_arrived_time_utc, datetime(2026, 6, 1, 7, 40))
        self.assertEqual(mission.api_status, API_STATUS_ON_GROUND)
        self.assertEqual(mission.api_status_raw, "Arrived")
        self.assertEqual(mission.assigned_tail_number, "N123UP")
        self.assertEqual(mission.api_aircraft_model, "A300")
        self.assertEqual(mission.arrival_status, "arrived")
        self.assertEqual(mission.planned_datetime_local, datetime(2026, 6, 1, 2, 0))
        self.assertEqual(mission.planned_datetime_utc, datetime(2026, 6, 1, 7, 0))

    def test_matched_arrival_does_not_overwrite_manual_tail(self):
        mission = self._mission(
            "arrival",
            "5X123",
            assigned_tail_number="NMANUAL",
            tail_source="manual",
        )
        db.session.add(mission)
        db.session.commit()

        result = run_flight_api_import(
            self.gateway,
            self.operation,
            client=FakeFlightClient(
                {
                    "arrivals": [
                        self._api_flight(
                            revised_time="2026-06-01T02:25:00",
                            runway_time="2026-06-01T02:30:00",
                            status="Arrived",
                            tail="N123UP",
                            model="A300",
                        )
                    ]
                }
            ),
            now=datetime(2026, 6, 1, 7, 32, tzinfo=timezone.utc),
        )

        self.assertEqual(len(result["matched"]), 1)
        self.assertEqual(mission.assigned_tail_number, "NMANUAL")
        self.assertEqual(mission.tail_source, "manual")
        self.assertEqual(mission.api_status_raw, "Arrived")
        self.assertEqual(mission.api_runway_time_utc, datetime(2026, 6, 1, 7, 30))

    def test_matched_arrival_does_not_overwrite_alp_tail(self):
        mission = self._mission(
            "arrival",
            "5X123",
            assigned_tail_number="NALPUP",
            tail_source="alp",
        )
        db.session.add(mission)
        db.session.commit()

        result = run_flight_api_import(
            self.gateway,
            self.operation,
            client=FakeFlightClient(
                {
                    "arrivals": [
                        self._api_flight(
                            revised_time="2026-06-01T02:25:00",
                            runway_time="2026-06-01T02:30:00",
                            status="Arrived",
                            tail="N123UP",
                            model="A300",
                        )
                    ]
                }
            ),
            now=datetime(2026, 6, 1, 7, 32, tzinfo=timezone.utc),
        )

        self.assertEqual(len(result["matched"]), 1)
        self.assertEqual(mission.assigned_tail_number, "NALPUP")
        self.assertEqual(mission.tail_source, "alp")
        self.assertEqual(mission.api_status_raw, "Arrived")
        self.assertEqual(mission.api_runway_time_utc, datetime(2026, 6, 1, 7, 30))

    def test_departure_match_does_not_overwrite_std_or_pull_times(self):
        mission = self._mission(
            "departure",
            "5X456",
            planned_datetime_local=datetime(2026, 6, 1, 3, 0),
            planned_datetime_utc=datetime(2026, 6, 1, 8, 0),
            pure_pull_time_local=time(1, 30),
            mix_pull_time_local=time(2, 0),
            destination="SDF",
            wave="2",
        )
        db.session.add(mission)
        db.session.commit()

        run_flight_api_import(
            self.gateway,
            self.operation,
            client=FakeFlightClient(
                {
                    "departures": [
                        self._api_flight(
                            mission_type="departure",
                            number="5X456",
                            call_sign="UPS456",
                            origin="RFD",
                            destination="SDF",
                            revised_time="2026-06-01T03:25:00",
                            status="Expected",
                            tail="N456UP",
                        )
                    ]
                }
            ),
        )

        self.assertEqual(mission.assigned_tail_number, "N456UP")
        self.assertEqual(mission.planned_datetime_local, datetime(2026, 6, 1, 3, 0))
        self.assertEqual(mission.planned_datetime_utc, datetime(2026, 6, 1, 8, 0))
        self.assertEqual(mission.pure_pull_time_local, time(1, 30))
        self.assertEqual(mission.mix_pull_time_local, time(2, 0))
        self.assertEqual(mission.destination, "SDF")
        self.assertEqual(mission.wave, "2")

    def test_api_departure_examples_match_by_flight_number_and_fill_tails(self):
        missions = [
            self._mission("departure", "UPS0910", destination="SDF"),
            self._mission("departure", "UPS0856", destination="ONT"),
            self._mission("departure", "0928", destination="PHX"),
            self._mission("departure", "UPS0637", destination="DFW"),
        ]
        db.session.add_all(missions)
        db.session.commit()

        result = run_flight_api_import(
            self.gateway,
            self.operation,
            client=FakeFlightClient(
                {
                    "departures": [
                        self._api_flight(
                            mission_type="departure",
                            number="5X910",
                            call_sign="UPS910",
                            destination="SDF",
                            tail="N910UP",
                        ),
                        self._api_flight(
                            mission_type="departure",
                            number="856",
                            call_sign="",
                            destination="ONT",
                            tail="N856UP",
                        ),
                        self._api_flight(
                            mission_type="departure",
                            number="5X928",
                            call_sign="UPS928",
                            destination="PHX",
                            tail="N928UP",
                        ),
                        self._api_flight(
                            mission_type="departure",
                            number="UPS637",
                            call_sign="UPS637",
                            destination="DFW",
                            tail="N637UP",
                        ),
                    ]
                }
            ),
        )

        self.assertEqual(result["matched_departures_count"], 4)
        self.assertEqual(len(result["review_items"]), 0)
        self.assertEqual(missions[0].assigned_tail_number, "N910UP")
        self.assertEqual(missions[1].assigned_tail_number, "N856UP")
        self.assertEqual(missions[2].assigned_tail_number, "N928UP")
        self.assertEqual(missions[3].assigned_tail_number, "N637UP")
        self.assertTrue(all(mission.tail_source == "api" for mission in missions))

    def test_departure_match_uses_callsign_as_alternate_flight_source(self):
        mission = self._mission("departure", "UPS0637", destination="DFW")
        db.session.add(mission)
        db.session.commit()

        result = run_flight_api_import(
            self.gateway,
            self.operation,
            client=FakeFlightClient(
                {
                    "departures": [
                        self._api_flight(
                            mission_type="departure",
                            number="",
                            call_sign="UPS637",
                            destination="DFW",
                            tail="N637UP",
                        )
                    ]
                }
            ),
        )

        self.assertEqual(len(result["matched"]), 1)
        self.assertEqual(result["matched"][0]["mission"].id, mission.id)
        self.assertEqual(result["matched"][0]["match_diagnostic"], "matched by callsign")
        self.assertEqual(mission.assigned_tail_number, "N637UP")
        self.assertEqual(len(result["review_items"]), 0)

    def test_departure_provider_number_blocks_disagreeing_callsign_match(self):
        provider_mission = self._mission("departure", "UPS0616", destination="DFW")
        callsign_mission = self._mission("departure", "UPS0612", destination="DFW")
        db.session.add_all([provider_mission, callsign_mission])
        db.session.commit()

        result = run_flight_api_import(
            self.gateway,
            self.operation,
            client=FakeFlightClient(
                {
                    "departures": [
                        self._api_flight(
                            mission_type="departure",
                            number="5X616",
                            call_sign="UPS612",
                            destination="DFW",
                            tail="N616UP",
                        )
                    ]
                }
            ),
        )

        self.assertEqual(len(result["matched"]), 1)
        self.assertEqual(result["matched"][0]["mission"].id, provider_mission.id)
        self.assertEqual(provider_mission.assigned_tail_number, "N616UP")
        self.assertIsNone(callsign_mission.assigned_tail_number)
        self.assertEqual(
            result["matched"][0]["api_flight"]["identity_warning"],
            "Provider number/callsign mismatch",
        )

    def test_departure_provider_number_without_match_does_not_fallback_to_callsign(self):
        callsign_mission = self._mission("departure", "UPS0612", destination="DFW")
        db.session.add(callsign_mission)
        db.session.commit()

        result = run_flight_api_import(
            self.gateway,
            self.operation,
            client=FakeFlightClient(
                {
                    "departures": [
                        self._api_flight(
                            mission_type="departure",
                            number="5X616",
                            call_sign="UPS612",
                            destination="DFW",
                            tail="N616UP",
                        )
                    ]
                }
            ),
        )

        self.assertEqual(len(result["matched"]), 0)
        self.assertIsNone(callsign_mission.assigned_tail_number)
        self.assertEqual(result["review_items"][0].review_reason, "no matching mission")
        self.assertEqual(
            result["review_items"][0].identity_warning,
            "Provider number/callsign mismatch",
        )

    def test_departure_match_does_not_overwrite_master_or_manual_tail(self):
        master_row = MasterFlightSchedule(
            gateway_id=self.gateway.id,
            gateway_code="RFD",
            sort_name="night",
            mission_type="departure",
            wave="1",
            flight_number="UPS0910",
            origin="RFD",
            destination="SDF",
            active=True,
            active_days="monday",
            planned_time_local=time(2, 0),
            timezone="America/Chicago",
            pure_pull_time_local=time(0, 30),
        )
        mission = self._mission(
            "departure",
            "UPS0910",
            master_flight_schedule_id=1,
            assigned_tail_number="NMANUAL",
            tail_source="manual",
        )
        db.session.add_all([master_row, mission])
        db.session.commit()

        result = run_flight_api_import(
            self.gateway,
            self.operation,
            client=FakeFlightClient(
                {
                    "departures": [
                        self._api_flight(
                            mission_type="departure",
                            number="5X910",
                            call_sign="UPS910",
                            destination="SDF",
                            tail="N910UP",
                        )
                    ]
                }
            ),
        )

        db.session.refresh(master_row)
        self.assertEqual(len(result["matched"]), 1)
        self.assertEqual(mission.assigned_tail_number, "NMANUAL")
        self.assertEqual(mission.tail_source, "manual")
        self.assertEqual(master_row.flight_number, "UPS0910")
        self.assertEqual(master_row.planned_time_local, time(2, 0))
        self.assertEqual(master_row.pure_pull_time_local, time(0, 30))

    def test_departure_api_owned_tail_can_update(self):
        mission = self._mission(
            "departure",
            "UPS0910",
            assigned_tail_number="NOLDUP",
            tail_source="api",
        )
        db.session.add(mission)
        db.session.commit()

        run_flight_api_import(
            self.gateway,
            self.operation,
            client=FakeFlightClient(
                {
                    "departures": [
                        self._api_flight(
                            mission_type="departure",
                            number="5X910",
                            call_sign="UPS910",
                            destination="SDF",
                            tail="N910UP",
                        )
                    ]
                }
            ),
        )

        self.assertEqual(mission.assigned_tail_number, "N910UP")
        self.assertEqual(mission.tail_source, "api")

    def test_departure_destination_mismatch_stays_unmatched(self):
        mission = self._mission("departure", "UPS0910", destination="SDF")
        db.session.add(mission)
        db.session.commit()

        result = run_flight_api_import(
            self.gateway,
            self.operation,
            client=FakeFlightClient(
                {
                    "departures": [
                        self._api_flight(
                            mission_type="departure",
                            number="5X910",
                            call_sign="UPS910",
                            destination="ONT",
                        )
                    ]
                }
            ),
        )

        self.assertEqual(len(result["matched"]), 0)
        self.assertEqual(len(result["review_items"]), 1)
        self.assertEqual(result["review_items"][0].review_reason, "destination mismatch")
        self.assertEqual(result["departure_match_audit"][0]["current_flight_key"], "0910")
        self.assertTrue(result["departure_match_audit"][0]["api_candidate_found"])
        self.assertFalse(result["departure_match_audit"][0]["matched"])
        self.assertEqual(result["departure_match_audit"][0]["reason"], "destination mismatch")
        self.assertIsNone(mission.assigned_tail_number)

    def test_departure_time_mismatch_stays_unmatched(self):
        mission = self._mission(
            "departure",
            "UPS0910",
            destination="SDF",
            planned_datetime_local=datetime(2026, 6, 1, 2, 0),
            planned_datetime_utc=datetime(2026, 6, 1, 7, 0),
        )
        db.session.add(mission)
        db.session.commit()

        result = run_flight_api_import(
            self.gateway,
            self.operation,
            client=FakeFlightClient(
                {
                    "departures": [
                        self._api_flight(
                            mission_type="departure",
                            number="5X910",
                            call_sign="UPS910",
                            destination="SDF",
                            revised_time="2026-06-01T11:00:00",
                        )
                    ]
                }
            ),
        )

        self.assertEqual(len(result["matched"]), 0)
        self.assertEqual(len(result["review_items"]), 1)
        self.assertEqual(result["review_items"][0].review_reason, "departure time mismatch")
        self.assertEqual(result["departure_match_audit"][0]["reason"], "departure time mismatch")
        self.assertEqual(result["departure_match_audit"][0]["minute_difference"], 540)
        self.assertEqual(result["departure_match_audit"][0]["time_tolerance_minutes"], 480)
        self.assertFalse(result["departure_match_audit"][0]["inside_departure_match_window"])
        self.assertIsNone(mission.assigned_tail_number)

    def test_departure_provider_utc_time_matching_local_schedule_does_not_mismatch(self):
        mission = self._mission(
            "departure",
            "UPS0910",
            destination="SDF",
            planned_datetime_local=datetime(2026, 6, 1, 23, 30),
            planned_datetime_utc=datetime(2026, 6, 1, 4, 30),
        )
        db.session.add(mission)
        db.session.commit()

        result = run_flight_api_import(
            self.gateway,
            self.operation,
            client=FakeFlightClient(
                {
                    "departures": [
                        self._api_flight(
                            mission_type="departure",
                            number="5X910",
                            call_sign="UPS910",
                            destination="SDF",
                            revised_time="2026-06-02T04:30:00+00:00",
                            tail="N910UP",
                        )
                    ]
                }
            ),
        )

        self.assertEqual(result["matched_departures_count"], 1)
        self.assertEqual(result["matched"][0]["mission"].id, mission.id)
        self.assertEqual(result["departure_match_audit"][0]["minute_difference"], 0)
        self.assertTrue(result["departure_match_audit"][0]["inside_departure_match_window"])
        self.assertEqual(
            result["api_ups_departures"][0]["scheduled_time_local"],
            datetime(2026, 6, 1, 23, 30),
        )
        self.assertEqual(
            result["api_ups_departures"][0]["departure_time_local"],
            datetime(2026, 6, 1, 23, 30),
        )
        self.assertEqual(result["api_ups_departures"][0]["unmatched_reason"], "")
        self.assertEqual(len(result["review_items"]), 0)

    def test_departure_provider_utc_time_offset_still_flags_mismatch(self):
        mission = self._mission(
            "departure",
            "UPS0910",
            destination="SDF",
            planned_datetime_local=datetime(2026, 6, 1, 23, 30),
            planned_datetime_utc=datetime(2026, 6, 1, 4, 30),
        )
        db.session.add(mission)
        db.session.commit()

        result = run_flight_api_import(
            self.gateway,
            self.operation,
            client=FakeFlightClient(
                {
                    "departures": [
                        self._api_flight(
                            mission_type="departure",
                            number="5X910",
                            call_sign="UPS910",
                            destination="SDF",
                            revised_time="2026-06-02T13:00:00+00:00",
                            tail="N910UP",
                        )
                    ]
                }
            ),
        )

        self.assertEqual(len(result["matched"]), 0)
        self.assertEqual(len(result["review_items"]), 1)
        self.assertEqual(result["review_items"][0].review_reason, "departure time mismatch")
        self.assertEqual(result["departure_match_audit"][0]["reason"], "departure time mismatch")
        self.assertEqual(result["departure_match_audit"][0]["minute_difference"], 510)
        self.assertFalse(result["departure_match_audit"][0]["inside_departure_match_window"])
        self.assertEqual(
            result["api_ups_departures"][0]["scheduled_time_local"],
            datetime(2026, 6, 1, 23, 30),
        )
        self.assertEqual(
            result["api_ups_departures"][0]["departure_time_local"],
            datetime(2026, 6, 2, 8, 0),
        )

    def test_departure_overnight_provider_time_uses_local_operation_date(self):
        mission = self._mission(
            "departure",
            "UPS0637",
            destination="DFW",
            planned_datetime_local=datetime(2026, 6, 19, 0, 30),
            planned_datetime_utc=datetime(2026, 6, 18, 0, 30),
        )
        db.session.add(mission)
        db.session.commit()

        result = run_flight_api_import(
            self.gateway,
            self.operation,
            client=FakeFlightClient(
                {
                    "departures": [
                        self._api_flight(
                            mission_type="departure",
                            number="UPS637",
                            call_sign="UPS637",
                            destination="DFW",
                            revised_time="2026-06-19T05:30:00+00:00",
                            tail="N637UP",
                        )
                    ]
                }
            ),
        )

        self.assertEqual(result["matched_departures_count"], 1)
        self.assertEqual(result["matched"][0]["mission"].id, mission.id)
        self.assertEqual(result["departure_match_audit"][0]["minute_difference"], 0)
        self.assertTrue(result["departure_match_audit"][0]["inside_departure_match_window"])
        self.assertEqual(mission.assigned_tail_number, "N637UP")

    def test_departure_seven_to_eight_hours_out_matches_and_fills_tail(self):
        mission = self._mission(
            "departure",
            "UPS0910",
            destination="SDF",
            planned_datetime_local=datetime(2026, 6, 1, 9, 45),
            planned_datetime_utc=datetime(2026, 6, 1, 14, 45),
        )
        db.session.add(mission)
        db.session.commit()

        result = run_flight_api_import(
            self.gateway,
            self.operation,
            client=FakeFlightClient(
                {
                    "departures": [
                        self._api_flight(
                            mission_type="departure",
                            number="5X910",
                            call_sign="UPS910",
                            destination="SDF",
                            revised_time="2026-06-01T02:00:00",
                            tail="N910UP",
                        )
                    ]
                }
            ),
        )

        self.assertEqual(result["matched_departures_count"], 1)
        self.assertEqual(result["matched"][0]["mission"].id, mission.id)
        self.assertEqual(mission.assigned_tail_number, "N910UP")
        self.assertEqual(result["departure_match_audit"][0]["minute_difference"], 465)
        self.assertEqual(result["departure_match_audit"][0]["time_tolerance_minutes"], 480)
        self.assertTrue(result["departure_match_audit"][0]["inside_departure_match_window"])
        self.assertTrue(result["api_ups_departures"][0]["inside_departure_match_window"])
        self.assertEqual(len(result["review_items"]), 0)

    def test_departure_matching_still_rejects_non_ups_flights(self):
        mission = self._mission(
            "departure",
            "UPS0910",
            destination="SDF",
            planned_datetime_local=datetime(2026, 6, 1, 9, 45),
            planned_datetime_utc=datetime(2026, 6, 1, 14, 45),
        )
        db.session.add(mission)
        db.session.commit()

        result = run_flight_api_import(
            self.gateway,
            self.operation,
            client=FakeFlightClient(
                {
                    "departures": [
                        self._api_flight(
                            mission_type="departure",
                            number="5X910",
                            call_sign="AAL910",
                            airline_icao="AAL",
                            airline_iata="AA",
                            destination="SDF",
                            revised_time="2026-06-01T02:00:00",
                            tail="N910UP",
                        )
                    ]
                }
            ),
        )

        self.assertEqual(result["raw_departures_count"], 1)
        self.assertEqual(result["ups_departures_count"], 0)
        self.assertEqual(result["non_ups_ignored_departures_count"], 1)
        self.assertEqual(result["matched_departures_count"], 0)
        self.assertEqual(len(result["review_items"]), 0)
        self.assertIsNone(mission.assigned_tail_number)

    def test_departure_destination_time_cannot_identify_even_one_candidate(self):
        mission = self._mission(
            "departure",
            "UPS0910",
            destination="SDF",
            planned_datetime_local=datetime(2026, 6, 1, 2, 0),
            planned_datetime_utc=datetime(2026, 6, 1, 7, 0),
        )
        db.session.add(mission)
        db.session.commit()

        result = run_flight_api_import(
            self.gateway,
            self.operation,
            client=FakeFlightClient(
                {
                    "departures": [
                        self._api_flight(
                            mission_type="departure",
                            number="",
                            call_sign="",
                            destination="SDF",
                            revised_time="2026-06-01T02:10:00",
                            tail="N910UP",
                        )
                    ]
                }
            ),
        )

        self.assertEqual(result["matched"], [])
        self.assertIsNone(mission.assigned_tail_number)
        self.assertEqual(len(result["review_items"]), 1)
        self.assertEqual(result["review_items"][0].review_reason, "unsupported/blank flight identity")

    def test_departure_destination_time_fallback_stays_unmatched_when_ambiguous(self):
        first = self._mission(
            "departure",
            "UPS0910",
            destination="SDF",
            planned_datetime_local=datetime(2026, 6, 1, 2, 0),
            planned_datetime_utc=datetime(2026, 6, 1, 7, 0),
        )
        second = self._mission(
            "departure",
            "UPS0856",
            destination="SDF",
            planned_datetime_local=datetime(2026, 6, 1, 2, 30),
            planned_datetime_utc=datetime(2026, 6, 1, 7, 30),
        )
        db.session.add_all([first, second])
        db.session.commit()

        result = run_flight_api_import(
            self.gateway,
            self.operation,
            client=FakeFlightClient(
                {
                    "departures": [
                        self._api_flight(
                            mission_type="departure",
                            number="",
                            call_sign="",
                            destination="SDF",
                            revised_time="2026-06-01T02:10:00",
                        )
                    ]
                }
            ),
        )

        self.assertEqual(len(result["matched"]), 0)
        self.assertEqual(len(result["review_items"]), 1)
        self.assertEqual(
            result["review_items"][0].review_reason,
            "unsupported/blank flight identity",
        )
        self.assertEqual(
            result["api_ups_departures"][0]["unmatched_reason"],
            "unsupported/blank flight identity",
        )

    def test_departure_matching_is_current_sort_operation_only(self):
        other_operation = self._operation()
        other_operation.sort_date = date(2026, 6, 2)
        db.session.add(other_operation)
        db.session.flush()
        other_mission = self._mission(
            "departure",
            "UPS0910",
            sort_date_operation=other_operation,
            sort_date=other_operation.sort_date,
        )
        db.session.add(other_mission)
        db.session.commit()

        result = run_flight_api_import(
            self.gateway,
            self.operation,
            client=FakeFlightClient(
                {
                    "departures": [
                        self._api_flight(
                            mission_type="departure",
                            number="5X910",
                            call_sign="UPS910",
                            destination="SDF",
                            tail="N910UP",
                        )
                    ]
                }
            ),
        )

        self.assertEqual(len(result["matched"]), 0)
        self.assertEqual(len(result["review_items"]), 1)
        self.assertEqual(other_mission.assigned_tail_number, None)

    def test_departure_match_audit_reports_missing_provider_candidate(self):
        mission = self._mission("departure", "UPS0910", destination="SDF")
        db.session.add(mission)
        db.session.commit()

        result = run_flight_api_import(
            self.gateway,
            self.operation,
            client=FakeFlightClient({"departures": []}),
        )

        self.assertEqual(result["matched_departures_count"], 0)
        self.assertEqual(result["api_ups_departures"], [])
        self.assertEqual(result["departure_match_audit"][0]["current_flight_key"], "0910")
        self.assertFalse(result["departure_match_audit"][0]["api_candidate_found"])
        self.assertEqual(
            result["departure_match_audit"][0]["reason"],
            "provider did not return this departure",
        )

    def test_departure_match_audit_reports_parser_candidate_gap(self):
        mission = self._mission("departure", "UPS0910", destination="SDF")
        db.session.add(mission)
        db.session.commit()

        result = run_flight_api_import(
            self.gateway,
            self.operation,
            client=FakeFlightClient(
                {
                    "departures": [
                        self._api_flight(
                            mission_type="departure",
                            number="AA910",
                            call_sign="AAL910",
                            airline_icao="AAL",
                            airline_iata="AA",
                            destination="SDF",
                        )
                    ]
                }
            ),
        )

        self.assertEqual(result["raw_departures_count"], 1)
        self.assertEqual(result["ups_departures_count"], 0)
        self.assertEqual(
            result["departure_match_audit"][0]["reason"],
            "parser did not produce departure candidate",
        )

    def test_departure_match_audit_reports_tail_update_states(self):
        blank_tail = self._mission("departure", "UPS0910", destination="SDF")
        manual_tail = self._mission(
            "departure",
            "UPS0856",
            destination="ONT",
            assigned_tail_number="NMANUAL",
            tail_source="manual",
        )
        api_tail = self._mission(
            "departure",
            "UPS0928",
            destination="PHX",
            assigned_tail_number="NOLDUP",
            tail_source="api",
        )
        no_api_tail = self._mission("departure", "UPS0637", destination="DFW")
        db.session.add_all([blank_tail, manual_tail, api_tail, no_api_tail])
        db.session.commit()

        result = run_flight_api_import(
            self.gateway,
            self.operation,
            client=FakeFlightClient(
                {
                    "departures": [
                        self._api_flight(
                            mission_type="departure",
                            number="5X910",
                            call_sign="UPS910",
                            destination="SDF",
                            tail="N910UP",
                        ),
                        self._api_flight(
                            mission_type="departure",
                            number="5X856",
                            call_sign="UPS856",
                            destination="ONT",
                            tail="N856UP",
                        ),
                        self._api_flight(
                            mission_type="departure",
                            number="5X928",
                            call_sign="UPS928",
                            destination="PHX",
                            tail="N928UP",
                        ),
                        self._api_flight(
                            mission_type="departure",
                            number="5X637",
                            call_sign="UPS637",
                            destination="DFW",
                            tail="",
                        ),
                    ]
                }
            ),
        )

        audit_by_key = {
            row["current_flight_key"]: row for row in result["departure_match_audit"]
        }
        self.assertEqual(audit_by_key["0910"]["tail_update_reason"], "tail updated")
        self.assertEqual(blank_tail.assigned_tail_number, "N910UP")
        self.assertEqual(
            audit_by_key["0856"]["tail_update_reason"],
            "tail update blocked because current tail is manual/non-API",
        )
        self.assertEqual(manual_tail.assigned_tail_number, "NMANUAL")
        self.assertEqual(
            audit_by_key["0928"]["tail_update_reason"],
            "API-owned tail refreshed",
        )
        self.assertEqual(api_tail.assigned_tail_number, "N928UP")
        self.assertEqual(
            audit_by_key["0637"]["tail_update_reason"],
            "matched but no API tail/registration available",
        )
        self.assertIsNone(no_api_tail.assigned_tail_number)

    def test_departure_match_audit_handles_midnight_time_comparison(self):
        mission = self._mission(
            "departure",
            "UPS0637",
            destination="DFW",
            planned_datetime_local=datetime(2026, 6, 2, 0, 30),
            planned_datetime_utc=datetime(2026, 6, 2, 5, 30),
        )
        db.session.add(mission)
        db.session.commit()

        result = run_flight_api_import(
            self.gateway,
            self.operation,
            client=FakeFlightClient(
                {
                    "departures": [
                        self._api_flight(
                            mission_type="departure",
                            number="UPS637",
                            call_sign="UPS637",
                            destination="DFW",
                            revised_time="2026-06-02T00:20:00",
                            tail="N637UP",
                        )
                    ]
                }
            ),
        )

        self.assertEqual(result["matched_departures_count"], 1)
        self.assertEqual(result["departure_match_audit"][0]["minute_difference"], 10)
        self.assertEqual(result["departure_match_audit"][0]["time_tolerance_minutes"], 480)
        self.assertTrue(result["departure_match_audit"][0]["inside_departure_match_window"])
        self.assertEqual(mission.assigned_tail_number, "N637UP")

    def test_api_status_mapping(self):
        scheduled = {"api_status_raw": "Expected", "runway_time_utc": None}
        in_air = {"api_status_raw": "En Route", "runway_time_utc": None}
        on_ground = {
            "api_status_raw": "Arrived",
            "runway_time_utc": datetime(2026, 6, 1, 7, 30),
        }

        self.assertEqual(map_api_status(scheduled, self.settings), API_STATUS_SCHEDULED)
        self.assertEqual(map_api_status(in_air, self.settings), API_STATUS_IN_AIR)
        self.assertEqual(
            map_api_status(
                on_ground,
                self.settings,
                now=datetime(2026, 6, 1, 7, 31, tzinfo=timezone.utc),
            ),
            API_STATUS_ON_GROUND,
        )
        self.assertEqual(
            map_api_status(
                on_ground,
                self.settings,
                now=datetime(2026, 6, 1, 7, 41, tzinfo=timezone.utc),
            ),
            API_STATUS_ASSUMED_ARRIVED,
        )

    def test_block_in_estimate_uses_runway_time_plus_taxi_minutes(self):
        self.settings.taxi_to_ramp_minutes = 12
        normalized = {
            "mission_type": "arrival",
            "runway_time_utc": datetime(2026, 6, 1, 7, 30),
            "revised_time_utc": datetime(2026, 6, 1, 7, 25),
            "scheduled_time_utc": datetime(2026, 6, 1, 7, 0),
            "api_status_raw": "Arrived",
        }

        self.assertEqual(
            flight_api_operational_time_utc(normalized, self.settings),
            datetime(2026, 6, 1, 7, 42),
        )
        self.assertEqual(
            map_api_status(
                normalized,
                self.settings,
                now=datetime(2026, 6, 1, 7, 41, tzinfo=timezone.utc),
            ),
            API_STATUS_ON_GROUND,
        )
        self.assertEqual(
            map_api_status(
                normalized,
                self.settings,
                now=datetime(2026, 6, 1, 7, 42, tzinfo=timezone.utc),
            ),
            API_STATUS_ASSUMED_ARRIVED,
        )

    def test_rfd_local_time_display_includes_overnight_date_context(self):
        self.assertEqual(
            format_flight_api_local_time(
                datetime(2026, 6, 19, 4, 4),
                self.gateway,
            ),
            "23:04 Local Jun 18",
        )

    def test_manual_unloaded_is_not_overwritten(self):
        mission = self._mission("arrival", "5X123", arrival_status="unloaded")
        db.session.add(mission)
        db.session.commit()

        run_flight_api_import(
            self.gateway,
            self.operation,
            client=FakeFlightClient({"arrivals": [self._api_flight(status="En Route")]}),
        )

        self.assertEqual(mission.arrival_status, "unloaded")
        self.assertEqual(mission.api_status, API_STATUS_IN_AIR)

    def test_unmatched_ups_creates_review_item_and_ignore_prevents_reappearing(self):
        payload = {"arrivals": [self._api_flight(number="5X777", call_sign="UPS777")]}
        first = run_flight_api_import(self.gateway, self.operation, client=FakeFlightClient(payload))
        review_item = first["review_items"][0]

        ignore_review_item(review_item)
        db.session.commit()
        second = run_flight_api_import(self.gateway, self.operation, client=FakeFlightClient(payload))

        self.assertEqual(review_item.review_status, "ignored")
        self.assertEqual(second["ignored_count"], 1)
        self.assertEqual(len(second["review_items"]), 0)
        self.assertEqual(
            FlightApiReviewItem.query.filter_by(review_status="pending").count(),
            0,
        )

        future_operation = self._operation()
        future_operation.sort_date = date(2026, 6, 2)
        db.session.add(future_operation)
        db.session.commit()
        future = run_flight_api_import(self.gateway, future_operation, client=FakeFlightClient(payload))

        self.assertEqual(len(future["review_items"]), 1)
        self.assertEqual(future["review_items"][0].sort_date_operation_id, future_operation.id)

    def test_successful_poll_replaces_current_sort_active_unmatched_queue(self):
        self._review_item(flight_number="5X111", call_sign="UPS111")
        db.session.commit()

        result = run_flight_api_import(
            self.gateway,
            self.operation,
            client=FakeFlightClient(
                {"arrivals": [self._api_flight(number="5X222", call_sign="UPS222")]}
            ),
        )

        self.assertTrue(result["review_queue_replaced"])
        self.assertEqual(result["replaced_review_count"], 1)
        pending_items = pending_review_items_for_operation(self.operation)
        self.assertEqual(len(pending_items), 1)
        self.assertEqual(pending_items[0].flight_number, "5X222")
        self.assertEqual(
            FlightApiReviewItem.query.filter_by(
                sort_date_operation_id=self.operation.id,
                flight_number="5X111",
                review_status="pending",
            ).count(),
            0,
        )

    def test_stale_unmatched_item_removed_when_later_matches(self):
        mission = self._mission("arrival", "UPS1075")
        self._review_item(flight_number="5X1075", call_sign="UPS1085")
        db.session.add(mission)
        db.session.commit()

        result = run_flight_api_import(
            self.gateway,
            self.operation,
            client=FakeFlightClient(
                {"arrivals": [self._api_flight(number="5X1075", call_sign="UPS1085")]}
            ),
        )

        self.assertEqual(len(result["matched"]), 1)
        self.assertEqual(result["matched"][0]["mission"].id, mission.id)
        self.assertEqual(len(result["review_items"]), 0)
        self.assertEqual(pending_review_items_for_operation(self.operation), [])

    def test_ignored_item_stays_suppressed_after_successful_queue_refresh(self):
        payload = {"arrivals": [self._api_flight(number="5X888", call_sign="UPS888")]}
        review_item = run_flight_api_import(
            self.gateway,
            self.operation,
            client=FakeFlightClient(payload),
        )["review_items"][0]
        ignore_review_item(review_item)
        db.session.commit()

        result = run_flight_api_import(self.gateway, self.operation, client=FakeFlightClient(payload))

        self.assertEqual(result["ignored_count"], 1)
        self.assertEqual(result["suppressed_review_count"], 1)
        self.assertEqual(len(result["review_items"]), 0)
        db.session.refresh(review_item)
        self.assertEqual(review_item.review_status, "ignored")
        self.assertEqual(pending_review_items_for_operation(self.operation), [])

    def test_accepted_item_stays_suppressed_after_successful_queue_refresh(self):
        payload = {"arrivals": [self._api_flight(number="5X889", call_sign="UPS889")]}
        review_item = run_flight_api_import(
            self.gateway,
            self.operation,
            client=FakeFlightClient(payload),
        )["review_items"][0]
        accept_review_item(review_item, self.settings)
        db.session.commit()

        result = run_flight_api_import(self.gateway, self.operation, client=FakeFlightClient(payload))

        self.assertEqual(result["ignored_count"], 0)
        self.assertEqual(len(result["matched"]), 1)
        self.assertEqual(len(result["review_items"]), 0)
        db.session.refresh(review_item)
        self.assertEqual(review_item.review_status, "accepted")
        self.assertEqual(pending_review_items_for_operation(self.operation), [])

    def test_failed_provider_poll_does_not_wipe_existing_review_queue(self):
        existing_item = self._review_item(flight_number="5X333", call_sign="UPS333")
        db.session.commit()

        result = run_flight_api_import(
            self.gateway,
            self.operation,
            client=ErrorFlightClient("Provider returned 403 Forbidden."),
        )

        self.assertTrue(result["provider_error"])
        self.assertEqual(db.session.get(FlightApiReviewItem, existing_item.id).review_status, "pending")
        self.assertEqual(pending_review_items_for_operation(self.operation)[0].flight_number, "5X333")

    def test_provider_flight_number_is_primary_when_callsign_has_no_match(self):
        mission = self._mission("arrival", "UPS1075")
        db.session.add(mission)
        db.session.commit()

        result = run_flight_api_import(
            self.gateway,
            self.operation,
            client=FakeFlightClient(
                {"arrivals": [self._api_flight(number="5X1075", call_sign="UPS1085")]}
            ),
        )

        self.assertEqual(len(result["matched"]), 1)
        self.assertEqual(result["matched"][0]["mission"].id, mission.id)
        self.assertEqual(
            result["matched"][0]["match_diagnostic"],
            "matched by provider flight",
        )
        self.assertEqual(
            result["matched"][0]["api_flight"]["identity_warning"],
            "Provider number/callsign mismatch",
        )
        self.assertEqual(len(result["review_items"]), 0)
        self.assertEqual(pending_review_items_for_operation(self.operation), [])

    def test_provider_flight_number_matches_with_blank_callsign(self):
        mission = self._mission("arrival", "UPS0616")
        db.session.add(mission)
        db.session.commit()

        result = run_flight_api_import(
            self.gateway,
            self.operation,
            client=FakeFlightClient(
                {"arrivals": [self._api_flight(number="5X616", call_sign="")]}
            ),
        )

        self.assertEqual(len(result["matched"]), 1)
        self.assertEqual(result["matched"][0]["mission"].id, mission.id)
        self.assertEqual(len(result["review_items"]), 0)
        self.assertEqual(pending_review_items_for_operation(self.operation), [])

    def test_replay_preview_uses_live_matching_without_provider_usage_or_mutation(self):
        self.operation.sort_date = date(2026, 6, 18)
        self.settings.taxi_to_ramp_minutes = 12
        provider_1075 = self._mission("arrival", "UPS1075")
        callsign_1085 = self._mission(
            "arrival",
            "UPS1085",
            eta_datetime_utc=datetime(2026, 6, 19, 4, 0),
            arrival_status="arrived",
        )
        provider_616 = self._mission("arrival", "UPS0616")
        callsign_612 = self._mission("arrival", "UPS0612")
        provider_755 = self._mission("arrival", "UPS0755")
        callsign_753 = self._mission("arrival", "UPS0753")
        departure = self._mission(
            "departure",
            "UPS0900",
            planned_datetime_local=datetime(2026, 6, 19, 2, 30),
            planned_datetime_utc=datetime(2026, 6, 19, 7, 30),
        )
        existing_review = self._review_item(flight_number="5X333", call_sign="UPS333")
        master_row = MasterFlightSchedule(
            gateway_id=self.gateway.id,
            gateway_code="RFD",
            sort_name="night",
            mission_type="arrival",
            wave="1",
            flight_number="UPS1085",
            origin="EWR",
            destination="RFD",
            active=True,
            active_days="thursday",
            planned_time_local=time(0, 30),
            timezone="America/Chicago",
        )
        db.session.add_all(
            [
                provider_1075,
                callsign_1085,
                provider_616,
                callsign_612,
                provider_755,
                callsign_753,
                departure,
                master_row,
            ]
        )
        db.session.commit()

        def fail_urlopen(_request, _timeout):
            raise AssertionError("Replay mode must not call the external provider")

        original_urlopen = flight_api_service.urlopen
        previous = os.environ.get("AERODATABOX_API_KEY")
        os.environ["AERODATABOX_API_KEY"] = "SUPER-SECRET-RAPIDAPI-KEY"
        flight_api_service.urlopen = fail_urlopen
        try:
            result = run_flight_api_replay(
                self.gateway,
                self.operation,
                payload_text=json.dumps(self._replay_payload()),
                now=datetime(2026, 6, 19, 6, 30, tzinfo=timezone.utc),
            )
        finally:
            flight_api_service.urlopen = original_urlopen
            if previous is None:
                os.environ.pop("AERODATABOX_API_KEY", None)
            else:
                os.environ["AERODATABOX_API_KEY"] = previous

        matched_ids = {row["mission"].id for row in result["matched"]}
        self.assertIn(provider_1075.id, matched_ids)
        self.assertIn(provider_616.id, matched_ids)
        self.assertIn(provider_755.id, matched_ids)
        self.assertIn(departure.id, matched_ids)
        self.assertNotIn(callsign_1085.id, matched_ids)
        self.assertNotIn(callsign_612.id, matched_ids)
        self.assertNotIn(callsign_753.id, matched_ids)
        self.assertEqual(result["raw_arrivals_count"], 7)
        self.assertEqual(result["raw_departures_count"], 1)
        self.assertEqual(result["ups_arrivals_count"], 6)
        self.assertEqual(result["ups_departures_count"], 1)
        self.assertEqual(result["matched_arrivals_count"], 3)
        self.assertEqual(result["matched_departures_count"], 1)
        self.assertEqual(result["unmatched_arrivals_count"], 3)
        self.assertEqual(result["non_ups_ignored_arrivals_count"], 1)
        self.assertEqual(result["usage_units_consumed"], 0)
        self.assertEqual(SortTimelineUsageCounter.query.count(), 0)
        self.assertFalse(result["review_queue_replaced"])
        self.assertEqual(result["request_path_query"], "Replay mode: no external request")
        self.assertEqual(FlightApiReviewItem.query.count(), 1)
        self.assertEqual(
            db.session.get(FlightApiReviewItem, existing_review.id).review_status,
            "pending",
        )
        db.session.refresh(callsign_1085)
        db.session.refresh(provider_1075)
        db.session.refresh(master_row)
        self.assertEqual(callsign_1085.eta_datetime_utc, datetime(2026, 6, 19, 4, 0))
        self.assertEqual(callsign_1085.arrival_status, "arrived")
        self.assertIsNone(callsign_1085.assigned_tail_number)
        self.assertIsNone(provider_1075.eta_datetime_utc)
        self.assertIsNone(provider_1075.assigned_tail_number)
        self.assertEqual(master_row.flight_number, "UPS1085")
        replay_1075 = next(
            row for row in result["matched"] if row["mission"].id == provider_1075.id
        )
        self.assertEqual(replay_1075["match_reason"], "matched by provider flight")
        self.assertEqual(
            replay_1075["api_flight"]["identity_warning"],
            "Provider number/callsign mismatch",
        )
        self.assertEqual(
            flight_api_operational_time_utc(replay_1075["api_flight"], self.settings),
            datetime(2026, 6, 19, 5, 16),
        )

    def test_replay_invalid_json_is_safe_and_does_not_log_usage(self):
        result = run_flight_api_replay(
            self.gateway,
            self.operation,
            payload_text="{not-json",
            now=datetime(2026, 6, 19, 6, 30, tzinfo=timezone.utc),
        )

        self.assertTrue(result["provider_error"])
        self.assertIn("Replay JSON parse error", result["message"])
        self.assertEqual(result["usage_units_consumed"], 0)
        self.assertEqual(SortTimelineUsageCounter.query.count(), 0)
        self.assertEqual(SortDateMission.query.count(), 0)

    def test_accepted_review_item_adds_current_sort_only_mission_not_master_row(self):
        result = run_flight_api_import(
            self.gateway,
            self.operation,
            client=FakeFlightClient({"arrivals": [self._api_flight(number="5X888", call_sign="UPS888")]}),
        )
        review_item = result["review_items"][0]

        mission = accept_review_item(review_item, self.settings)

        self.assertEqual(mission.mission_source, "api")
        self.assertTrue(mission.api_added_current_sort_only)
        self.assertIsNone(mission.master_flight_schedule_id)
        self.assertEqual(MasterFlightSchedule.query.count(), 0)
        self.assertEqual(review_item.review_status, "accepted")
        self.assertEqual(review_item.accepted_mission_id, mission.id)

    def test_usage_tracking_increments_by_units_per_poll(self):
        self.settings.units_per_poll = 3
        db.session.commit()

        run_flight_api_import(
            self.gateway,
            self.operation,
            client=FakeFlightClient({"arrivals": [self._api_flight(number="5X999")]}),
            now=datetime(2026, 6, 1, 12, 0, tzinfo=timezone.utc),
        )
        self.settings.units_per_poll = 5
        db.session.commit()
        context = sort_timeline_context(
            self.gateway,
            "2026-06",
            now=datetime(2026, 6, 1, 12, 0, tzinfo=timezone.utc),
        )

        counter = SortTimelineUsageCounter.query.one()
        self.assertEqual(counter.attempted_call_count, 1)
        self.assertEqual(counter.units_consumed, 3)
        self.assertEqual(context["summary"]["polls_used"], 1)
        self.assertEqual(context["summary"]["units_used"], 3)

    def _review_item(
        self,
        mission_type="arrival",
        flight_number="5X555",
        call_sign="UPS555",
        review_key=None,
    ):
        item = FlightApiReviewItem(
            sort_date_operation_id=self.operation.id,
            gateway_id=self.gateway.id,
            gateway_code=self.gateway.code,
            sort_date=self.operation.sort_date,
            sort_name=self.operation.sort_name,
            mission_type=mission_type,
            review_key=review_key or f"{mission_type}:{flight_number}:{call_sign}",
            review_status="pending",
            flight_number=flight_number,
            call_sign=call_sign,
            origin="SDF" if mission_type == "arrival" else "RFD",
            destination="RFD" if mission_type == "arrival" else "SDF",
            revised_time_utc=datetime(2026, 6, 1, 7, 25),
            tail_number="N555UP",
            aircraft_model="A300",
            api_status="Expected",
        )
        db.session.add(item)
        return item

    def _configure_api_ready_sort(
        self,
        schedule_day="monday",
        sort_name="night",
        sort_start=time(0, 0),
        sort_end=time(23, 59),
        poll_start=time(8, 0),
        poll_end=time(16, 0),
        minimum_interval=10,
    ):
        if not hasattr(self, "_auto_poll_original_api_key"):
            self._auto_poll_original_api_key = os.environ.get("AERODATABOX_API_KEY")
        os.environ["AERODATABOX_API_KEY"] = "TEST-AUTO-POLL-KEY"
        self.operation.sort_name = sort_name
        self.settings.provider_enabled = True
        self.settings.monthly_api_units = 600
        self.settings.units_per_poll = 2
        self.settings.minimum_auto_poll_interval_minutes = minimum_interval
        sort_setting = next(
            setting for setting in self.settings.sort_settings if setting.sort_name == sort_name
        )
        sort_setting.sort_window_start_local = sort_start
        sort_setting.sort_window_end_local = sort_end
        sort_setting.polling_start_local = poll_start
        sort_setting.polling_end_local = poll_end
        existing = GatewaySortMatrix.query.filter_by(
            gateway_id=self.gateway.id,
            day_of_week=schedule_day,
            sort_name=sort_name,
        ).first()
        if not existing:
            existing = GatewaySortMatrix(
                gateway_id=self.gateway.id,
                gateway_code=self.gateway.code,
                day_of_week=schedule_day,
                sort_name=sort_name,
            )
            db.session.add(existing)
        existing.gateway_code = self.gateway.code
        existing.is_active = True
        db.session.commit()

    def _operation(self):
        return SortDateOperation(
            gateway_id=self.gateway.id,
            sort_date=date(2026, 6, 1),
            gateway_code="RFD",
            sort_name="night",
            window_minutes=0,
        )

    def _mission(self, mission_type, flight_number, **overrides):
        values = {
            "sort_date_operation": self.operation,
            "sort_date": self.operation.sort_date,
            "gateway_code": self.operation.gateway_code,
            "sort_name": self.operation.sort_name,
            "mission_type": mission_type,
            "mission_source": "master",
            "wave": "1",
            "flight_number": flight_number,
            "origin": "SDF" if mission_type == "arrival" else "RFD",
            "destination": "RFD" if mission_type == "arrival" else "SDF",
            "timezone": "America/Chicago",
            "planned_datetime_local": datetime(2026, 6, 1, 2, 0),
            "planned_datetime_utc": datetime(2026, 6, 1, 7, 0),
            "planned_source": "master",
            "arrival_status": "scheduled" if mission_type == "arrival" else None,
        }
        values.update(overrides)
        return SortDateMission(**values)

    def _api_flight(
        self,
        mission_type="arrival",
        number="5X123",
        call_sign="UPS123",
        airline_icao="UPS",
        airline_iata="5X",
        origin="SDF",
        destination="RFD",
        revised_time="2026-06-01T02:25:00",
        runway_time=None,
        status="Expected",
        tail="N123UP",
        model="A300",
    ):
        departure_airport = {"iata": origin, "icao": origin}
        arrival_airport = {"iata": destination, "icao": destination}
        if mission_type == "departure":
            departure_airport = {"iata": origin, "icao": origin}
            arrival_airport = {"iata": destination, "icao": destination}
        flight = {
            "_mission_type": mission_type,
            "number": number,
            "callSign": call_sign,
            "airline": {"icao": airline_icao, "iata": airline_iata},
            "departure": {
                "airport": departure_airport,
                "revisedTime": {"local": revised_time},
                "scheduledTime": {"local": revised_time},
            },
            "arrival": {
                "airport": arrival_airport,
                "revisedTime": {"local": revised_time},
                "scheduledTime": {"local": revised_time},
            },
            "aircraft": {"reg": tail, "model": model},
            "status": status,
        }
        if runway_time:
            flight["arrival"]["runwayTime"] = {"local": runway_time}
        return flight

    def _replay_payload(self):
        return {
            "arrivals": [
                self._api_flight(
                    number="5X1075",
                    call_sign="UPS1085",
                    origin="EWR",
                    destination="RFD",
                    revised_time="2026-06-19T00:52:00",
                    runway_time="2026-06-19T00:04:00",
                    status="Arrived",
                    tail="N1085U",
                ),
                self._api_flight(
                    number="5X616",
                    call_sign="UPS612",
                    origin="SDF",
                    destination="RFD",
                    revised_time="2026-06-18T23:28:00",
                    runway_time="2026-06-18T23:04:00",
                    status="Arrived",
                    tail="N612UP",
                ),
                self._api_flight(
                    number="5X613",
                    call_sign="UPS613",
                    origin="SDF",
                    destination="RFD",
                    revised_time="2026-06-18T23:39:00",
                    runway_time="2026-06-18T23:14:00",
                    status="Arrived",
                ),
                self._api_flight(
                    number="5X755",
                    call_sign="UPS753",
                    origin="DFW",
                    destination="RFD",
                    revised_time="2026-06-19T00:39:00",
                    runway_time="2026-06-19T00:15:00",
                    status="Arrived",
                    tail="N753UP",
                ),
                self._api_flight(
                    number="5X754",
                    call_sign="UPS754",
                    origin="DFW",
                    destination="RFD",
                    revised_time="2026-06-19T00:49:00",
                    runway_time="2026-06-19T00:20:00",
                    status="Arrived",
                ),
                self._api_flight(
                    number="5X601",
                    call_sign="UPS601",
                    origin="SDF",
                    destination="RFD",
                    revised_time="2026-06-18T23:50:00",
                    status="En Route",
                ),
                self._api_flight(
                    number="AA123",
                    call_sign="AAL123",
                    airline_icao="AAL",
                    airline_iata="AA",
                    origin="ORD",
                    destination="RFD",
                    revised_time="2026-06-19T00:05:00",
                ),
            ],
            "departures": [
                self._api_flight(
                    mission_type="departure",
                    number="5X900",
                    call_sign="UPS900",
                    origin="RFD",
                    destination="SDF",
                    revised_time="2026-06-19T02:30:00",
                    status="Expected",
                )
            ],
        }


class FlightApiTestPageTest(unittest.TestCase):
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
        self.gateway = Gateway.query.filter_by(code="RFD").first() or Gateway(
            code="RFD",
            name="Rockford",
        )
        db.session.add(self.gateway)
        user = User(username="Kessler", role="grandmaster")
        set_user_password(user, "TestPassword123!")
        db.session.add(user)
        db.session.flush()
        backfill_default_gateway_node_roles(user, role="grandmaster")
        ensure_default_permission_rules()
        membership = GatewayMembership.query.filter_by(
            user_id=user.id,
            gateway_id=self.gateway.id,
        ).first()
        if membership:
            membership.status = "approved"
        db.session.commit()
        self.client = self.app.test_client()
        self.client.post(
            "/login",
            data={"username": "Kessler", "password": "TestPassword123!"},
        )

    def tearDown(self):
        if hasattr(self, "_auto_poll_original_api_key"):
            if self._auto_poll_original_api_key is None:
                os.environ.pop("AERODATABOX_API_KEY", None)
            else:
                os.environ["AERODATABOX_API_KEY"] = self._auto_poll_original_api_key
        db.session.remove()
        db.drop_all()
        self.context.pop()

    def _login_motherbrain_role(self, username, role):
        self.client.post("/logout")
        user = User(username=username, role=role)
        set_user_password(user, "TestPassword123!")
        db.session.add(user)
        db.session.flush()
        backfill_default_gateway_node_roles(user, role=role)
        db.session.commit()
        self.client.post(
            "/login",
            data={"username": username, "password": "TestPassword123!"},
        )
        return user

    def _auto_poll_check(self):
        return self.client.post(
            "/motherbrain/flight-api-auto-poll/check",
            headers={
                flight_api_service.FLIGHT_API_AUTO_POLL_CLIENT_HEADER: (
                    flight_api_service.FLIGHT_API_AUTO_POLL_CLIENT_VERSION
                )
            },
        )

    def _configure_auto_poll_test_key(self):
        if not hasattr(self, "_auto_poll_original_api_key"):
            self._auto_poll_original_api_key = os.environ.get("AERODATABOX_API_KEY")
        os.environ["AERODATABOX_API_KEY"] = "TEST-AUTO-POLL-KEY"

    def _measure_auto_poll_check(self, include_protocol=True):
        statements = []
        commits = []

        def capture_statement(_conn, _cursor, statement, _parameters, _context, _many):
            statements.append(statement.lstrip().split(None, 1)[0].upper())

        def capture_commit(_session):
            commits.append(True)

        event.listen(db.engine, "before_cursor_execute", capture_statement)
        event.listen(Session, "after_commit", capture_commit)
        try:
            if include_protocol:
                response = self._auto_poll_check()
            else:
                response = self.client.post("/motherbrain/flight-api-auto-poll/check")
        finally:
            event.remove(db.engine, "before_cursor_execute", capture_statement)
            event.remove(Session, "after_commit", capture_commit)
        return response, {
            "selects": statements.count("SELECT"),
            "writes": sum(
                statements.count(operation)
                for operation in ("INSERT", "UPDATE", "DELETE")
            ),
            "commits": len(commits),
        }

    def _setup_auto_poll_operation(
        self,
        provider_enabled=True,
        sort_name="night",
        sort_start=time(0, 0),
        sort_end=time(23, 59),
        poll_start=time(0, 0),
        poll_end=time(23, 59),
        minimum_interval=10,
    ):
        self._configure_auto_poll_test_key()
        local_now = current_gateway_local_datetime(self.gateway)
        sort_date = local_now.date()
        day_name = sort_date.strftime("%A").lower()
        settings = ensure_sort_timeline_settings(self.gateway)
        settings.provider_enabled = provider_enabled
        settings.monthly_api_units = 600
        settings.units_per_poll = 2
        settings.minimum_auto_poll_interval_minutes = minimum_interval
        sort_setting = next(
            setting for setting in settings.sort_settings if setting.sort_name == sort_name
        )
        sort_setting.sort_window_start_local = sort_start
        sort_setting.sort_window_end_local = sort_end
        sort_setting.polling_start_local = poll_start
        sort_setting.polling_end_local = poll_end
        matrix_entry = GatewaySortMatrix.query.filter_by(
            gateway_id=self.gateway.id,
            day_of_week=day_name,
            sort_name=sort_name,
        ).first()
        if not matrix_entry:
            matrix_entry = GatewaySortMatrix(
                gateway_id=self.gateway.id,
                gateway_code=self.gateway.code,
                day_of_week=day_name,
                sort_name=sort_name,
            )
            db.session.add(matrix_entry)
        matrix_entry.gateway_code = self.gateway.code
        matrix_entry.is_active = True
        operation = SortDateOperation(
            gateway_id=self.gateway.id,
            gateway_code=self.gateway.code,
            sort_date=sort_date,
            sort_name=sort_name,
            window_minutes=0,
        )
        db.session.add(operation)
        db.session.commit()
        return operation, settings

    def _provider_flight(
        self,
        mission_type,
        number,
        call_sign,
        sort_date,
        airline_icao="UPS",
        airline_iata="5X",
    ):
        local_time = f"{sort_date.isoformat()}T02:25:00"
        if mission_type == "departure":
            return {
                "number": number,
                "callSign": call_sign,
                "airline": {"icao": airline_icao, "iata": airline_iata},
                "departure": {
                    "airport": {"iata": "RFD"},
                    "revisedTime": {"local": local_time},
                    "scheduledTime": {"local": local_time},
                },
                "arrival": {"airport": {"iata": "SDF"}},
                "status": "Expected",
            }
        return {
            "number": number,
            "callSign": call_sign,
            "airline": {"icao": airline_icao, "iata": airline_iata},
            "departure": {"airport": {"iata": "SDF"}},
            "arrival": {
                "airport": {"iata": "RFD"},
                "revisedTime": {"local": local_time},
                "scheduledTime": {"local": local_time},
            },
            "status": "Expected",
        }

    def _install_provider_payload(self, payload):
        calls = []

        class FakeResponse(_BufferedResponse):
            def __enter__(self):
                return self

            def __exit__(self, _exc_type, _exc, _tb):
                return False

            def _payload_bytes(self):
                return json.dumps(payload).encode("utf-8")

        def fake_urlopen(request, timeout):
            calls.append({"request": request, "timeout": timeout})
            return FakeResponse()

        original_urlopen = flight_api_service.urlopen
        flight_api_service.urlopen = fake_urlopen
        return original_urlopen, calls

    def _assert_auto_poll_payload_shape(self, payload):
        expected_keys = {
            "eligible",
            "skipped",
            "reason",
            "current_operation_id",
            "current_operation_name",
            "sort_date",
            "last_attempted_poll",
            "last_successful_poll",
            "last_failed_poll",
            "next_auto_poll_eligible_at",
            "actual_auto_poll_interval_minutes",
            "units_consumed",
            "matched_arrivals",
            "matched_departures",
            "unmatched_arrivals",
            "unmatched_departures",
            "non_ups_ignored_arrivals",
            "non_ups_ignored_departures",
            "review_added",
            "stale_removed",
            "suppressed_review",
            "provider_status",
            "safe_error_text",
            "poll_action",
            "terminal",
            "continue_polling",
            "wait_until",
            "next_check_seconds",
        }
        self.assertTrue(expected_keys.issubset(payload.keys()))

    def test_flight_api_test_page_loads_for_grandmaster(self):
        response = self.client.get("/motherbrain/flight-api-test")

        self.assertEqual(response.status_code, 200)
        self.assertIn(b"Manage API", response.data)
        self.assertNotIn(b"FLIGHT API TEST</h1>", response.data)
        self.assertNotIn(b"NO SCHEDULED POLLING IS ENABLED", response.data)
        self.assertIn(b"Sort Flight Lookup Window", response.data)
        self.assertIn(b"Flight API requests pull arrivals/departures for the full sort start-to-end time.", response.data)
        self.assertIn(b"API Polling Window", response.data)
        self.assertIn(b"Automatic API polling may run only during this window.", response.data)
        self.assertIn(b"Ops / Node Online Window", response.data)
        self.assertIn(b"Nodes and live screens auto-refresh only during this window.", response.data)
        self.assertIn(b"Check auto-poll once", response.data)
        self.assertIn(b"The auto-poll check pulls data only if the current Sort is eligible.", response.data)
        self.assertIn(b"data-auto-poll-result", response.data)
        self.assertIn(b'data-auto-poll-field="eligible"', response.data)
        self.assertIn(b'data-auto-poll-field="review_added"', response.data)
        self.assertIn(b'data-auto-poll-field="safe_error_text"', response.data)
        self.assertIn(b"NEXT AUTO POLL ELIGIBLE AT", response.data)
        self.assertIn(b"CURRENT ELIGIBILITY STATUS", response.data)

    def test_flight_api_test_page_shows_last_polled_empty_state(self):
        response = self.client.get("/motherbrain/flight-api-test")

        self.assertEqual(response.status_code, 200)
        self.assertIn(b"LAST POLLED UPS FLIGHT DATA", response.data)
        self.assertIn(
            b"No latest Flight API poll data has been saved for this selected sort operation yet.",
            response.data,
        )
        self.assertIn(b"UPS ARRIVALS RETURNED", response.data)
        self.assertIn(b"UPS DEPARTURES RETURNED", response.data)

    def test_flight_api_test_page_trigger_button_respects_permission_context(self):
        original_user_can = neomotherbrain_routes.user_can

        def deny_auto_poll_trigger(permission_key, *args, **kwargs):
            if permission_key == neomotherbrain_routes.FLIGHT_API_AUTO_POLL_TRIGGER_PERMISSION:
                return False
            return original_user_can(permission_key, *args, **kwargs)

        neomotherbrain_routes.user_can = deny_auto_poll_trigger
        try:
            response = self.client.get("/motherbrain/flight-api-test")
        finally:
            neomotherbrain_routes.user_can = original_user_can

        self.assertEqual(response.status_code, 200)
        self.assertNotIn(b"Check auto-poll once", response.data)
        self.assertNotIn(b'data-endpoint="/motherbrain/flight-api-auto-poll/check"', response.data)

    def test_view_only_manage_api_cannot_run_pull_or_replay(self):
        from unittest.mock import patch
        allowed = neomotherbrain_routes.user_can

        def can_view(permission, *args, **kwargs):
            return permission != neomotherbrain_routes.MANAGE_API_RUN_PERMISSION and allowed(permission, *args, **kwargs)

        with patch.object(neomotherbrain_routes, "user_can", side_effect=can_view), \
             patch.object(neomotherbrain_routes, "run_flight_api_import") as pull, \
             patch.object(neomotherbrain_routes, "run_flight_api_replay") as replay:
            page = self.client.get("/motherbrain/flight-api-test")
            self.assertEqual(page.status_code, 200)
            self.assertNotIn(b'name="flight_api_action"', page.data)
            for action in ("pull", "replay"):
                result = self.client.post("/motherbrain/flight-api-test", data={"flight_api_action": action})
                self.assertEqual(result.status_code, 302)
            pull.assert_not_called()
            replay.assert_not_called()

    def test_both_queue_views_send_version_and_reject_stale_decisions(self):
        from app.services.live_collaboration import entity_version
        operation = self._review_operation()
        item = self._review_item(operation)
        version = entity_version(item)
        for path in ("flight-api-test", "flight-api-review"):
            response = self.client.get(f"/motherbrain/{path}?operation_id={operation.id}")
            self.assertIn(f'name="expected_version" value="{version}"'.encode(), response.data)
        item.tail_number = "N123UP"
        db.session.commit()
        for action in ("add", "ignore"):
            response = self.client.post(f"/motherbrain/flight-api-review/{item.id}/{action}",
                data={"operation_id": operation.id, "expected_version": version},
                headers={"Accept": "application/json"})
            self.assertEqual(response.status_code, 409)
        db.session.refresh(item)
        self.assertEqual(item.review_status, "pending")
        self.assertIsNone(item.accepted_mission_id)

    def test_flight_api_test_page_trigger_script_has_no_automatic_timer(self):
        template = Path("app/templates/neomotherbrain/flight_api_test.html").read_text()

        self.assertIn("data-auto-poll-trigger", template)
        self.assertIn('method: "POST"', template)
        self.assertNotIn("setInterval", template)
        self.assertNotIn("setTimeout", template)

    def test_manage_api_is_manual_while_operational_pages_keep_eligible_driver(self):
        operation, _settings = self._setup_auto_poll_operation()

        manage_api_response = self.client.get(
            f"/motherbrain/flight-api-test?operation_id={operation.id}"
        )
        passive_or_plain_responses = [
            self.client.get("/motherbrain"),
            self.client.get("/motherbrain/manage-sort"),
            self.client.get("/motherbrain/flight-api-review"),
            self.client.get(f"/motherbrain/operations/{operation.id}"),
            self.client.get(f"/motherbrain/operations/{operation.id}/arrivals"),
            self.client.get(f"/motherbrain/operations/{operation.id}/departures"),
        ]

        self.assertEqual(manage_api_response.status_code, 200)
        self.assertNotIn(b"flight-api-auto-poll-widget", manage_api_response.data)
        self.assertIn(b"flight-api-auto-poll-driver", self.client.get("/motherbrain/flight-api-review").data)
        self.assertNotIn(b"data-flight-api-auto-poll-timer", manage_api_response.data)
        self.assertIn(b"/motherbrain/flight-api-auto-poll/check", manage_api_response.data)
        self.assertIn(b"data-client-header", manage_api_response.data)
        self.assertIn(b"data-client-version", manage_api_response.data)
        self.assertIn(b"Check auto-poll once", manage_api_response.data)

        for response in passive_or_plain_responses:
            self.assertEqual(response.status_code, 200)
            self.assertNotIn(b"flight-api-auto-poll-widget", response.data)
            if b"data-flight-api-auto-poll-timer" in response.data:
                self.assertIn(b"flight-api-auto-poll-driver", response.data)
                self.assertIn(b"/motherbrain/flight-api-auto-poll/check", response.data)

    def test_auto_poll_page_timer_does_not_render_without_trigger_permission(self):
        self._setup_auto_poll_operation()
        original_user_can = neomotherbrain_routes.user_can

        def deny_auto_poll_trigger(permission_key, *args, **kwargs):
            if permission_key == neomotherbrain_routes.FLIGHT_API_AUTO_POLL_TRIGGER_PERMISSION:
                return False
            return original_user_can(permission_key, *args, **kwargs)

        neomotherbrain_routes.user_can = deny_auto_poll_trigger
        try:
            response = self.client.get("/motherbrain")
        finally:
            neomotherbrain_routes.user_can = original_user_can

        self.assertEqual(response.status_code, 200)
        self.assertNotIn(b"data-flight-api-auto-poll-timer", response.data)
        self.assertNotIn(b"/motherbrain/flight-api-auto-poll/check", response.data)

    def test_auto_poll_page_timer_stays_off_public_admin_and_settings_pages(self):
        self._setup_auto_poll_operation()

        login_response = self.client.get("/login")
        sort_timeline_response = self.client.get("/motherbrain/sort-timeline")
        api_test_response = self.client.get("/motherbrain/flight-api-test")
        permission_response = self.client.get("/admin/permissions")

        for response in (login_response, permission_response):
            self.assertNotIn(b"data-flight-api-auto-poll-timer", response.data)

        self.assertNotIn(b"flight-api-auto-poll-widget", sort_timeline_response.data)
        if b"data-flight-api-auto-poll-timer" in sort_timeline_response.data:
            self.assertIn(b"flight-api-auto-poll-driver", sort_timeline_response.data)

        self.assertNotIn(b"flight-api-auto-poll-widget", api_test_response.data)
        self.assertNotIn(b"data-flight-api-auto-poll-timer", api_test_response.data)
        self.assertIn(b"data-auto-poll-trigger", api_test_response.data)

    def test_auto_poll_timer_script_uses_only_passive_endpoint_and_no_secrets(self):
        operation, _settings = self._setup_auto_poll_operation()
        response = self.client.get(f"/motherbrain/operations/{operation.id}")
        template = Path(
            "app/templates/neomotherbrain/_flight_api_auto_poll_timer.html"
        ).read_text()

        self.assertEqual(response.status_code, 200)
        self.assertIn(b"/motherbrain/flight-api-auto-poll/check", response.data)
        self.assertIn('method: "POST"', template)
        self.assertNotIn("AeroDataBox", template)
        self.assertNotIn("aerodatabox", template)
        self.assertNotIn("AERODATABOX_API_KEY", response.get_data(as_text=True))
        self.assertNotIn("rapidapi", template.lower())

    def test_auto_poll_timer_is_self_scheduled_and_not_tight_interval(self):
        template = Path(
            "app/templates/neomotherbrain/_flight_api_auto_poll_timer.html"
        ).read_text()

        self.assertIn("window.setTimeout(runCheck", template)
        self.assertNotIn("setInterval", template)
        self.assertIn("const MIN_DELAY_MS = 60000", template)
        self.assertIn("document.hidden", template)
        self.assertIn("visibilitychange", template)
        self.assertIn("localStorage", template)

    def test_auto_poll_timer_uses_server_contract_and_pauses_when_inactive(self):
        template = Path(
            "app/templates/neomotherbrain/_flight_api_auto_poll_timer.html"
        ).read_text()

        self.assertIn("data-client-header", template)
        self.assertIn("data-client-version", template)
        self.assertIn("payload?.poll_action", template)
        self.assertIn("payload?.terminal", template)
        self.assertIn("payload?.next_check_seconds", template)
        self.assertNotIn("shouldStopForReason", template)
        self.assertIn("window.NeoLiveUpdates?.inactivityTimeoutMs", template)
        self.assertIn("AUTO POLL PAUSED - INACTIVE", template)
        self.assertIn("USER_ACTIVITY_EVENTS", template)
        self.assertIn("clearTimer();", template)

    def test_no_flight_api_background_scheduler_was_added(self):
        paths = [
            Path("app/neomotherbrain/routes.py"),
            Path("app/services/flight_api.py"),
        ]
        combined = "\n".join(path.read_text() for path in paths)

        self.assertNotIn("APScheduler", combined)
        self.assertNotIn("BackgroundScheduler", combined)
        self.assertNotIn("threading.Thread", combined)
        self.assertNotIn("while True", combined)

    def test_sort_timeline_page_explains_window_meanings(self):
        response = self.client.get("/motherbrain/sort-timeline")

        self.assertEqual(response.status_code, 200)
        self.assertIn(b"Sort Flight Lookup Window", response.data)
        self.assertIn(b"Flight API requests pull arrivals/departures for the full sort start-to-end time.", response.data)
        self.assertIn(b"API Polling Window", response.data)
        self.assertIn(b"Automatic API polling may run only during this window.", response.data)
        self.assertIn(b"Ops / Node Online Window", response.data)
        self.assertIn(b"Nodes and live screens auto-refresh only during this window.", response.data)

    def test_flight_api_test_page_is_grandmaster_only(self):
        self._login_motherbrain_role("api_master", "master")

        response = self.client.get("/motherbrain/flight-api-test", follow_redirects=False)

        self.assertEqual(response.status_code, 302)
        self.assertEqual(response.location, "/rfd")

    def test_flight_api_test_page_does_not_leak_api_key_value(self):
        os.environ["AERODATABOX_API_KEY"] = "SUPER-SECRET-RAPIDAPI-KEY"
        try:
            response = self.client.get("/motherbrain/flight-api-test")
        finally:
            os.environ.pop("AERODATABOX_API_KEY", None)

        self.assertEqual(response.status_code, 200)
        self.assertNotIn(b"SUPER-SECRET-RAPIDAPI-KEY", response.data)

    def test_flight_api_test_page_shows_missing_key_without_crashing(self):
        operation = SortDateOperation(
            gateway_id=self.gateway.id,
            gateway_code=self.gateway.code,
            sort_date=date.today(),
            sort_name="night",
            window_minutes=0,
        )
        settings = ensure_sort_timeline_settings(self.gateway)
        settings.provider_enabled = True
        db.session.add(operation)
        db.session.commit()
        previous = os.environ.pop("AERODATABOX_API_KEY", None)
        try:
            response = self.client.post(
                "/motherbrain/flight-api-test",
                data={"flight_api_action": "pull", "operation_id": str(operation.id)},
                follow_redirects=True,
            )
        finally:
            if previous is not None:
                os.environ["AERODATABOX_API_KEY"] = previous

        self.assertEqual(response.status_code, 200)
        self.assertIn(b"API key env var AERODATABOX_API_KEY is not set.", response.data)
        self.assertIn(b"SKIPPED", response.data)
        self.assertNotIn(b"SUPER-SECRET-RAPIDAPI-KEY", response.data)

    def test_flight_api_test_page_shows_selected_operation_provider_window(self):
        self.app.config["CURRENT_GATEWAY_LOCAL_DATETIME_OVERRIDE"] = datetime(2026, 6, 18, 21, 0)
        operation = SortDateOperation(
            gateway_id=self.gateway.id,
            gateway_code=self.gateway.code,
            sort_date=date(2026, 6, 18),
            sort_name="night",
            window_minutes=0,
        )
        settings = ensure_sort_timeline_settings(self.gateway)
        settings.provider_enabled = True
        night_setting = next(
            setting for setting in settings.sort_settings if setting.sort_name == "night"
        )
        night_setting.sort_window_start_local = time(22, 0)
        night_setting.sort_window_end_local = time(4, 0)
        night_setting.polling_start_local = time(0, 30)
        night_setting.polling_end_local = time(2, 0)
        db.session.add(operation)
        db.session.commit()
        previous = os.environ.pop("AERODATABOX_API_KEY", None)
        try:
            response = self.client.post(
                "/motherbrain/flight-api-test",
                data={"flight_api_action": "pull", "operation_id": str(operation.id)},
                follow_redirects=True,
            )
        finally:
            if previous is not None:
                os.environ["AERODATABOX_API_KEY"] = previous

        self.assertEqual(response.status_code, 200)
        self.assertIn(b"SELECTED OPERATION ID", response.data)
        self.assertIn(str(operation.id).encode(), response.data)
        self.assertIn(b"SELECTED OPERATION NAME", response.data)
        self.assertIn(b"SELECTED SORT DATE", response.data)
        self.assertIn(b"SORT START LOCAL", response.data)
        self.assertIn(b"SORT END LOCAL", response.data)
        self.assertIn(b"PROVIDER FROMLOCAL", response.data)
        self.assertIn(b"PROVIDER TOLOCAL", response.data)
        self.assertIn(b"PROVIDER URL", response.data)
        self.assertIn(b"2026-06-18 22:00", response.data)
        self.assertIn(b"2026-06-19 04:00", response.data)
        self.assertIn(
            b"https://aerodatabox.p.rapidapi.com/flights/airports/iata/RFD/2026-06-18T22:00/2026-06-19T04:00",
            response.data,
        )
        self.assertNotIn(b"AERODATABOX_API_KEY=", response.data)

    def test_flight_api_test_page_shows_safe_403_diagnostics(self):
        operation = SortDateOperation(
            gateway_id=self.gateway.id,
            gateway_code=self.gateway.code,
            sort_date=date.today(),
            sort_name="night",
            window_minutes=0,
        )
        settings = ensure_sort_timeline_settings(self.gateway)
        settings.provider_enabled = True
        db.session.add(operation)
        db.session.commit()

        def fake_urlopen(request, timeout):
            body = BytesIO(
                b"error code: 1010; "
                b"X-RapidAPI-Key=SUPER-SECRET-RAPIDAPI-KEY"
            )
            raise HTTPError(request.full_url, 403, "Forbidden", hdrs=None, fp=body)

        original_urlopen = flight_api_service.urlopen
        previous = os.environ.get("AERODATABOX_API_KEY")
        os.environ["AERODATABOX_API_KEY"] = ' "SUPER-SECRET-RAPIDAPI-KEY" \n'
        flight_api_service.urlopen = fake_urlopen
        try:
            response = self.client.post(
                "/motherbrain/flight-api-test",
                data={"flight_api_action": "pull", "operation_id": str(operation.id)},
                follow_redirects=True,
            )
        finally:
            flight_api_service.urlopen = original_urlopen
            if previous is None:
                os.environ.pop("AERODATABOX_API_KEY", None)
            else:
                os.environ["AERODATABOX_API_KEY"] = previous

        self.assertEqual(response.status_code, 200)
        self.assertIn(b"Provider returned 403 Forbidden", response.data)
        self.assertIn(b"RapidAPI playground may work", response.data)
        self.assertIn(b"PROVIDER STATUS", response.data)
        self.assertIn(b"403", response.data)
        self.assertIn(b"REQUEST HOST", response.data)
        self.assertIn(b"aerodatabox.p.rapidapi.com", response.data)
        self.assertIn(b"/flights/airports/iata/RFD/", response.data)
        self.assertIn(b"API KEY PRESENT", response.data)
        self.assertIn(b"YES", response.data)
        self.assertIn(b"USER-AGENT SENT", response.data)
        self.assertIn(b"ACCEPT HEADER SENT", response.data)
        self.assertIn(b"API KEY NORMALIZED", response.data)
        self.assertIn(b"API KEY APPEARS QUOTED", response.data)
        self.assertIn(b"PROVIDER RESPONSE", response.data)
        self.assertIn(b"error code: 1010", response.data)
        self.assertIn(b"[redacted]", response.data)
        self.assertNotIn(b"SUPER-SECRET-RAPIDAPI-KEY", response.data)
        self.assertEqual(SortDateMission.query.count(), 0)

    def test_flight_api_test_page_renders_raw_count_diagnostics(self):
        operation = SortDateOperation(
            gateway_id=self.gateway.id,
            gateway_code=self.gateway.code,
            sort_date=date.today(),
            sort_name="night",
            window_minutes=0,
        )
        settings = ensure_sort_timeline_settings(self.gateway)
        settings.provider_enabled = True
        db.session.add(operation)
        db.session.flush()
        mission = SortDateMission(
            sort_date_operation_id=operation.id,
            gateway_code=self.gateway.code,
            sort_date=operation.sort_date,
            sort_name=operation.sort_name,
            mission_type="departure",
            mission_source="master",
            wave="1",
            flight_number="UPS0456",
            origin="RFD",
            destination="SDF",
            timezone="America/Chicago",
            planned_datetime_local=datetime(2026, 6, 1, 3, 0),
            planned_datetime_utc=datetime(2026, 6, 1, 8, 0),
            planned_source="master",
        )
        db.session.add(mission)
        db.session.commit()

        class FakeResponse(_BufferedResponse):
            def __enter__(self):
                return self

            def __exit__(self, _exc_type, _exc, _tb):
                return False

            def _payload_bytes(self):
                return json.dumps(
                    {
                        "arrivals": [
                            {
                                "number": "5X999",
                                "callSign": "UPS999",
                                "airline": {"icao": "UPS", "iata": "5X"},
                                "departure": {"airport": {"iata": "SDF"}, "scheduledTime": {"local": "2026-06-01T02:00:00"}},
                                "arrival": {"airport": {"iata": "RFD"}, "scheduledTime": {"local": "2026-06-01T02:00:00"}},
                            },
                            {
                                "number": "AA123",
                                "callSign": "AAL123",
                                "airline": {"icao": "AAL", "iata": "AA"},
                                "departure": {"airport": {"iata": "ORD"}, "scheduledTime": {"local": "2026-06-01T02:00:00"}},
                                "arrival": {"airport": {"iata": "RFD"}, "scheduledTime": {"local": "2026-06-01T02:00:00"}},
                            },
                        ],
                        "departures": [
                            {
                                "number": "5X456",
                                "callSign": "UPS456",
                                "airline": {"icao": "UPS", "iata": "5X"},
                                "departure": {"airport": {"iata": "RFD"}, "scheduledTime": {"local": "2026-06-01T03:00:00"}},
                                "arrival": {"airport": {"iata": "SDF"}, "scheduledTime": {"local": "2026-06-01T03:00:00"}},
                                "aircraft": {"reg": "N456UP"},
                            }
                        ],
                    }
                ).encode("utf-8")

        def fake_urlopen(request, timeout):
            return FakeResponse()

        original_urlopen = flight_api_service.urlopen
        previous = os.environ.get("AERODATABOX_API_KEY")
        os.environ["AERODATABOX_API_KEY"] = "SUPER-SECRET-RAPIDAPI-KEY"
        flight_api_service.urlopen = fake_urlopen
        try:
            response = self.client.post(
                "/motherbrain/flight-api-test",
                data={"flight_api_action": "pull", "operation_id": str(operation.id)},
                follow_redirects=True,
            )
        finally:
            flight_api_service.urlopen = original_urlopen
            if previous is None:
                os.environ.pop("AERODATABOX_API_KEY", None)
            else:
                os.environ["AERODATABOX_API_KEY"] = previous

        self.assertEqual(response.status_code, 200)
        self.assertIn(b"RAW ARRIVALS", response.data)
        self.assertIn(b"RAW DEPARTURES", response.data)
        self.assertIn(b"UPS ARRIVALS", response.data)
        self.assertIn(b"UPS DEPARTURES", response.data)
        self.assertIn(b"UNMATCHED ARRIVALS", response.data)
        self.assertIn(b"UNMATCHED DEPARTURES", response.data)
        self.assertIn(b"REVIEW QUEUE", response.data)
        self.assertIn(b"LATEST POLL", response.data)
        self.assertIn(b"STALE REMOVED", response.data)
        self.assertIn(b"SUPPRESSED REVIEW", response.data)
        self.assertIn(b"REQUEST PATH/QUERY", response.data)
        self.assertIn(b"/flights/airports/iata/RFD/", response.data)
        self.assertIn(b"FIRST PROVIDER DEPARTURE", response.data)
        self.assertIn(b"LAST PROVIDER DEPARTURE", response.data)
        self.assertIn(b"DEPARTURE MATCH WINDOW", response.data)
        self.assertIn(b"480 MIN", response.data)
        self.assertIn(b"03:00 Local", response.data)
        self.assertIn(b"DEPARTURE MATCH AUDIT", response.data)
        self.assertIn(b"API UPS DEPARTURES", response.data)
        self.assertIn(b"INSIDE MATCH WINDOW", response.data)
        self.assertIn(b"0456", response.data)
        self.assertIn(b"N456UP", response.data)
        self.assertIn(b"tail updated", response.data)
        self.assertIn(b"NON-UPS IGNORED ARRIVALS", response.data)
        self.assertIn(b"NON-UPS IGNORED DEPARTURES", response.data)
        self.assertIn(b"<summary>Cores tried</summary>0456</details>", response.data)
        self.assertIn(b"999", response.data)
        self.assertIn(b"no matching mission", response.data)
        self.assertNotIn(b"SUPER-SECRET-RAPIDAPI-KEY", response.data)

    def test_flight_api_test_page_manual_poll_shows_last_polled_ups_rows(self):
        operation, _settings = self._setup_auto_poll_operation()
        arrival = self._provider_flight("arrival", "5X777", "UPS777", operation.sort_date)
        arrival["aircraft"] = {"reg": "N777UP"}
        arrival["status"] = "En Route"
        departure = self._provider_flight("departure", "5X888", "UPS888", operation.sort_date)
        departure["aircraft"] = {"reg": "N888UP"}
        departure["status"] = "Boarding"
        non_ups = self._provider_flight(
            "arrival",
            "AA123",
            "AAL123",
            operation.sort_date,
            airline_icao="AAL",
            airline_iata="AA",
        )
        non_ups["aircraft"] = {"reg": "N123AA"}
        payload = {
            "arrivals": [arrival, non_ups],
            "departures": [departure],
        }
        original_urlopen, _calls = self._install_provider_payload(payload)
        previous = os.environ.get("AERODATABOX_API_KEY")
        os.environ["AERODATABOX_API_KEY"] = "SUPER-SECRET-RAPIDAPI-KEY"
        try:
            response = self.client.post(
                "/motherbrain/flight-api-test",
                data={"flight_api_action": "pull", "operation_id": str(operation.id)},
                follow_redirects=True,
            )
        finally:
            flight_api_service.urlopen = original_urlopen
            if previous is None:
                os.environ.pop("AERODATABOX_API_KEY", None)
            else:
                os.environ["AERODATABOX_API_KEY"] = previous

        self.assertEqual(response.status_code, 200)
        self.assertIn(b"LAST POLLED UPS FLIGHT DATA", response.data)
        self.assertIn(b"ARRIVALS", response.data)
        self.assertIn(b"DEPARTURES", response.data)
        self.assertIn(b"5X777", response.data)
        self.assertIn(b"UPS777", response.data)
        self.assertIn(b"N777UP", response.data)
        self.assertIn(b"02:25", response.data)
        self.assertIn(b"En Route", response.data)
        self.assertIn(b"5X888", response.data)
        self.assertIn(b"UPS888", response.data)
        self.assertIn(b"N888UP", response.data)
        self.assertIn(b"SDF", response.data)
        self.assertIn(b"Boarding", response.data)
        self.assertNotIn(b"AAL123", response.data)
        self.assertNotIn(b"N123AA", response.data)

    def test_flight_api_test_page_shows_no_ups_last_poll_message(self):
        operation, _settings = self._setup_auto_poll_operation()
        payload = {
            "arrivals": [
                self._provider_flight(
                    "arrival",
                    "AA123",
                    "AAL123",
                    operation.sort_date,
                    airline_icao="AAL",
                    airline_iata="AA",
                )
            ],
            "departures": [],
        }
        original_urlopen, _calls = self._install_provider_payload(payload)
        previous = os.environ.get("AERODATABOX_API_KEY")
        os.environ["AERODATABOX_API_KEY"] = "SUPER-SECRET-RAPIDAPI-KEY"
        try:
            response = self.client.post(
                "/motherbrain/flight-api-test",
                data={"flight_api_action": "pull", "operation_id": str(operation.id)},
                follow_redirects=True,
            )
        finally:
            flight_api_service.urlopen = original_urlopen
            if previous is None:
                os.environ.pop("AERODATABOX_API_KEY", None)
            else:
                os.environ["AERODATABOX_API_KEY"] = previous

        self.assertEqual(response.status_code, 200)
        self.assertIn(b"No UPS arrivals/departures returned by last poll.", response.data)
        self.assertIn(b"UPS ARRIVALS RETURNED", response.data)
        self.assertIn(b"UPS DEPARTURES RETURNED", response.data)
        self.assertNotIn(b"AAL123", response.data)

    def test_flight_api_test_page_matched_table_uses_local_block_in_time(self):
        operation = SortDateOperation(
            gateway_id=self.gateway.id,
            gateway_code=self.gateway.code,
            sort_date=date.today(),
            sort_name="night",
            window_minutes=0,
        )
        settings = ensure_sort_timeline_settings(self.gateway)
        settings.provider_enabled = True
        mission = SortDateMission(
            sort_date_operation=operation,
            gateway_code=self.gateway.code,
            sort_date=operation.sort_date,
            sort_name=operation.sort_name,
            mission_type="arrival",
            mission_source="master",
            wave="1",
            flight_number="5X555",
            origin="SDF",
            destination="RFD",
            timezone="America/Chicago",
            planned_datetime_local=datetime(2026, 6, 1, 2, 0),
            planned_datetime_utc=datetime(2026, 6, 1, 7, 0),
            arrival_status="scheduled",
        )
        db.session.add_all([operation, mission])
        db.session.commit()

        class FakeResponse(_BufferedResponse):
            def __enter__(self):
                return self

            def __exit__(self, _exc_type, _exc, _tb):
                return False

            def _payload_bytes(self):
                return json.dumps(
                    {
                        "arrivals": [
                            {
                                "number": "5X555",
                                "callSign": "UPS555",
                                "airline": {"icao": "UPS", "iata": "5X"},
                                "departure": {"airport": {"iata": "SDF"}},
                                "arrival": {
                                    "airport": {"iata": "RFD"},
                                    "revisedTime": {"local": "2026-06-01T02:35:00"},
                                    "runwayTime": {"local": "2026-06-01T02:40:00"},
                                },
                            }
                        ],
                    }
                ).encode("utf-8")

        def fake_urlopen(request, timeout):
            return FakeResponse()

        original_urlopen = flight_api_service.urlopen
        previous = os.environ.get("AERODATABOX_API_KEY")
        os.environ["AERODATABOX_API_KEY"] = "SUPER-SECRET-RAPIDAPI-KEY"
        flight_api_service.urlopen = fake_urlopen
        try:
            response = self.client.post(
                "/motherbrain/flight-api-test",
                data={"flight_api_action": "pull", "operation_id": str(operation.id)},
                follow_redirects=True,
            )
        finally:
            flight_api_service.urlopen = original_urlopen
            if previous is None:
                os.environ.pop("AERODATABOX_API_KEY", None)
            else:
                os.environ["AERODATABOX_API_KEY"] = previous

        self.assertEqual(response.status_code, 200)
        self.assertIn(b"MATCHED UPS FLIGHTS", response.data)
        self.assertIn(b"02:50 Local Jun 1", response.data)
        self.assertIn(b"PROVIDER 02:40 Local Jun 1", response.data)
        self.assertIn(b"RUNWAY 02:40 Local Jun 1", response.data)
        self.assertNotIn(b"2026-06-01 07:40 UTC", response.data)

    def test_flight_api_test_page_replay_preview_does_not_call_provider_or_mutate(self):
        operation = SortDateOperation(
            gateway_id=self.gateway.id,
            gateway_code=self.gateway.code,
            sort_date=date.today(),
            sort_name="night",
            window_minutes=0,
        )
        settings = ensure_sort_timeline_settings(self.gateway)
        settings.provider_enabled = True
        mission = SortDateMission(
            sort_date_operation=operation,
            gateway_code=self.gateway.code,
            sort_date=operation.sort_date,
            sort_name=operation.sort_name,
            mission_type="arrival",
            mission_source="master",
            wave="1",
            flight_number="UPS1075",
            origin="EWR",
            destination="RFD",
            timezone="America/Chicago",
            planned_datetime_local=datetime(2026, 6, 19, 0, 30),
            planned_datetime_utc=datetime(2026, 6, 19, 5, 30),
            eta_datetime_utc=datetime(2026, 6, 19, 5, 20),
            arrival_status="arrived",
        )
        db.session.add_all([operation, mission])
        db.session.commit()
        payload = {
            "arrivals": [
                {
                    "number": "5X1075",
                    "callSign": "UPS1085",
                    "airline": {"icao": "UPS", "iata": "5X"},
                    "departure": {"airport": {"iata": "EWR"}},
                    "arrival": {
                        "airport": {"iata": "RFD"},
                        "revisedTime": {"local": "2026-06-19T00:52:00"},
                        "runwayTime": {"local": "2026-06-19T00:04:00"},
                    },
                    "aircraft": {"reg": "N1085U", "model": "B763"},
                    "status": "Arrived",
                },
                {
                    "number": "5X999",
                    "callSign": "UPS999",
                    "airline": {"icao": "UPS", "iata": "5X"},
                    "departure": {"airport": {"iata": "SDF"}},
                    "arrival": {"airport": {"iata": "RFD"}, "revisedTime": {"local": "2026-06-19T01:00:00"}},
                    "status": "Expected",
                },
                {
                    "number": "AA123",
                    "callSign": "AAL123",
                    "airline": {"icao": "AAL", "iata": "AA"},
                },
            ],
        }

        def fail_urlopen(_request, _timeout):
            raise AssertionError("Replay page must not call the external provider")

        original_urlopen = flight_api_service.urlopen
        previous = os.environ.get("AERODATABOX_API_KEY")
        os.environ["AERODATABOX_API_KEY"] = "SUPER-SECRET-RAPIDAPI-KEY"
        flight_api_service.urlopen = fail_urlopen
        try:
            response = self.client.post(
                "/motherbrain/flight-api-test",
                data={
                    "flight_api_action": "replay",
                    "operation_id": str(operation.id),
                    "replay_payload": json.dumps(payload),
                },
                follow_redirects=True,
            )
        finally:
            flight_api_service.urlopen = original_urlopen
            if previous is None:
                os.environ.pop("AERODATABOX_API_KEY", None)
            else:
                os.environ["AERODATABOX_API_KEY"] = previous

        db.session.refresh(operation)
        db.session.refresh(mission)
        self.assertEqual(response.status_code, 200)
        self.assertIn(b"REPLAY PROVIDER PAYLOAD", response.data)
        self.assertIn(b"Replay mode preview completed", response.data)
        self.assertIn(b"Replay mode: no external request", response.data)
        self.assertIn(b"PREVIEW ONLY", response.data)
        self.assertIn(b"UPS1085", response.data)
        self.assertIn(b"5X1075", response.data)
        self.assertIn(b"matched by provider flight", response.data)
        self.assertIn(b"PROVIDER NUMBER/CALLSIGN MISMATCH", response.data)
        self.assertIn(b"00:14 Local Jun 19", response.data)
        self.assertIn(b"PROVIDER 00:04 Local Jun 19", response.data)
        self.assertIn(b"UPS999", response.data)
        self.assertNotIn(b">ADD</button>", response.data)
        self.assertNotIn(b"SUPER-SECRET-RAPIDAPI-KEY", response.data)
        self.assertEqual(SortTimelineUsageCounter.query.count(), 0)
        self.assertEqual(FlightApiReviewItem.query.count(), 0)
        self.assertIsNone(operation.flight_api_last_attempted_poll_at_utc)
        self.assertIsNone(operation.flight_api_last_successful_poll_at_utc)
        self.assertIsNone(operation.flight_api_last_failed_poll_at_utc)
        self.assertIsNone(operation.flight_api_next_auto_poll_eligible_at_utc)
        self.assertEqual(mission.eta_datetime_utc, datetime(2026, 6, 19, 5, 20))
        self.assertEqual(mission.arrival_status, "arrived")
        self.assertIsNone(mission.assigned_tail_number)

    def test_flight_api_test_page_replay_invalid_json_is_safe(self):
        operation = SortDateOperation(
            gateway_id=self.gateway.id,
            gateway_code=self.gateway.code,
            sort_date=date.today(),
            sort_name="night",
            window_minutes=0,
        )
        ensure_sort_timeline_settings(self.gateway).provider_enabled = True
        db.session.add(operation)
        db.session.commit()
        os.environ["AERODATABOX_API_KEY"] = "SUPER-SECRET-RAPIDAPI-KEY"
        try:
            response = self.client.post(
                "/motherbrain/flight-api-test",
                data={
                    "flight_api_action": "replay",
                    "operation_id": str(operation.id),
                    "replay_payload": "{not-json",
                },
                follow_redirects=True,
            )
        finally:
            os.environ.pop("AERODATABOX_API_KEY", None)

        self.assertEqual(response.status_code, 200)
        self.assertIn(b"Replay JSON parse error", response.data)
        self.assertIn(b"Replay mode: no external request", response.data)
        self.assertNotIn(b"SUPER-SECRET-RAPIDAPI-KEY", response.data)
        self.assertEqual(SortTimelineUsageCounter.query.count(), 0)
        self.assertEqual(SortDateMission.query.count(), 0)

    def test_flight_api_auto_poll_endpoint_requires_trigger_permission(self):
        self._login_motherbrain_role("auto_poll_operator", "operator")

        response = self._auto_poll_check()

        self.assertEqual(response.status_code, 403)
        payload = response.get_json()
        self.assertFalse(payload["eligible"])
        self.assertTrue(payload["skipped"])
        self.assertEqual(payload["reason"], "Access denied.")

    def test_current_auto_poll_client_still_requires_authentication(self):
        self.client.post("/logout")

        response = self._auto_poll_check()

        self.assertEqual(response.status_code, 302)
        self.assertIn("/login", response.headers["Location"])

    def test_stale_auto_poll_client_is_rejected_before_database_access(self):
        response, counts = self._measure_auto_poll_check(include_protocol=False)

        self.assertEqual(response.status_code, 410)
        self.assertEqual(response.get_json()["poll_action"], "stop")
        self.assertTrue(response.get_json()["terminal"])
        self.assertEqual(counts, {"selects": 0, "writes": 0, "commits": 0})

    def test_flight_api_auto_poll_not_eligible_does_not_call_provider(self):
        _operation, _settings = self._setup_auto_poll_operation(provider_enabled=False)
        calls = []

        def fail_urlopen(_request, _timeout):
            calls.append("called")
            raise AssertionError("Provider should not be called when disabled")

        original_urlopen = flight_api_service.urlopen
        original_operation_lookup = flight_api_service._current_auto_poll_operation
        flight_api_service.urlopen = fail_urlopen
        flight_api_service._current_auto_poll_operation = lambda *_args, **_kwargs: self.fail(
            "Disabled-provider checks must stop before operation resolution"
        )
        self._login_motherbrain_role("auto_disabled_simulator", "simulator")
        try:
            response, counts = self._measure_auto_poll_check()
        finally:
            flight_api_service.urlopen = original_urlopen
            flight_api_service._current_auto_poll_operation = original_operation_lookup

        payload = response.get_json()
        self._assert_auto_poll_payload_shape(payload)
        self.assertEqual(response.status_code, 200)
        self.assertFalse(payload["eligible"])
        self.assertTrue(payload["skipped"])
        self.assertEqual(payload["reason"], "provider disabled")
        self.assertIsNone(payload["current_operation_id"])
        self.assertEqual(payload["poll_action"], "stop")
        self.assertTrue(payload["terminal"])
        self.assertFalse(payload["continue_polling"])
        self.assertEqual(calls, [])
        self.assertEqual(SortTimelineUsageCounter.query.count(), 0)
        self.assertEqual(counts["writes"], 0)
        self.assertEqual(counts["commits"], 0)

    def test_auto_poll_no_operation_is_terminal_and_read_only(self):
        self._configure_auto_poll_test_key()
        settings = ensure_sort_timeline_settings(self.gateway)
        settings.provider_enabled = True
        db.session.commit()
        self._login_motherbrain_role("auto_no_operation_simulator", "simulator")

        response, counts = self._measure_auto_poll_check()

        payload = response.get_json()
        self.assertEqual(response.status_code, 200)
        self.assertEqual(payload["reason"], "no current sort operation")
        self.assertEqual(payload["poll_action"], "stop")
        self.assertTrue(payload["terminal"])
        self.assertFalse(payload["continue_polling"])
        self.assertEqual(counts["writes"], 0)
        self.assertEqual(counts["commits"], 0)

    def test_auto_poll_missing_provider_configuration_is_terminal_and_read_only(self):
        self._setup_auto_poll_operation()
        os.environ.pop("AERODATABOX_API_KEY", None)

        response, counts = self._measure_auto_poll_check()

        payload = response.get_json()
        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            payload["reason"],
            "Flight API provider configuration unavailable",
        )
        self.assertEqual(payload["poll_action"], "stop")
        self.assertTrue(payload["terminal"])
        self.assertFalse(payload["continue_polling"])
        self.assertEqual(counts["writes"], 0)
        self.assertEqual(counts["commits"], 0)

    def test_flight_api_auto_poll_eligible_calls_provider_once_and_returns_counts(self):
        operation, _settings = self._setup_auto_poll_operation()
        mission = self._mission_for_operation(operation, flight_number="UPS0123")
        db.session.add(mission)
        db.session.commit()
        payload = {
            "arrivals": [
                self._provider_flight("arrival", "5X123", "UPS123", operation.sort_date),
                self._provider_flight(
                    "arrival",
                    "AA123",
                    "AAL123",
                    operation.sort_date,
                    airline_icao="AAL",
                    airline_iata="AA",
                ),
            ],
            "departures": [
                self._provider_flight("departure", "5X456", "UPS456", operation.sort_date),
            ],
        }
        original_urlopen, calls = self._install_provider_payload(payload)
        previous = os.environ.get("AERODATABOX_API_KEY")
        os.environ["AERODATABOX_API_KEY"] = "SUPER-SECRET-RAPIDAPI-KEY"
        self._login_motherbrain_role("auto_success_simulator", "simulator")
        try:
            response = self._auto_poll_check()
        finally:
            flight_api_service.urlopen = original_urlopen
            if previous is None:
                os.environ.pop("AERODATABOX_API_KEY", None)
            else:
                os.environ["AERODATABOX_API_KEY"] = previous

        db.session.refresh(operation)
        result = response.get_json()
        self._assert_auto_poll_payload_shape(result)
        self.assertEqual(response.status_code, 200)
        self.assertTrue(result["eligible"])
        self.assertFalse(result["skipped"])
        self.assertTrue(result["attempted"])
        self.assertEqual(len(calls), 1)
        self.assertEqual(result["units_consumed"], 2)
        self.assertEqual(result["matched_arrivals"], 1)
        self.assertEqual(result["matched_departures"], 0)
        self.assertEqual(result["unmatched_arrivals"], 0)
        self.assertEqual(result["unmatched_departures"], 1)
        self.assertEqual(result["non_ups_ignored_arrivals"], 1)
        self.assertEqual(result["review_added"], 1)
        self.assertEqual(result["stale_removed"], 0)
        self.assertIsNotNone(result["last_attempted_poll"])
        self.assertIsNotNone(result["last_successful_poll"])
        self.assertIsNotNone(result["next_auto_poll_eligible_at"])
        self.assertEqual(result["poll_action"], "wait")
        self.assertFalse(result["terminal"])
        self.assertGreaterEqual(result["next_check_seconds"], 60)
        self.assertEqual(operation.flight_api_last_poll_status, "success")
        self.assertIsNone(operation.flight_api_auto_poll_in_progress_at_utc)
        self.assertNotIn(b"SUPER-SECRET-RAPIDAPI-KEY", response.data)

    def test_flight_api_auto_poll_outside_window_returns_not_eligible(self):
        local_now = current_gateway_local_datetime(self.gateway)
        if local_now.hour < 12:
            poll_start, poll_end = time(20, 0), time(21, 0)
        else:
            poll_start, poll_end = time(0, 0), time(1, 0)
        self._setup_auto_poll_operation(poll_start=poll_start, poll_end=poll_end)
        original_run_import = neomotherbrain_routes.run_flight_api_import
        neomotherbrain_routes.run_flight_api_import = lambda *_args, **_kwargs: self.fail(
            "Provider import should not run outside polling window"
        )
        self._login_motherbrain_role("auto_window_simulator", "simulator")
        try:
            response = self._auto_poll_check()
        finally:
            neomotherbrain_routes.run_flight_api_import = original_run_import

        payload = response.get_json()
        self._assert_auto_poll_payload_shape(payload)
        self.assertFalse(payload["eligible"])
        self.assertTrue(payload["skipped"])
        self.assertIn(payload["reason"], {"before API Polling Window", "outside API Polling Window"})
        if payload["reason"] == "before API Polling Window":
            self.assertEqual(payload["poll_action"], "wait")
            self.assertFalse(payload["terminal"])
            self.assertGreaterEqual(payload["next_check_seconds"], 60)
        else:
            self.assertEqual(payload["poll_action"], "stop")
            self.assertTrue(payload["terminal"])
            self.assertFalse(payload["continue_polling"])

    def test_flight_api_auto_poll_minimum_interval_not_elapsed_returns_not_eligible(self):
        operation, _settings = self._setup_auto_poll_operation(minimum_interval=30)
        operation.flight_api_last_attempted_poll_at_utc = datetime.utcnow()
        db.session.commit()
        original_run_import = neomotherbrain_routes.run_flight_api_import
        neomotherbrain_routes.run_flight_api_import = lambda *_args, **_kwargs: self.fail(
            "Provider import should not run before interval elapses"
        )
        self._login_motherbrain_role("auto_interval_simulator", "simulator")
        try:
            response = self._auto_poll_check()
        finally:
            neomotherbrain_routes.run_flight_api_import = original_run_import

        payload = response.get_json()
        self._assert_auto_poll_payload_shape(payload)
        self.assertFalse(payload["eligible"])
        self.assertTrue(payload["skipped"])
        self.assertEqual(payload["reason"], "waiting for auto poll interval")
        self.assertIsNotNone(payload["next_auto_poll_eligible_at"])
        self.assertEqual(payload["poll_action"], "wait")
        self.assertFalse(payload["terminal"])
        self.assertGreaterEqual(payload["next_check_seconds"], 60)

    def test_flight_api_auto_poll_monthly_units_exhausted_returns_not_eligible(self):
        self._setup_auto_poll_operation()
        month_key = current_gateway_local_datetime(self.gateway).strftime("%Y-%m")
        db.session.add(
            SortTimelineUsageCounter(
                gateway_id=self.gateway.id,
                gateway_code=self.gateway.code,
                month_key=month_key,
                attempted_call_count=300,
                units_consumed=600,
            )
        )
        db.session.commit()
        original_run_import = neomotherbrain_routes.run_flight_api_import
        neomotherbrain_routes.run_flight_api_import = lambda *_args, **_kwargs: self.fail(
            "Provider import should not run when budget is exhausted"
        )
        self._login_motherbrain_role("auto_budget_simulator", "simulator")
        try:
            response = self._auto_poll_check()
        finally:
            neomotherbrain_routes.run_flight_api_import = original_run_import

        payload = response.get_json()
        self._assert_auto_poll_payload_shape(payload)
        self.assertFalse(payload["eligible"])
        self.assertTrue(payload["skipped"])
        self.assertEqual(payload["reason"], "monthly API budget exhausted")

    def test_flight_api_auto_poll_in_progress_guard_skips_duplicate_request(self):
        operation, _settings = self._setup_auto_poll_operation()
        operation.flight_api_auto_poll_in_progress_at_utc = datetime.utcnow()
        operation.flight_api_auto_poll_lock_token = "active-lock"
        db.session.commit()
        original_run_import = neomotherbrain_routes.run_flight_api_import
        neomotherbrain_routes.run_flight_api_import = lambda *_args, **_kwargs: self.fail(
            "Provider import should not run while another poll is in progress"
        )
        self._login_motherbrain_role("auto_lock_simulator", "simulator")
        try:
            response = self._auto_poll_check()
        finally:
            neomotherbrain_routes.run_flight_api_import = original_run_import

        payload = response.get_json()
        self._assert_auto_poll_payload_shape(payload)
        self.assertFalse(payload["eligible"])
        self.assertTrue(payload["skipped"])
        self.assertEqual(payload["reason"], "poll already in progress")
        self.assertEqual(payload["poll_action"], "continue")
        self.assertEqual(payload["next_check_seconds"], 60)
        db.session.refresh(operation)
        self.assertEqual(operation.flight_api_auto_poll_lock_token, "active-lock")

    def test_flight_api_auto_poll_provider_failure_clears_lock_and_throttles_retry(self):
        operation, _settings = self._setup_auto_poll_operation()
        calls = []

        def fake_urlopen(request, timeout=20):
            calls.append(request)
            body = BytesIO(b'{"message":"rate limit"}')
            raise HTTPError(request.full_url, 429, "Too Many Requests", hdrs=None, fp=body)

        original_urlopen = flight_api_service.urlopen
        previous = os.environ.get("AERODATABOX_API_KEY")
        os.environ["AERODATABOX_API_KEY"] = "SUPER-SECRET-RAPIDAPI-KEY"
        flight_api_service.urlopen = fake_urlopen
        self._login_motherbrain_role("auto_failure_simulator", "simulator")
        try:
            first = self._auto_poll_check()
            second = self._auto_poll_check()
        finally:
            flight_api_service.urlopen = original_urlopen
            if previous is None:
                os.environ.pop("AERODATABOX_API_KEY", None)
            else:
                os.environ["AERODATABOX_API_KEY"] = previous

        db.session.refresh(operation)
        first_payload = first.get_json()
        second_payload = second.get_json()
        self._assert_auto_poll_payload_shape(first_payload)
        self._assert_auto_poll_payload_shape(second_payload)
        self.assertEqual(first.status_code, 200)
        self.assertEqual(len(calls), 1)
        self.assertTrue(first_payload["eligible"])
        self.assertFalse(first_payload["skipped"])
        self.assertEqual(first_payload["provider_status"], 429)
        self.assertIn("429", first_payload["safe_error_text"])
        self.assertEqual(first_payload["poll_action"], "wait")
        self.assertFalse(first_payload["terminal"])
        self.assertEqual(operation.flight_api_last_poll_status, "failed")
        self.assertIsNotNone(operation.flight_api_last_attempted_poll_at_utc)
        self.assertIsNotNone(operation.flight_api_last_failed_poll_at_utc)
        self.assertIsNotNone(operation.flight_api_next_auto_poll_eligible_at_utc)
        self.assertIsNone(operation.flight_api_auto_poll_in_progress_at_utc)
        self.assertEqual(operation.flight_api_auto_poll_lock_token, "")
        self.assertEqual(second.status_code, 200)
        self.assertFalse(second_payload["eligible"])
        self.assertTrue(second_payload["skipped"])
        self.assertEqual(second_payload["reason"], "waiting for auto poll interval")
        self.assertEqual(len(calls), 1)
        self.assertNotIn(b"SUPER-SECRET-RAPIDAPI-KEY", first.data)

    def test_flight_api_auto_poll_does_not_mutate_master_or_manual_truth(self):
        operation, _settings = self._setup_auto_poll_operation()
        mission = self._mission_for_operation(
            operation,
            flight_number="UPS0999",
            eta_datetime_utc=datetime(2026, 6, 1, 7, 5),
            arrival_status="arrived",
        )
        master_row = MasterFlightSchedule(
            gateway_id=self.gateway.id,
            gateway_code=self.gateway.code,
            sort_name=operation.sort_name,
            mission_type="arrival",
            wave="1",
            flight_number="UPS0999",
            origin="SDF",
            destination="RFD",
            active_days=operation.sort_date.strftime("%A").lower(),
            planned_time_local=time(2, 0),
        )
        db.session.add_all([mission, master_row])
        db.session.commit()
        provider_payload = {
            "arrivals": [
                self._provider_flight("arrival", "5X999", "UPS999", operation.sort_date)
            ]
        }
        original_urlopen, _calls = self._install_provider_payload(provider_payload)
        previous = os.environ.get("AERODATABOX_API_KEY")
        os.environ["AERODATABOX_API_KEY"] = "SUPER-SECRET-RAPIDAPI-KEY"
        self._login_motherbrain_role("auto_manual_truth_simulator", "simulator")
        try:
            response = self._auto_poll_check()
        finally:
            flight_api_service.urlopen = original_urlopen
            if previous is None:
                os.environ.pop("AERODATABOX_API_KEY", None)
            else:
                os.environ["AERODATABOX_API_KEY"] = previous

        db.session.refresh(mission)
        db.session.refresh(master_row)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(mission.arrival_status, "arrived")
        self.assertEqual(MasterFlightSchedule.query.count(), 1)
        self.assertEqual(master_row.planned_time_local, time(2, 0))

    def test_flight_api_review_page_link_visible_for_view_permission(self):
        self._login_motherbrain_role("review_simulator_link", "simulator")

        response = self.client.get("/motherbrain")

        self.assertEqual(response.status_code, 200)
        self.assertIn(b'href="/motherbrain/flight-api-review"', response.data)
        self.assertIn(b"UNMATCHED QUEUE", response.data)

    def test_flight_api_review_page_permission_can_block_link_and_page(self):
        view_rule = PermissionRule.query.filter_by(
            permission_key="neomotherbrain.flight_api_review.view"
        ).one()
        edit_rule = PermissionRule.query.filter_by(
            permission_key="neomotherbrain.flight_api_review.edit"
        ).one()
        view_rule.minimum_role = "master"
        edit_rule.minimum_role = "master"
        db.session.commit()
        self._login_motherbrain_role("review_blocked_simulator", "simulator")

        home_response = self.client.get("/motherbrain")
        blocked_response = self.client.get(
            "/motherbrain/flight-api-review",
            follow_redirects=False,
        )

        self.assertEqual(home_response.status_code, 200)
        self.assertNotIn(b'href="/motherbrain/flight-api-review"', home_response.data)
        self.assertEqual(blocked_response.status_code, 302)
        self.assertEqual(blocked_response.location, "/rfd")

    def test_flight_api_review_page_renders_unmatched_items_for_simulator(self):
        operation = self._review_operation()
        self._review_item(operation, flight_number="5X555", call_sign="UPS555")
        self._login_motherbrain_role("review_simulator", "simulator")

        response = self.client.get(
            f"/motherbrain/flight-api-review?operation_id={operation.id}"
        )

        self.assertEqual(response.status_code, 200)
        self.assertIn(b"Unmatched Queue", response.data)
        self.assertNotIn(b"FLIGHT API REVIEW</h1>", response.data)
        self.assertIn(b"5X555", response.data)
        self.assertIn(b"UPS555", response.data)
        self.assertIn(b"SDF / RFD", response.data)
        self.assertIn(b"02:25 Local Jun 1", response.data)
        self.assertNotIn(b"2026-06-01 07:25 UTC", response.data)
        self.assertIn(b"N555UP", response.data)
        self.assertIn(b"A300", response.data)
        self.assertIn(b"Expected", response.data)
        self.assertIn(b">ADD TO CURRENT SORT</button>", response.data)
        self.assertIn(b"Ignore 5X555 for this sort operation", response.data)
        self.assertIn(b"&times; IGNORE", response.data)

    def test_flight_api_review_shows_provider_unmatched_ups_rows_only(self):
        operation, _settings = self._setup_auto_poll_operation()
        payload = {
            "arrivals": [
                self._provider_flight("arrival", "5X777", "UPS777", operation.sort_date),
                self._provider_flight(
                    "arrival",
                    "AA123",
                    "AAL123",
                    operation.sort_date,
                    airline_icao="AAL",
                    airline_iata="AA",
                ),
            ],
            "departures": [
                self._provider_flight("departure", "5X888", "UPS888", operation.sort_date)
            ],
        }

        result = run_flight_api_import(
            self.gateway,
            operation,
            client=FakeFlightClient(payload),
        )
        self._login_motherbrain_role("review_provider_rows", "simulator")
        response = self.client.get(
            f"/motherbrain/flight-api-review?operation_id={operation.id}"
        )

        self.assertEqual(len(result["review_items"]), 2)
        self.assertEqual(result["non_ups_ignored"], 1)
        self.assertEqual(response.status_code, 200)
        self.assertIn(b"ARRIVAL", response.data)
        self.assertIn(b"5X777", response.data)
        self.assertIn(b"UPS777", response.data)
        self.assertIn(b"SDF / RFD", response.data)
        self.assertIn(b"DEPARTURE", response.data)
        self.assertIn(b"5X888", response.data)
        self.assertIn(b"UPS888", response.data)
        self.assertIn(b"RFD / SDF", response.data)
        self.assertIn(b"API 02:25 Local", response.data)
        self.assertIn(b"no matching mission", response.data)
        self.assertIn(b">ADD TO CURRENT SORT</button>", response.data)
        self.assertIn(b"&times; IGNORE", response.data)
        self.assertNotIn(b"AA123", response.data)
        self.assertNotIn(b"AAL123", response.data)

    def test_flight_api_review_add_provider_unmatched_arrival_and_departure(self):
        operation, _settings = self._setup_auto_poll_operation()
        result = run_flight_api_import(
            self.gateway,
            operation,
            client=FakeFlightClient(
                {
                    "arrivals": [
                        self._provider_flight(
                            "arrival",
                            "5X777",
                            "UPS777",
                            operation.sort_date,
                        )
                    ],
                    "departures": [
                        self._provider_flight(
                            "departure",
                            "5X888",
                            "UPS888",
                            operation.sort_date,
                        )
                    ],
                }
            ),
        )
        self._login_motherbrain_role("review_provider_add", "simulator")

        for item in result["review_items"]:
            response = self.client.post(
                f"/motherbrain/flight-api-review/{item.id}/add",
                data={"operation_id": str(operation.id)},
                follow_redirects=False,
            )
            db.session.refresh(item)
            mission = SortDateMission.query.filter_by(
                sort_date_operation_id=operation.id,
                mission_type=item.mission_type,
                flight_number=item.flight_number,
            ).one()

            self.assertEqual(response.status_code, 302)
            self.assertEqual(item.review_status, "accepted")
            self.assertEqual(item.accepted_mission_id, mission.id)
            self.assertEqual(mission.mission_source, "api")
            self.assertTrue(mission.api_added_current_sort_only)
            self.assertIsNone(mission.master_flight_schedule_id)
            if item.mission_type == "departure":
                self.assertEqual(mission.departure_status, "scheduled")

    def test_flight_api_review_ignore_provider_unmatched_hides_future_polls_for_operation(self):
        operation, _settings = self._setup_auto_poll_operation()
        payload = {
            "arrivals": [
                self._provider_flight("arrival", "5X777", "UPS777", operation.sort_date)
            ]
        }
        first = run_flight_api_import(
            self.gateway,
            operation,
            client=FakeFlightClient(payload),
        )
        review_item = first["review_items"][0]
        self._login_motherbrain_role("review_provider_ignore", "simulator")

        response = self.client.post(
            f"/motherbrain/flight-api-review/{review_item.id}/ignore",
            data={"operation_id": str(operation.id)},
            follow_redirects=False,
        )
        second = run_flight_api_import(
            self.gateway,
            operation,
            client=FakeFlightClient(payload),
        )

        db.session.refresh(review_item)
        self.assertEqual(response.status_code, 302)
        self.assertEqual(review_item.review_status, "ignored")
        self.assertEqual(second["suppressed_review_count"], 1)
        self.assertEqual(second["review_items"], [])
        self.assertEqual(pending_review_items_for_operation(operation), [])

    def test_flight_api_review_departure_rows_show_schedule_api_local_times_and_diff(self):
        from zoneinfo import ZoneInfo
        from datetime import timezone
        for local_date,api_hour,difference in ((date(2026,8,29),'08:00',510),(date(2026,11,3),'08:00',510)):
            with self.subTest(date=local_date):
                next_date=local_date+timedelta(days=1)
                self.app.config['CURRENT_GATEWAY_LOCAL_DATETIME_OVERRIDE']=datetime.combine(local_date,time(22))
                operation=self._review_operation(sort_date=local_date)
                planned=datetime.combine(local_date,time(23,30))
                planned_utc=planned.replace(tzinfo=ZoneInfo('America/Chicago')).astimezone(timezone.utc).replace(tzinfo=None)
                mission=self._mission_for_operation(operation,mission_type='departure',flight_number='UPS0910',
                    origin='RFD',destination='SDF',planned_datetime_local=planned,planned_datetime_utc=planned_utc,arrival_status=None)
                db.session.add(mission)
                self._review_item(operation,mission_type='departure',flight_number='5X910',call_sign='UPS910',origin='RFD',destination='SDF',
                    revised_time_utc=datetime.combine(next_date,time(13 if local_date.month==8 else 14)),review_reason='departure time mismatch')
                db.session.commit();self._login_motherbrain_role('review_departure_diagnostics_'+str(local_date.month),'simulator')
                response=self.client.get(f'/motherbrain/flight-api-review?operation_id={operation.id}')
                self.assertEqual(response.status_code,200)
                text=response.get_data(as_text=True)
                self.assertIn(f'SCHED 23:30 Local {local_date:%b} {local_date.day}',text)
                self.assertIn(f'API {api_hour} Local {next_date:%b} {next_date.day}',text)
                self.assertIn(f'DIFF {difference} MIN',text)
                self.assertIn('departure time mismatch',text)
                self.assertIn(f'Current STD: 23:30 / API STD: {api_hour}',text)

    def test_flight_api_review_page_does_not_leak_api_key_value(self):
        operation = self._review_operation()
        self._review_item(operation)
        self._login_motherbrain_role("review_key_simulator", "simulator")
        os.environ["AERODATABOX_API_KEY"] = "SUPER-SECRET-RAPIDAPI-KEY"
        try:
            response = self.client.get(
                f"/motherbrain/flight-api-review?operation_id={operation.id}"
            )
        finally:
            os.environ.pop("AERODATABOX_API_KEY", None)

        self.assertEqual(response.status_code, 200)
        self.assertNotIn(b"SUPER-SECRET-RAPIDAPI-KEY", response.data)

    def test_flight_api_review_edit_permission_controls_actions(self):
        edit_rule = PermissionRule.query.filter_by(
            permission_key="neomotherbrain.flight_api_review.edit"
        ).one()
        edit_rule.minimum_role = "master"
        operation = self._review_operation()
        review_item = self._review_item(operation)
        db.session.commit()
        self._login_motherbrain_role("review_view_only_simulator", "simulator")

        page_response = self.client.get(
            f"/motherbrain/flight-api-review?operation_id={operation.id}"
        )
        add_response = self.client.post(
            f"/motherbrain/flight-api-review/{review_item.id}/add",
            data={"operation_id": str(operation.id)},
            follow_redirects=False,
        )

        db.session.refresh(review_item)
        self.assertEqual(page_response.status_code, 200)
        self.assertIn(b"VIEW ONLY", page_response.data)
        self.assertNotIn(b">ADD TO CURRENT SORT</button>", page_response.data)
        self.assertEqual(add_response.status_code, 302)
        self.assertEqual(add_response.location, "/rfd")
        self.assertEqual(review_item.review_status, "pending")
        self.assertEqual(SortDateMission.query.count(), 0)

    def test_flight_api_review_add_creates_current_sort_only_mission_not_master_row(self):
        operation = self._review_operation()
        review_item = self._review_item(
            operation,
            flight_number="5X777",
            call_sign="UPS777",
            tail_number="N777UP",
        )
        master_row = MasterFlightSchedule(
            gateway_id=self.gateway.id,
            gateway_code=self.gateway.code,
            sort_name=operation.sort_name,
            mission_type="arrival",
            wave="1",
            flight_number="5X111",
            aircraft_type="A300",
            origin="SDF",
            destination="RFD",
            active_days="monday",
            planned_time_local=time(2, 0),
            timezone="America/Chicago",
            active=True,
        )
        manual_mission = self._mission_for_operation(
            operation,
            flight_number="5X999",
            arrival_status="arrived",
        )
        db.session.add_all([master_row, manual_mission])
        db.session.commit()
        self._login_motherbrain_role("review_add_simulator", "simulator")

        response = self.client.post(
            f"/motherbrain/flight-api-review/{review_item.id}/add",
            data={"operation_id": str(operation.id)},
            follow_redirects=False,
        )

        mission = SortDateMission.query.filter_by(flight_number="5X777").one()
        db.session.refresh(review_item)
        db.session.refresh(manual_mission)
        self.assertEqual(response.status_code, 302)
        self.assertIn("/motherbrain/flight-api-review", response.location)
        self.assertEqual(mission.sort_date_operation_id, operation.id)
        self.assertEqual(mission.mission_source, "api")
        self.assertTrue(mission.api_added_current_sort_only)
        self.assertIsNone(mission.master_flight_schedule_id)
        self.assertEqual(mission.assigned_tail_number, "N777UP")
        self.assertEqual(review_item.review_status, "accepted")
        self.assertEqual(review_item.accepted_mission_id, mission.id)
        self.assertEqual(MasterFlightSchedule.query.count(), 1)
        self.assertEqual(manual_mission.arrival_status, "arrived")

    def test_flight_api_review_add_rejects_item_outside_selected_operation(self):
        selected_operation = self._review_operation(sort_name="night")
        other_operation = self._review_operation(sort_name="day")
        review_item = self._review_item(other_operation, flight_number="5X888")
        db.session.commit()
        self._login_motherbrain_role("review_wrong_op_simulator", "simulator")

        response = self.client.post(
            f"/motherbrain/flight-api-review/{review_item.id}/add",
            data={"operation_id": str(selected_operation.id)},
            follow_redirects=False,
        )

        db.session.refresh(review_item)
        self.assertEqual(response.status_code, 302)
        self.assertEqual(review_item.review_status, "pending")
        self.assertEqual(SortDateMission.query.count(), 0)

    def test_flight_api_review_ignore_hides_same_operation_not_future_operation(self):
        operation = self._review_operation()
        future_operation = self._review_operation(
            sort_name="night",
            sort_date=date.today() + timedelta(days=1),
        )
        current_item = self._review_item(
            operation,
            flight_number="5X444",
            review_key="arrival:ups444",
        )
        future_item = self._review_item(
            future_operation,
            flight_number="5X444",
            review_key="arrival:ups444",
        )
        db.session.commit()
        self._login_motherbrain_role("review_ignore_simulator", "simulator")

        response = self.client.post(
            f"/motherbrain/flight-api-review/{current_item.id}/ignore",
            data={"operation_id": str(operation.id)},
            follow_redirects=False,
        )

        db.session.refresh(current_item)
        db.session.refresh(future_item)
        self.assertEqual(response.status_code, 302)
        self.assertEqual(current_item.review_status, "ignored")
        self.assertEqual(future_item.review_status, "pending")
        self.assertEqual(pending_review_items_for_operation(operation), [])
        self.assertEqual(pending_review_items_for_operation(future_operation), [future_item])

    def _review_operation(self, sort_name="night", sort_date=None):
        # A manual current sort must have provenance and a deterministic local day.
        if "CURRENT_GATEWAY_LOCAL_DATETIME_OVERRIDE" not in self.app.config:
            self.app.config["CURRENT_GATEWAY_LOCAL_DATETIME_OVERRIDE"] = datetime.combine(
                sort_date or date.today(), time(22, 0)
            )
        operation = SortDateOperation(
            generated_by_user_id=User.query.filter_by(username="Kessler").one().id,
            gateway_id=self.gateway.id,
            gateway_code=self.gateway.code,
            sort_date=sort_date or date.today(),
            sort_name=sort_name,
            window_minutes=0,
        )
        db.session.add(operation)
        db.session.commit()
        return operation

    def _review_item(
        self,
        operation,
        mission_type="arrival",
        flight_number="5X555",
        call_sign="UPS555",
        review_key=None,
        tail_number="N555UP",
        origin=None,
        destination=None,
        revised_time_utc=None,
        review_reason="no matching mission",
    ):
        item = FlightApiReviewItem(
            sort_date_operation_id=operation.id,
            gateway_id=self.gateway.id,
            gateway_code=self.gateway.code,
            sort_date=operation.sort_date,
            sort_name=operation.sort_name,
            mission_type=mission_type,
            review_key=review_key or f"{mission_type}:{flight_number}:{operation.id}",
            review_status="pending",
            flight_number=flight_number,
            call_sign=call_sign,
            origin=origin or ("SDF" if mission_type == "arrival" else "RFD"),
            destination=destination or ("RFD" if mission_type == "arrival" else "SDF"),
            revised_time_utc=revised_time_utc or datetime(2026, 6, 1, 7, 25),
            tail_number=tail_number,
            aircraft_model="A300",
            api_status="Expected",
        )
        item.review_reason = review_reason
        db.session.add(item)
        db.session.commit()
        return item

    def _mission_for_operation(self, operation, flight_number="5X999", **overrides):
        values = {
            "sort_date_operation": operation,
            "sort_date": operation.sort_date,
            "gateway_code": operation.gateway_code,
            "sort_name": operation.sort_name,
            "mission_type": "arrival",
            "mission_source": "manual",
            "wave": "1",
            "flight_number": flight_number,
            "origin": "SDF",
            "destination": "RFD",
            "timezone": "America/Chicago",
            "planned_datetime_local": datetime.combine(operation.sort_date, time(2, 0)),
            "planned_datetime_utc": datetime.combine(operation.sort_date, time(7, 0)),
            "planned_source": "manual",
            "arrival_status": "scheduled",
        }
        values.update(overrides)
        return SortDateMission(**values)


if __name__ == "__main__":
    unittest.main()
