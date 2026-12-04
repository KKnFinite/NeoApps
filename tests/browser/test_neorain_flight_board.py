from datetime import timedelta, timezone
import unittest
from zoneinfo import ZoneInfo

from playwright.sync_api import expect

from app.extensions import db
from app.models import SortDateMission, SortDateOperation, StaffingPerson, StaffingUnit, StaffingWorkAssignment, User
from app.services.google_rain_integration_mode import NEO_ONLY, set_rain_integration_mode
from app.services.parking_plan import set_tail_operational_status
from tests.browser import test_neorain_compact_overrides as rain_fixture


class FlightBoardBrowserTest(unittest.TestCase):
    def test_desktop_crew_admin_and_watcher_workflows(self):
        self.exercise_crew_admin_and_watcher("chromium", 1440)

    def test_phone_crew_admin_and_watcher_workflows(self):
        self.exercise_crew_admin_and_watcher("webkit", 320)

    def exercise_crew_admin_and_watcher(self, engine, width):
        Host = rain_fixture.CompactRainBrowserTest
        Host.setUpClass()
        self.addCleanup(Host.tearDownClass)
        fixture = Host.fixture
        with fixture.app.app_context():
            parent = None
            for kind, name in (("sort", "Night"), ("operation", "Ramp"),
                               ("department", "Load Planning"), ("work_area", "Crew Admin")):
                parent = StaffingUnit(unit_type=kind, name=name, parent=parent)
                db.session.add(parent)
            person = StaffingPerson(employee_id="RAIN-122", first_name="Alexandria",
                                    last_name="Long Crew Admin Name", classification="seasonal")
            db.session.add(StaffingWorkAssignment(person=person, work_area=parent))
            db.session.commit()

        def authenticated_page(browser, username, *, javascript=True):
            client = fixture.app.test_client()
            with fixture.app.app_context():
                user = User.query.filter_by(username=username).one()
                user_id, version = str(user.id), user.auth_session_version or 1
            with client.session_transaction() as session:
                session.update(_user_id=user_id, _fresh=True, auth_session_version=version)
            cookie = client.get_cookie(fixture.app.config["SESSION_COOKIE_NAME"])
            mobile = engine == "webkit"
            context = browser.new_context(viewport={"width": width, "height": 840}, is_mobile=mobile,
                                          has_touch=mobile, device_scale_factor=2 if mobile else 1,
                                          service_workers="block", java_script_enabled=javascript)
            context.add_cookies([{"name": cookie.key, "value": cookie.value, "url": fixture.origin}])
            page = context.new_page()
            page.clock.install(time=Host.sort_time.replace(tzinfo=ZoneInfo("America/Chicago")))
            return page

        with getattr(fixture.pw, engine).launch() as browser:
            editor = authenticated_page(browser, "drawer-admin")
            fixture().ready(editor, "/neorain/inbound")
            board = editor.locator("[data-neorain-board-page]")
            crew = board.locator("[data-neorain-crew-collapse]")
            crew.locator("summary").click()
            create = crew.locator(".neorain-crew-admin-card--add")
            create.get_by_label("Alpha").check()
            create.get_by_label("Printer #").fill("PR-42")
            create.get_by_label("Van #").fill("VAN-6")
            self.assert_flow_fits(editor, board)
            printer = create.get_by_label("Printer #")
            printer.fill("P" * 65)
            with editor.expect_response(lambda reply: reply.request.method == "POST" and reply.url.endswith("/crew-admin")) as rejected:
                create.get_by_role("button", name="ADD CREW ADMIN").click()
            self.assertEqual(rejected.value.status, 400)
            error = create.locator("[name=printer_number] + .form-feedback-field")
            expect(error).to_have_text("Printer must be 64 characters or fewer.")
            expect(error).to_have_css("color", "rgb(255, 176, 184)")
            expect(printer).to_be_focused()
            expect(printer).to_have_value("P" * 65)
            expect(create.get_by_label("Van #")).to_have_value("VAN-6")
            expect(create.get_by_label("Alpha")).to_be_checked()
            printer.fill("PR-42")
            with editor.expect_response(lambda reply: reply.request.method == "POST" and reply.url.endswith("/crew-admin")) as saved:
                create.get_by_role("button", name="ADD CREW ADMIN").click()
            self.assertEqual(saved.value.status, 200)
            assigned = crew.locator(".neorain-crew-admin-card:not(.neorain-crew-admin-card--add)")
            expect(assigned.get_by_label("Printer #")).to_have_value("PR-42")
            expect(assigned.get_by_text("Crew Admin saved.")).to_have_css("color", "rgb(162, 242, 196)")
            assigned.get_by_label("Van #").fill("VAN-7")
            with editor.expect_response(lambda reply: reply.request.method == "POST" and reply.url.endswith("/crew-admin")) as saved:
                assigned.get_by_role("button", name="SAVE", exact=True).click()
            self.assertEqual(saved.value.status, 200)
            expect(assigned.get_by_label("Van #")).to_have_value("VAN-7")

            watcher = authenticated_page(browser, "drawer-watcher")
            for direction in ("inbound", "outbound"):
                fixture().ready(watcher, "/neorain/" + direction)
                watch_board = watcher.locator("[data-neorain-board-page]")
                if engine == "webkit":
                    watch_board.locator("[data-neorain-mobile-row-open]").click()
                self.assertEqual(watch_board.locator("input:enabled:visible, textarea:enabled:visible, select:enabled:visible").count(), 0)
                self.assertEqual(watch_board.locator(".neorain-mission-tools").count(), 0)
                if direction == "inbound":
                    watch_board.locator("[data-neorain-crew-collapse] summary").click()
                    expect(watch_board.locator(".neorain-crew-admin-readonly")).to_contain_text("VAN-7")
                self.assert_flow_fits(watcher, watch_board)
            watcher.close()

            with editor.expect_response(lambda reply: reply.request.method == "POST" and reply.url.endswith("/crew-admin")) as removed:
                assigned.get_by_role("button", name="REMOVE", exact=True).click()
            self.assertEqual(removed.value.status, 200)
            expect(crew.locator("summary")).to_contain_text("0 assigned")
            expect(crew.get_by_text("Crew Admin removed.")).to_have_css("color", "rgb(162, 242, 196)")

            native = authenticated_page(browser, "drawer-admin", javascript=False)
            native.goto(fixture.origin + "/neorain/inbound")
            native_crew = native.locator("[data-neorain-crew-collapse]")
            native_crew.locator("summary").click()
            create = native_crew.locator(".neorain-crew-admin-card--add")
            create.get_by_label("Echo").check()
            create.get_by_label("Van #").fill("VAN-NATIVE")
            create.get_by_label("Printer #").fill("P" * 65)
            with native.expect_navigation(wait_until="load") as rejected:
                create.get_by_role("button", name="ADD CREW ADMIN").click()
            self.assertEqual(rejected.value.status, 400)
            expect(create.locator("[name=printer_number] + .form-feedback-field")).to_have_css(
                "color", "rgb(255, 176, 184)")
            expect(create.get_by_label("Printer #")).to_have_value("P" * 65)
            expect(create.get_by_label("Van #")).to_have_value("VAN-NATIVE")
            expect(create.get_by_label("Echo")).to_be_checked()
            create.get_by_label("Printer #").fill("PR-NATIVE")
            with native.expect_navigation(wait_until="load"):
                create.get_by_role("button", name="ADD CREW ADMIN").click()
            expect(native_crew.get_by_text("Crew Admin saved.")).to_have_css("color", "rgb(162, 242, 196)")

    def test_desktop_direction_drafts_and_refresh(self):
        self.exercise_direction("chromium", 1440)

    def test_phone_direction_drafts_and_refresh(self):
        self.exercise_direction("webkit", 320)

    def test_native_tail_and_delay_actions(self):
        host = rain_fixture.CompactRainBrowserTest
        host.setUpClass()
        self.addCleanup(host.tearDownClass)
        fixture = host.fixture
        with fixture.app.app_context():
            mission = db.session.get(SortDateMission, host.ids["arrival"])
            departure = db.session.get(SortDateMission, host.ids["departure"])
            departure.assigned_tail_number = "N987UP"
            set_tail_operational_status(mission.sort_date_operation, "N123UP", "normal")
            set_tail_operational_status(mission.sort_date_operation, "N987UP", "normal")
            db.session.commit()
        for engine, width in (("chromium", 1440), ("webkit", 390)):
            with self.subTest(engine=engine), getattr(fixture.pw, engine).launch() as browser:
                # Sign in normally and pass the resulting browser session to a context
                # with JavaScript disabled. The forms still use actual CSRF tokens.
                signed_in = browser.new_page()
                host().login_for_sort(signed_in)
                context = browser.new_context(storage_state=signed_in.context.storage_state(),
                    viewport={"width": width, "height": 844}, java_script_enabled=False,
                    is_mobile=engine == "webkit", has_touch=engine == "webkit")
                page = context.new_page()
                page.goto(fixture.origin + "/neorain/outbound")
                tools = page.locator("#rain-tail-tools")
                tools.locator("summary").click()
                for number, action, next_action in (
                    ("N987UP", "MARK HOT", "CLEAR HOT"), ("N987UP", "CLEAR HOT", "MARK HOT"),
                    ("N123UP", "MARK SPARE", "CLEAR SPARE"), ("N123UP", "CLEAR SPARE", "MARK SPARE"),
                ):
                    tail = tools.locator("form").filter(has_text=number)
                    with page.expect_navigation(wait_until="load"):
                        tail.get_by_role("button", name=action, exact=True).click()
                    expect(tail.get_by_text("Tail state saved.")).to_have_css("color", "rgb(162, 242, 196)")
                    expect(tail.get_by_role("button", name=next_action, exact=True)).to_be_visible()
                spare = tools.locator("form:has([value=add_spare])")
                spare.locator("[name=tail_number]").fill("N123UP")
                spare.locator("[name=aircraft_type]").select_option("767")
                spare.locator("[name=parking_position]").fill("A02")
                with page.expect_navigation(wait_until="load") as rejected:
                    spare.get_by_role("button", name="Add Spare").click()
                self.assertEqual(rejected.value.status, 409)
                expect(spare.locator("[name=tail_number] + .form-feedback-field")).to_have_css(
                    "color", "rgb(255, 176, 184)")
                expect(spare.locator("[name=tail_number]")).to_have_value("N123UP")
                expect(spare.locator("[name=aircraft_type]")).to_have_value("767")
                expect(spare.locator("[name=parking_position]")).to_have_value("A02")

                page.goto(fixture.origin + "/neorain/inbound")
                with page.expect_navigation(wait_until="load"):
                    page.locator("[data-native-delay-link]:visible").click()
                self.assertIn("?delay=", page.url)
                editor = page.locator("[data-neorain-delay-editor]:visible")
                add = editor.locator("form:has([value=add])")
                expect(add).to_be_visible()
                add.get_by_role("textbox", name="Minutes").fill("abc")
                add.get_by_role("textbox", name="Code").fill("WX")
                notes = add.get_by_role("textbox", name="Notes")
                notes.fill("Native draft")
                with page.expect_navigation(wait_until="load") as invalid:
                    add.get_by_role("button", name="ADD", exact=True).click()
                self.assertEqual(invalid.value.status, 400)
                expect(add.locator("[name=minutes] + .form-feedback-field")).to_have_css(
                    "color", "rgb(255, 176, 184)")
                expect(add.get_by_role("textbox", name="Minutes")).to_have_value("abc")
                expect(notes).to_have_value("Native draft")
                add.get_by_role("textbox", name="Minutes").fill("4")
                with page.expect_navigation(wait_until="load"):
                    add.get_by_role("button", name="ADD", exact=True).click()
                expect(editor.get_by_text("Delay Info saved.", exact=True)).to_have_css("color", "rgb(162, 242, 196)")
                entry = editor.locator(".neorain-delay-existing-row").filter(has_text="Native draft")
                expect(entry).to_be_visible()
                with page.expect_navigation(wait_until="load"):
                    entry.get_by_role("button", name="DELETE", exact=True).click()
                expect(editor.get_by_text("Delay Info deleted.", exact=True)).to_have_css("color", "rgb(162, 242, 196)")
                context.close()

    def exercise_direction(self, engine, viewport_width):
        Host = rain_fixture.CompactRainBrowserTest
        Host.setUpClass()
        self.addCleanup(Host.tearDownClass)
        fixture = Host.fixture
        start = Host.sort_time.replace(tzinfo=ZoneInfo("America/Chicago"))
        planned = start.astimezone(timezone.utc).replace(tzinfo=None)
        with fixture.app.app_context():
            arrival = db.session.get(SortDateMission, Host.ids["arrival"])
            departure = db.session.get(SortDateMission, Host.ids["departure"])
            operation = db.session.get(SortDateOperation, Host.operation_id)
            set_rain_integration_mode(operation.gateway, arrival.sort_name, NEO_ONLY)
            arrival.wave = "1"
            arrival.planned_datetime_utc = planned
            arrival.eta_datetime_utc = planned + timedelta(minutes=6)
            arrival.actual_block_in_datetime_utc = planned + timedelta(minutes=10)
            arrival.arrival_status = "arrived"
            from app.services.neorain_delay_info import add_neorain_delay_info
            for mission in (arrival, departure):
                add_neorain_delay_info(mission, 8, "WX", "Weather hold")
                add_neorain_delay_info(mission, None, None, "Dispatch note")
            departure.flight_number = "UPS08113-LONG"
            db.session.commit()

        with getattr(fixture.pw, engine).launch() as browser:
            mobile = viewport_width == 320
            context = browser.new_context(
                viewport={"width": viewport_width, "height": 846}, is_mobile=mobile, has_touch=mobile,
                device_scale_factor=2 if mobile else 1, service_workers="block",
            )
            page = context.new_page()
            page.clock.install(time=start)
            fixture().login(page)
            api = []
            page.on("request", lambda req: api.append(req.url) if "/revision?" in req.url and "/neorain/" in req.url else None)
            fixture().ready(page, "/neorain/inbound")
            board = page.locator("[data-neorain-board-page]")
            notes = board.locator("[data-show-delay-notes]")
            expect(notes).to_have_attribute("aria-pressed", "false")
            expect(board.locator(".rain-saved-delays:visible")).to_have_count(0)
            summaries = board.locator(".neorain-flight-data h2")
            expect(summaries).to_have_text(["INBOUND", "OUTBOUND"])
            self.assertEqual(summaries.first.bounding_box()["y"], summaries.last.bounding_box()["y"])
            requests = []
            page.on("request", lambda request: requests.append(request.url))
            notes.click()
            expect(board.locator(".rain-saved-delays:visible")).to_contain_text("WX 8 min Weather hold")
            expect(board.locator(".rain-saved-delays:visible")).to_contain_text("Dispatch note")
            self.assertFalse([url for url in requests if "/neorain/" in url])
            page.screenshot(path=fixture.evidence / f"arrival-{engine}.png")
            selector = board.get_by_role("navigation", name="Flight direction")
            expect(selector.locator("[aria-current=page]")).to_have_text("Arrivals")
            expect(board.locator("[data-neorain-mobile-board='outbound']")).to_have_count(0)
            with page.expect_response(lambda r: "/neorain/inbound/revision" in r.url, timeout=20000):
                page.clock.fast_forward(16000)
            self.assertTrue(api)
            self.assertTrue(all("/inbound/revision" in url for url in api))
            expect(board.locator("[data-neorain-flight-value='inbound.combined.with_removed']")).to_have_text("10")
            expect(board.locator("[data-neorain-flight-value='inbound.combined.with_removed']")).to_have_css("font-weight", "700")
            with fixture.app.app_context():
                arrival = db.session.get(SortDateMission, Host.ids["arrival"])
                arrival.delay_info_rows[0].notes = "Updated weather hold"
                arrival.late_metrics_included_override = False
                db.session.commit()
            with page.expect_response(lambda r: "/neorain/inbound/revision" in r.url, timeout=20000):
                page.clock.fast_forward(16000)
            expect(board.locator(".rain-saved-delays:visible")).to_contain_text("Updated weather hold")
            expect(board.locator("[data-neorain-flight-value='inbound.combined.with_removed']")).to_be_empty()
            expect(board.locator("[data-neorain-flight-value='inbound.combined.with_removed']")).to_have_css("font-weight", "400")
            expect(board.locator("[data-neorain-flight-value='inbound.combined.average']")).to_have_text("10")

            if mobile:
                board.locator("[data-neorain-mobile-row-open]:visible").click()
            toggle = board.locator("[data-neorain-late-inclusion-toggle]:visible")
            with page.expect_response(lambda r: "/neorain/inbound/late-inclusion" in r.url and r.request.method == "POST") as inclusion:
                toggle.click()
            self.assertEqual(inclusion.value.status, 200)
            expect(board.locator("[data-neorain-late-inclusion-message]:visible")).to_have_css(
                "color", "rgb(162, 242, 196)")
            sta = board.locator("[data-rain-override-field='sta'] input:visible")
            sta.fill("12")
            selector.get_by_role("link", name="Departures").click()
            expect(board.locator("[data-neorain-direction-notice]")).to_be_visible()
            expect(sta).to_have_value("12")
            self.assertTrue(page.url.endswith("/inbound"))
            with page.expect_response(lambda r: "/neorain/override" in r.url and r.request.method == "POST"):
                sta.fill("2130")
            expect(sta).to_have_value("21:30")
            expect(sta.locator("..")).not_to_have_attribute("data-rain-override-dirty", "true")
            selector.get_by_role("link", name="Departures").click()
            page.wait_for_url("**/neorain/outbound")
            expect(selector.locator("[aria-current=page]")).to_have_text("Departures")
            expect(notes).to_have_attribute("aria-pressed", "true")
            expect(board.locator(".rain-saved-delays:visible")).to_contain_text("Dispatch note")
            page.screenshot(path=fixture.evidence / f"departure-{engine}.png")
            notes.click()
            expect(board.locator(".rain-saved-delays:visible")).to_have_count(0)
            expect(board.locator("[data-neorain-mobile-board='inbound']")).to_have_count(0)
            if mobile:
                board.locator("[data-neorain-mobile-row-open]:visible").click()
            no_return = board.locator("[data-rain-override-field='no_return'] input:visible")
            with page.expect_response(lambda r: "/neorain/override" in r.url and r.request.method == "POST") as rejected_no_return:
                no_return.click()
            self.assertEqual(rejected_no_return.value.status, 400)
            expect(no_return).not_to_be_checked()
            expect(no_return).to_have_attribute("aria-invalid", "true")
            expect(no_return.locator("..").locator("input + .form-feedback")).to_have_css("color", "rgb(255, 176, 184)")
            include = board.locator("[data-rain-override-field='included'] input:visible")
            include.click()
            expect(include.locator("..").locator("input + .form-feedback")).to_have_css("color", "rgb(162, 242, 196)")
            api.clear()
            with page.expect_response(lambda r: "/neorain/outbound/revision" in r.url, timeout=20000):
                page.clock.fast_forward(16000)
            self.assertTrue(all("/outbound/revision" in url for url in api) and api)
            api.clear()
            page.clock.set_system_time(start + timedelta(hours=10))
            page.clock.fast_forward(60000)
            self.assertEqual(api, [])

            page.clock.set_system_time(start)
            fixture().ready(page, "/neorain/outbound")
            tools = board.locator("#rain-tail-tools")
            tools.locator("summary").click()
            spare = tools.locator("form:has([value=add_spare])")
            tail = spare.locator("[name=tail_number]")
            tail.fill("N989UP")
            with page.expect_navigation(wait_until="load"):
                spare.get_by_role("button", name="Add Spare").click()
            saved_tail = tools.locator("form").filter(has_text="N989UP")
            expect(saved_tail.get_by_text("Tail state saved.")).to_have_css("color", "rgb(162, 242, 196)")
            tail.fill("N989UP")
            spare.locator("[name=aircraft_type]").select_option("767")
            spare.locator("[name=parking_position]").fill("A02")
            spare.get_by_role("button", name="Add Spare").click()
            expect(spare.locator("[name=tail_number] + .form-feedback-field")).to_have_css(
                "color", "rgb(255, 176, 184)")
            expect(tail).to_be_focused()
            expect(tail).to_have_value("N989UP")
            expect(spare.locator("[name=aircraft_type]")).to_have_value("767")
            expect(spare.locator("[name=parking_position]")).to_have_value("A02")
            with page.expect_navigation(wait_until="load"):
                saved_tail.get_by_role("button", name="Clear Spare").click()
            expect(saved_tail.get_by_text("Tail state saved.")).to_have_css("color", "rgb(162, 242, 196)")
            expect(saved_tail.get_by_role("button", name="Mark Spare")).to_be_visible()

            fixture().ready(page, "/neorain/flights")
            expect(selector.locator("[aria-current=page]")).to_have_text("Departures")
            if mobile:
                for width, height in ((320, 846), (375, 846), (390, 846), (430, 846), (844, 390)):
                    page.set_viewport_size({"width": width, "height": height})
                    for direction in ("inbound", "outbound"):
                        fixture().ready(page, "/neorain/" + direction)
                        mobile_board = board.locator(".neorain-mobile-board")
                        expect(mobile_board).to_be_visible()
                        if direction == "outbound":
                            expect(mobile_board.get_by_role("button", name="UPS08113-LONG DETAILS")).to_be_visible()
                        opener = mobile_board.locator("[data-neorain-mobile-row-open]")
                        if opener.get_attribute("aria-expanded") != "true":
                            opener.click()
                        delay = mobile_board.locator("[data-neorain-mobile-delay]")
                        if delay.get_attribute("open") is None:
                            delay.locator("summary").click()
                        self.assert_flow_fits(page, board)
                page.set_viewport_size({"width": 320, "height": 846})
                fixture().ready(page, f"/neorain/inbound#mobile-flight-{Host.ids['arrival']}")
                expect(board.locator("[data-neorain-mobile-inline-detail]")).to_be_visible()
                expect(board.locator("[data-neorain-mobile-delay]")).to_have_attribute("open", "")
            else:
                page.locator(".operational-sidebar-utilities [data-operational-board-toggle]").click()
                expect(page.get_by_role("button", name="Exit Board View")).to_be_visible()
                expect(selector).to_be_visible()

    def assert_flow_fits(self, page, board):
        self.assertLessEqual(page.evaluate("document.documentElement.scrollWidth"), page.viewport_size["width"])
        self.assertEqual(board.evaluate("""root => [...root.querySelectorAll('*')]
            .filter(e => e.clientWidth > 0 && e.getClientRects().length
                && !e.matches('input,textarea,select,output,.neorain-desktop-board *')
                && e.scrollWidth > e.clientWidth + 1)
            .map(e => [e.className?.baseVal || e.className, e.clientWidth, e.scrollWidth])"""), [])
