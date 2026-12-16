"""Owner-approved failure policy, using only the disposable #87 fixture."""

from contextlib import contextmanager, nullcontext
from datetime import timedelta, timezone
from pathlib import Path
from threading import Thread
import unittest
from unittest.mock import Mock, patch

from flask import has_request_context, request
from sqlalchemy import event, func, select, update
from werkzeug.serving import make_server

from app.extensions import db
from app.models import SortDateMission, SortDateOperation
from app.services.live_screen_refresh import save_live_screen_refresh_override
from app.services.neoermac_live_refresh import NEOERMAC_REFRESH_KEYS
from app.services.node_finalization import AUDIT, CAPSULE, current_state
from tests.test_neoermac_snapshot_pilot import (
    OPEN, PASSPHRASE, SCREENS, SORT_DATE, URI, disposable_fixture, disposable_writer_binding, set_session, state_path,
)
from tests.test_neorain_sort_refresh import configure_sort_window


UTC_OPEN = OPEN.astimezone(timezone.utc).replace(tzinfo=None)


@unittest.skipUnless(URI, "Disposable PostgreSQL required")
class UncertainFinalization(unittest.TestCase):
    def policy(self, app, op):
        self.enterContext(disposable_writer_binding(app))
        app.config.update(NEOERMAC_PILOT_COORDINATED_WRITES=True, NEOERMAC_PILOT_ARM_DEADLINES=True)
        with app.app_context():
            row = current_state(op, "ermac")
        peer = Mock()
        peer.window_status.return_value = ((row["opens_at"], row["closes_at"]), True)
        peer.reserve.return_value = False
        peer.stage_schedule.side_effect = lambda *_: nullcontext(lambda: None)
        self.enterContext(patch("app.services.neoermac_snapshot_pilot.local_peer", return_value=peer))
        return peer

    def test_unbound_database_cannot_arm_or_publish_finalization(self):
        with disposable_fixture() as (app, op, _, _):
            app.config.update(NEOERMAC_PILOT_COORDINATED_WRITES=True, NEOERMAC_PILOT_ARM_DEADLINES=True)
            with app.app_context():
                initial = current_state(op, "ermac")
                peer = Mock()
                peer.window_status.return_value = ((initial["opens_at"], initial["closes_at"]), True)
                with patch("app.services.neoermac_snapshot_pilot.local_peer", return_value=peer):
                    db.session.execute(update(SortDateMission).values(ramp_load_completed_at_utc=UTC_OPEN))
                    db.session.commit()
                    peer.reserve.assert_not_called()
                    self.assertEqual(current_state(op, "ermac")["phase"], "suspended")
                    client = app.test_client()
                    set_session(app, client)
                    packet = client.get(state_path("view-outbound")).get_json()
                    self.assertTrue(packet["changed"])
                    self.assertNotIn("lifecycle", packet)

    def test_unowned_save_direct_delivery_per_screen_and_idempotent_missed_audit(self):
        with disposable_fixture() as (app, op, _, _):
            self.policy(app, op)
            client = app.test_client()
            set_session(app, client)
            with app.app_context():
                operation = db.session.get(SortDateOperation, op)
                for key, seconds in zip(NEOERMAC_REFRESH_KEYS, (5, 10, 15, 30)):
                    save_live_screen_refresh_override(operation.gateway, key, seconds)
                db.session.execute(update(SortDateMission).values(ramp_load_completed_at_utc=UTC_OPEN))
                db.session.commit()
                self.assertEqual(current_state(op, "ermac")["phase"], "suspended")
                mission = SortDateMission.query.order_by(SortDateMission.id).first()
                mission.flight_number = "UPS9977"
                db.session.commit()
            for screen, seconds in zip(SCREENS, (5, 10, 15, 30)):
                with self.subTest(screen=screen):
                    packet = client.get(state_path(screen)).get_json()
                    self.assertTrue(packet["changed"])
                    self.assertNotIn("lifecycle", packet)
                    status = packet["state"]["refresh"] if screen == "door-view" else packet["refresh"]
                    self.assertTrue(status["auto_refresh_enabled"])
                    self.assertEqual(status["live_screen_refresh_interval_ms"], seconds * 1000)
                    if screen == "view-outbound":
                        self.assertIn("UPS9977", packet["content_html"])
            app.config["CURRENT_GATEWAY_LOCAL_DATETIME_OVERRIDE"] = OPEN + timedelta(minutes=16)
            for _ in range(2):
                self.assertTrue(client.get(state_path("view-outbound")).get_json()["changed"])
            with app.app_context():
                receipts = db.session.execute(select(AUDIT).where(AUDIT.c.operation_id == op)
                                              .order_by(AUDIT.c.generation)).all()
                self.assertEqual([r.kind for r in receipts], ["finalization_suspended", "finalization_missed"])
                self.assertEqual(receipts[-1].details["scheduled_for"], (UTC_OPEN + timedelta(minutes=15)).isoformat())
                self.assertEqual(receipts[-1].recorded_at, UTC_OPEN + timedelta(minutes=16))
                self.assertIsNone(current_state(op, "ermac")["deadline"])
                self.assertEqual(db.session.scalar(select(func.count()).select_from(CAPSULE)), 0)

    def test_rollback_on_open_signed_screens_retains_the_earliest_cutoff(self):
        with disposable_fixture() as (app, op, directory, _):
            peer = self.policy(app, op)
            normal = peer.window_status.return_value
            client = app.test_client()
            set_session(app, client)
            self.assertEqual(client.get("/neoermac/view-outbound").status_code, 200)
            urls = [state_path(screen) + f"&snapshot_operation={op}" for screen in SCREENS]
            for url in urls:
                self.assertIn("lifecycle", client.get(url).get_json())
            early_end = normal[0][1] - timedelta(hours=1)
            peer.window_status.return_value = ((normal[0][0], early_end), True)
            packet = client.get(urls[2]).get_json()
            self.assertNotIn("lifecycle", packet)
            self.assertEqual(packet["refresh"]["physical_sort_end_ms"],
                             int(early_end.replace(tzinfo=timezone.utc).timestamp() * 1000))
            peer.window_status.return_value = normal
            (Path(directory) / ".canonical-direct").touch()
            for url in urls:
                packet = client.get(url).get_json()
                self.assertNotIn("lifecycle", packet)
                self.assertTrue(packet["changed"])
                status = packet.get("refresh") or packet["state"]["refresh"]
                self.assertTrue(status["auto_refresh_enabled"])
                self.assertEqual(status["physical_sort_end_ms"], int(normal[0][1].replace(tzinfo=timezone.utc).timestamp()*1000))
            # A cutoff can be withdrawn after this request entered but before
            # its canonical response leaves the service.
            peer.window_status.side_effect = [normal, (None, True)]
            self.assertEqual(set(client.get(urls[2]).get_json()), {"ok", "changed", "refresh"})
            peer.window_status.side_effect = None
            peer.window_status.return_value = (None, True)
            with app.app_context():
                engine = db.engine
            checkouts = []
            def checkout(*_):
                checkouts.append(1)
            event.listen(engine, "checkout", checkout)
            try:
                for url in urls:
                    packet = client.get(url).get_json()
                    self.assertFalse(packet["refresh"]["auto_refresh_enabled"])
                    self.assertFalse(packet["changed"])
                self.assertEqual(checkouts, [])
            finally:
                event.remove(engine, "checkout", checkout)

    def test_current_finalized_screen_reflects_corrections_and_preserves_archived_capture(self):
        with disposable_fixture() as (app, op, _, _):
            client = app.test_client()
            set_session(app, client)
            with app.app_context():
                db.session.execute(update(SortDateMission).values(ramp_load_completed_at_utc=UTC_OPEN))
                db.session.commit()
            app.config["CURRENT_GATEWAY_LOCAL_DATETIME_OVERRIDE"] = OPEN + timedelta(minutes=15)
            captured = client.get(state_path("view-outbound")).get_json()
            self.assertEqual(captured["lifecycle"]["state"], "finalized")
            generation = captured["lifecycle"]["generation"]
            archive = f"/neoermac/finalized/{op}/{generation}/outbound"
            original = client.get(archive).get_json()
            self.assertIn("UPS8700", captured["content_html"])
            self.policy(app, op)
            with app.app_context():
                mission = SortDateMission.query.filter_by(flight_number="UPS8700").one()
                identity = mission.id
                mission.flight_number = "UPS9901"
                db.session.commit()
                self.assertEqual(db.session.get(SortDateMission, identity).flight_number, "UPS9901")
            fresh = client.get(state_path("view-outbound", captured["revision"])).get_json()
            self.assertEqual(fresh["lifecycle"]["generation"], generation)
            self.assertFalse(fresh["refresh"]["auto_refresh_enabled"])
            self.assertTrue(fresh["changed"])
            self.assertIn("UPS9901", fresh["content_html"])
            self.assertEqual(client.get(archive).get_json(), original)

    def test_lost_host_receipt_settled_only_on_later_physical_sort(self):
        with disposable_fixture() as (app, previous, _, _):
            with app.app_context():
                db.session.execute(update(SortDateMission).values(ramp_load_completed_at_utc=UTC_OPEN))
                db.session.commit()
                self.assertEqual(current_state(previous, "ermac")["phase"], "grace")
                old = db.session.get(SortDateOperation, previous)
                tomorrow = SORT_DATE + timedelta(days=1)
                configure_sort_window(old.gateway, tomorrow)
                new = SortDateOperation(gateway=old.gateway, gateway_code=old.gateway_code,
                                        sort_date=tomorrow, sort_name=old.sort_name)
                db.session.add(new)
                db.session.commit()
                new_id = new.id
            peer = self.policy(app, previous)
            next_window = tuple(t + timedelta(days=1) for t in peer.window_status.return_value[0])
            client = app.test_client()
            set_session(app, client)
            peer.window_status.return_value = (None, False)
            app.config["CURRENT_GATEWAY_LOCAL_DATETIME_OVERRIDE"] = OPEN.replace(hour=12)
            self.assertEqual(client.get("/neoermac/view-outbound").status_code, 200)
            with app.app_context():
                self.assertEqual(current_state(previous, "ermac")["phase"], "grace")
            app.config["CURRENT_GATEWAY_LOCAL_DATETIME_OVERRIDE"] = OPEN + timedelta(days=1)
            peer.window_status.side_effect = lambda gateway, operation: (next_window, True) if operation == new_id else (None, False)
            self.assertEqual(client.get("/neoermac/view-outbound").status_code, 200)
            with app.app_context():
                self.assertEqual(current_state(previous, "ermac")["phase"], "suspended")
                self.assertEqual(db.session.scalar(select(func.count()).select_from(AUDIT)
                    .where(AUDIT.c.operation_id == previous, AUDIT.c.kind == "finalization_missed")), 1)
                self.assertEqual(db.session.scalar(select(func.count()).select_from(CAPSULE)), 0)

    def test_chromium_webkit_open_tab_cutoff_and_withdrawn_schedule(self):
        from playwright.sync_api import sync_playwright
        from app.models import SortTimelineSortSetting
        from app.services.google_motherbrain_live_polling import set_google_motherbrain_live_polling_enabled

        with disposable_fixture() as (app, op, _, _):
            peer = self.policy(app, op)
            normal = peer.window_status.return_value
            # Use the real eligibility, endpoint, session and cutoff guards. Only
            # replace the external poll execution in this disposable browser test.
            self.enterContext(patch("app.neomotherbrain.routes.execute_google_motherbrain_live_poll",
                                    side_effect=lambda _: {"status": "not_due"}))
            with app.app_context():
                engine = db.engine
                gateway = current_state(op, "ermac")["gateway_id"]
                set_google_motherbrain_live_polling_enabled(db.session.get(SortDateOperation, op).gateway, "night", True)
                db.session.commit()
            @contextmanager
            def stage(gateways, proposed):
                # Windows browser fixture substitutes only host storage. The
                # actual ORM clock writer supplies and seals the committed window.
                self.assertIn(gateway, gateways)
                peer.window_status.return_value = (None, False)
                def commit():
                    peer.window_status.return_value = (proposed.get((gateway, op)), True)
                yield commit
            peer.stage_schedule.side_effect = stage
            checkouts = []
            refused = []
            @app.after_request
            def record_refusal(response):
                if response.headers.get("X-Neo-Ermac-Physical-End") == "0":
                    refused.append((request.endpoint, response.get_json()))
                return response
            def checkout(*_):
                if has_request_context():
                    checkouts.append(1)
            event.listen(engine, "checkout", checkout)
            server = make_server("127.0.0.1", 0, app, threaded=True)
            Thread(target=server.serve_forever, daemon=True).start()
            try:
                with sync_playwright() as playwright:
                    for browser_name, width in (("chromium", 1440), ("webkit", 390)):
                        with self.subTest(engine=browser_name), getattr(playwright, browser_name).launch() as browser:
                            context = browser.new_context(viewport={"width": width, "height": 850},
                                                          is_mobile=width < 500, has_touch=width < 500)
                            origin = f"http://127.0.0.1:{server.server_port}"
                            login = context.new_page()
                            login.goto(origin + "/login")
                            login.locator("[name=email]").fill("pilot0@example.test")
                            login.locator("[name=password]").fill(PASSPHRASE)
                            login.locator('form button[type=submit]').first.click()
                            login.wait_for_url(lambda url: "/login" not in url)
                            login.close()
                            for screen in SCREENS:
                                with self.subTest(screen=screen):
                                    peer.window_status.return_value = normal
                                    def change_close(at):
                                        with app.app_context():
                                            setting = SortTimelineSortSetting.query.filter_by(sort_name="night").one()
                                            setting.sort_window_end_local = at.time().replace(tzinfo=None)
                                            db.session.commit()
                                    scheduled_close = normal[0][1].replace(tzinfo=timezone.utc).astimezone(OPEN.tzinfo)
                                    change_close(scheduled_close)
                                    page = context.new_page()
                                    page.clock.install(time=OPEN)
                                    address = f"{origin}/neoermac/{screen}" + ("?door=D1" if screen == "door-view" else "")
                                    def is_state(reply):
                                        return f"/{screen}/state?" in reply.url
                                    def is_heartbeat(reply):
                                        return "/motherbrain/google-live-poll/execute?snapshot_operation=" in reply.url
                                    def is_renewal(reply):
                                        return "/csrf-token?snapshot_operation=" in reply.url
                                    with page.expect_response(is_heartbeat) as pulse, page.expect_response(is_state) as initial:
                                        page.goto(address)
                                    self.assertEqual(pulse.value.json(), {"status": "not_due", "continue_heartbeat": True})
                                    self.assertTrue(initial.value.json()["refresh"]["auto_refresh_enabled"])
                                    wire = []
                                    def collect(req):
                                        if req.resource_type in {"fetch", "xhr", "document"}:
                                            wire.append(req.url)
                                    page.on("request", collect)
                                    page.clock.set_system_time(scheduled_close)
                                    page.clock.fast_forward(60000)
                                    page.wait_for_timeout(100)
                                    self.assertEqual(wire, [])
                                    page.clock.set_system_time(OPEN)
                                    with page.expect_response(is_heartbeat), page.expect_response(is_state):
                                        page.reload()
                                    wire.clear()
                                    change_close(OPEN)
                                    self.assertEqual(peer.window_status.return_value, (None, True))
                                    checkouts.clear()
                                    refused.clear()
                                    stopped = []
                                    page.on("response", lambda r: stopped.append(r) if is_state(r) or is_heartbeat(r) or is_renewal(r) else None)
                                    # Each existing automatic transport can be the first to learn of closure.
                                    if screen == "building-lineup":
                                        page.evaluate("""() => {
                                            const {endpoint, clientVersion} = document.querySelector('[data-google-live-poll-heartbeat]').dataset;
                                            void window.fetch(endpoint, {method: 'POST', headers: {
                                                'X-Neo-Google-Live-Poll-Client': clientVersion}}).then(r => r.json()); }""")
                                    elif screen == "view-outbound":
                                        page.evaluate("""() => { void window.fetch(window.NeoErmacScheduled.renewalUrl(
                                            document.querySelector('meta[name=csrf-token]').dataset.renewUrl),
                                            {headers: {'X-CSRF-Renewal':'1'}}).then(r => r.json()); }""")
                                    # A pull edit may overlap the cutoff response. It must protect
                                    # the draft, but cannot suppress the instruction to stop.
                                    if screen == "door-view":
                                        page.evaluate("window.editTicket = window.neoErmacBeginPullSave()")
                                    page.clock.fast_forward(10000)
                                    page.wait_for_timeout(250)
                                    if screen == "door-view":
                                        page.evaluate("window.neoErmacEndPullSave(window.editTicket)")
                                    page.evaluate("""() => {
                                        document.dispatchEvent(new Event("visibilitychange"));
                                        window.dispatchEvent(new Event("pageshow"));
                                    }""")
                                    page.clock.fast_forward(60000)
                                    page.wait_for_timeout(150)
                                    self.assertLessEqual(len(wire), 1, wire)
                                    self.assertEqual(len(stopped), len(wire))
                                    self.assertEqual(len(refused), len(wire))
                                    if screen in {"building-lineup", "view-outbound"}:
                                        self.assertEqual(len(refused), 1)
                                    self.assertEqual(checkouts, [])
                                    for endpoint, packet in refused:
                                        if endpoint in {"neomotherbrain.execute_google_live_poll", "auth.renew_csrf"}:
                                            self.assertEqual(packet, {"continue_heartbeat": False, "status": "outside_sort_window"})
                                            continue
                                        self.assertFalse(packet["changed"])
                                        self.assertFalse(packet["refresh"]["auto_refresh_enabled"])
                                        self.assertEqual(set(packet), {"changed", "ok", "refresh"})
                                    page.close()
                            context.close()
            finally:
                server.shutdown()
                server.server_close()
                event.remove(engine, "checkout", checkout)
