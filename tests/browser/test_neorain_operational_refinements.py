"""Authenticated Rain workflows backed by an isolated, loopback PostgreSQL schema."""
from contextlib import contextmanager
from datetime import datetime, time, timedelta, timezone
import os
from pathlib import Path
import unittest
from unittest.mock import patch
from urllib.parse import urlsplit
from uuid import uuid4
from zoneinfo import ZoneInfo

from playwright.sync_api import expect
from sqlalchemy import create_engine, text
from sqlalchemy.engine import make_url

from app import create_app
from app.extensions import db
from app.models import SortDateMission, SortDateOperation
from tests.browser import test_mobile_drawer as drawer


URI = os.environ.get("NEOSTAFFING_TEST_POSTGRES_URL")


@contextmanager
def rain_browser():
    from tests.browser.test_neorain_compact_overrides import CompactRainBrowserTest
    from tests.test_neorain_load_planner import NeoRainLoadPlannerTest

    url = make_url(URI)
    if url.host not in {"localhost", "127.0.0.1"} or not url.database.startswith("neostaffing_test_"):
        raise RuntimeError("Requires disposable loopback PostgreSQL.")
    engine = create_engine(URI)
    schema = f"rain_170_{uuid4().hex}"
    with engine.begin() as connection:
        connection.execute(text(f'CREATE SCHEMA "{schema}"'))

    def isolated(config):
        return create_app(type("RainPostgresBrowserConfig", (config,), {
            "SQLALCHEMY_DATABASE_URI": URI,
            "SQLALCHEMY_ENGINE_OPTIONS": {"connect_args": {"options": f"-csearch_path={schema}"}},
        }), auto_bootstrap=False)

    host = CompactRainBrowserTest
    try:
        with patch.object(drawer, "create_app", isolated):
            host.setUpClass()
        try:
            with host.fixture.app.app_context():
                helper = NeoRainLoadPlannerTest()
                helper._create_staffing_hierarchy()
                planner = helper._person("1700001", helper.load_planners)
                planner.first_name, planner.last_name = "Fixture", "Planner"
                db.session.commit()
            yield host
        finally:
            host.tearDownClass()
    finally:
        with engine.begin() as connection:
            connection.execute(text(f'DROP SCHEMA "{schema}" CASCADE'))
        engine.dispose()


@unittest.skipUnless(URI, "Requires disposable PostgreSQL.")
class NeoRainOperationalRefinementsTest(unittest.TestCase):
    def test_outbound_service_field_feedback_keeps_stale_draft(self):
        with rain_browser() as host:
            for engine, width in (("chromium", 1440), ("webkit", 390)):
                with self.subTest(engine=engine), getattr(host.fixture.pw, engine).launch() as browser:
                    context = browser.new_context(viewport={"width": width, "height": 850}, has_touch=width < 600)
                    page = context.new_page()
                    host().login_for_sort(page)

                    def open_jump(tab):
                        tab.goto(host.fixture.origin + "/neorain/outbound")
                        if width < 600:
                            tab.locator("[data-neorain-mobile-row-open]:visible").first.click()
                        return tab.locator('[data-neorain-service-field="jump"]:visible').first

                    def save(tab, field, value):
                        field.fill(value)
                        with tab.expect_response(lambda response: response.url.endswith("/outbound/service-field")) as receipt:
                            field.press("Tab")
                        return receipt.value.status

                    opening = host.sort_time.replace(tzinfo=ZoneInfo("America/Chicago"))
                    page.clock.install(time=opening - timedelta(minutes=1))
                    page.clock.pause_at(opening)
                    jump = open_jump(page)
                    jump.fill("X")
                    jump.press("Tab")
                    message = jump.locator("xpath=following-sibling::*[1]")
                    expect(message).to_have_css("color", "rgb(255, 176, 184)")
                    expect(jump).to_be_focused()
                    expect(jump).to_have_value("X")
                    second = context.new_page()
                    target = open_jump(second)
                    next_value = "2" if target.input_value() != "2" else "5"
                    self.assertEqual(save(second, target, next_value), 200)
                    self.assertEqual(save(page, jump, "3"), 409)
                    expect(message).to_have_css("color", "rgb(255, 176, 184)")
                    expect(jump).to_have_value("3")
                    self.assertEqual(save(page, jump, "4"), 200)
                    expect(message).to_have_css("color", "rgb(162, 242, 196)")
                    expect(jump).to_have_value("4")

    def test_flight_data_geometry_matches_for_empty_populated_and_refreshed_values(self):
        with rain_browser() as host:
            fixture = host.fixture
            local = host.sort_time.replace(tzinfo=ZoneInfo("America/Chicago"))
            utc = local.astimezone(timezone.utc).replace(tzinfo=None)

            def arrival(block_in):
                with fixture.app.app_context():
                    mission = db.session.get(SortDateMission, host.ids["arrival"])
                    mission.planned_datetime_utc = utc
                    mission.actual_block_in_datetime_utc = block_in
                    mission.arrival_status = "arrived" if block_in else "scheduled"
                    mission.wave = "1"
                    db.session.commit()

            for engine, width in (("chromium", 1440), ("webkit", 360)):
                with self.subTest(engine=engine), getattr(fixture.pw, engine).launch() as browser:
                    page = browser.new_page(viewport={"width": width, "height": 900},
                                            is_mobile=width < 600, has_touch=width < 600)
                    page.clock.install(time=local)
                    fixture().login(page)
                    panels = page.locator(".neorain-flight-data")
                    inbound = panels.locator('[data-neorain-flight-value="inbound.combined.with_removed"]')
                    outbound = panels.locator('[data-neorain-flight-value="outbound.combined.with_removed"]')

                    def assert_geometry():
                        expect(panels.locator("tbody tr.operational-data-row")).to_have_count(6)
                        data_row = page.locator(
                            ".neorain-mobile-mission-grid.operational-row:visible" if width < 600
                            else ".neorain-desktop-board tr.operational-row:visible"
                        ).first
                        self.assertGreaterEqual(data_row.bounding_box()["height"], 56 if width < 600 else 36)
                        first, second = panels.locator(":scope > div").evaluate_all(
                            'panels => panels.map(panel => [...panel.querySelectorAll("h2,tr")].map(row => {'
                            ' const box = row.getBoundingClientRect();'
                            ' return [box.top,box.height,box.bottom,...Array.from(row.cells || [],'
                            ' cell => cell.getBoundingClientRect().width)]; }))'
                        )
                        for left, right in zip(first, second, strict=True):
                            for value, corresponding in zip(left, right, strict=True):
                                self.assertAlmostEqual(value, corresponding, delta=0.6)
                        self.assertTrue(panels.locator("tbody tr:last-child").evaluate_all(
                            'rows => rows.every(row => getComputedStyle(row).borderBottomWidth === "0px")'))

                    arrival(None)
                    fixture().ready(page, "/neorain/inbound")
                    expect(inbound).to_have_text("")
                    expect(outbound).to_have_text("")
                    assert_geometry()
                    with page.expect_response(lambda response: "/inbound/revision" in response.url):
                        arrival(utc + timedelta(minutes=8))
                        page.clock.fast_forward(16000)
                    expect(inbound).to_have_text("8")
                    expect(outbound).to_have_text("")
                    assert_geometry()
                    fixture().ready(page, "/neorain/outbound")
                    expect(inbound).to_have_text("8")
                    expect(outbound).to_have_text("")
                    assert_geometry()
                    panels.screenshot(path=fixture.evidence / f"flight-data-178-{engine}.png")

                    if width >= 901:
                        for path in ("/neorain/inbound", "/neorain/outbound", "/neorain/load-planner-lineup"):
                            fixture().ready(page, path)
                            row = page.locator(".operational-density tr.operational-row:visible").first
                            summary = page.locator(".neorain-flight-data tbody tr").first
                            for viewport in (1280, 1440, 1920):
                                page.set_viewport_size({"width": viewport, "height": 900})
                                expect(row.locator("td").first).to_have_css("font-size", "12px")
                                self.assertGreaterEqual(row.bounding_box()["height"], 36)
                                has_summary = bool(summary.count())
                                if has_summary:
                                    self.assertGreaterEqual(summary.bounding_box()["height"], 17)
                                page.locator("[data-operational-board-toggle]:visible").click()
                                expect(row.locator("td").first).to_have_css("font-size", "14px")
                                self.assertGreaterEqual(row.bounding_box()["height"], 40)
                                if has_summary:
                                    self.assertGreaterEqual(summary.bounding_box()["height"], 22)
                                self.assertTrue(page.evaluate("document.documentElement.scrollWidth <= innerWidth + 1"))
                                page.locator("[aria-label='Exit Board View']").click()
                            row.evaluate("r => r.classList.add('operational-row--three-lines')")
                            self.assertGreaterEqual(row.bounding_box()["height"], 76)
                            page.locator("[data-operational-board-toggle]:visible").click()
                            self.assertGreaterEqual(row.bounding_box()["height"], 80)
                            page.locator("[aria-label='Exit Board View']").click()
                    else:
                        self.assertTrue(page.evaluate("document.documentElement.scrollWidth <= innerWidth + 1"))


    def test_board_columns_share_center_axes_at_monitor_and_tv_widths(self):
        from app.services.neorain_delay_info import add_neorain_delay_info

        with rain_browser() as host:
            fixture = host.fixture
            local = host.sort_time.replace(tzinfo=ZoneInfo("America/Chicago"))
            utc = local.astimezone(timezone.utc).replace(tzinfo=None)
            with fixture.app.app_context():
                arrival = db.session.get(SortDateMission, host.ids["arrival"])
                arrival.planned_datetime_utc = utc
                arrival.eta_datetime_utc = utc + timedelta(minutes=8)
                arrival.arrival_status = "en_route"
                departure = db.session.get(SortDateMission, host.ids["departure"])
                for mission in (arrival, departure):
                    add_neorain_delay_info(mission, 8, "WX", "Left-aligned fixture delay")
                db.session.commit()

            geometry = '''table => {
                const bounds = el => el.getBoundingClientRect();
                const center = box => (box.left + box.right) / 2;
                const measure = cell => {
                    const outer = bounds(cell);
                    const walker = document.createTreeWalker(cell, NodeFilter.SHOW_TEXT);
                    const boxes = [];
                    while (walker.nextNode()) {
                        const node = walker.currentNode;
                        if (!node.textContent.trim()) continue;
                        const range = document.createRange();
                        range.selectNodeContents(node);
                        boxes.push(...Array.from(range.getClientRects()).filter(rect => rect.width > 0));
                    }
                    boxes.push(...[...cell.querySelectorAll('input')].map(bounds).filter(rect => rect.width > 0));
                    // STA and ETA share one column. Measure the displayed controls as a pair.
                    const clocks = cell.querySelector('.neorain-arrival-clocks');
                    if (clocks) boxes.splice(0, boxes.length, ...[...clocks.children].map(bounds)
                        .filter(rect => rect.width > 0));
                    const left = Math.min(...boxes.map(box => box.left));
                    const right = Math.max(...boxes.map(box => box.right));
                    const top = Math.min(...boxes.map(box => box.top));
                    const bottom = Math.max(...boxes.map(box => box.bottom));
                    return {axis:center(outer),w:outer.width,dx:boxes.length ? (left+right)/2-center(outer) : 0,
                        dy:boxes.length ? (top+bottom-outer.top-outer.bottom)/2 : 0,
                        align:getComputedStyle(cell).textAlign};
                };
                const row = table.querySelector('[data-neorain-inbound-row],[data-neorain-outbound-row]');
                return [Array.from(table.tHead.rows[0].cells, measure), Array.from(row.cells, measure)];
            }'''
            for engine, widths in (("chromium", (1600, 1920, 3840)), ("webkit", (360, 1600))):
                with self.subTest(engine=engine), getattr(fixture.pw, engine).launch() as browser:
                    page = browser.new_page(viewport={"width": widths[0], "height": 900}, has_touch=widths[0]<600)
                    page.clock.install(time=local)
                    fixture().login(page)
                    for direction in ("inbound", "outbound"):
                        for width in widths:
                            page.set_viewport_size({"width": width, "height": 900 if width<3840 else 2160})
                            fixture().ready(page, f"/neorain/{direction}")
                            if width > 900:
                                table = page.locator(".neorain-desktop-board table.neorain-outbound-table")
                                headers, cells = table.evaluate(geometry)
                                self.assertEqual(len(headers), 13 if direction == "inbound" else 21)
                                self.assertEqual(len(headers), len(cells))
                                for index, (header, cell) in enumerate(zip(headers, cells, strict=True)):
                                    for value in (header, cell):
                                        self.assertEqual(value["align"], "center", (engine, width, direction, index, value))
                                        self.assertAlmostEqual(value["dx"], 0, delta=2, msg=str((engine,width,direction,index,value)))
                                        self.assertAlmostEqual(value["dy"], 0, delta=2.5, msg=str((engine,width,direction,index,value)))
                                    self.assertAlmostEqual(header["axis"], cell["axis"], delta=.5)
                                    self.assertAlmostEqual(header["w"], cell["w"], delta=.5)
                            else:
                                mobile = page.locator(f'[data-neorain-mobile-board="{direction}"]')
                                offsets = mobile.evaluate('''board => {
                                    const axis = el => {const box=el.getBoundingClientRect();return box.x+box.width/2;};
                                    const heads = [...board.querySelectorAll('[role="columnheader"]')];
                                    const cells = [...board.querySelector('.neorain-mobile-mission-grid').children];
                                    return heads.map((head, index) => [axis(head)-axis(cells[index]),getComputedStyle(cells[index]).textAlign]);
                                }''')
                                for offset, align in offsets:
                                    self.assertAlmostEqual(offset, 0, delta=.5)
                                    self.assertEqual(align, "center")
                            self.assertTrue(page.evaluate("document.documentElement.scrollWidth <= innerWidth + 1"))
                            notes = page.locator(".rain-saved-delays:visible span").first
                            if not notes.is_visible():
                                page.locator("[data-show-delay-notes]").click()
                            expect(notes).to_have_css("text-align", "left")
                            if width in (360, 1600, 3840):
                                page.screenshot(path=fixture.evidence / f"columns-178-{direction}-{engine}-{width}.png")

    def test_lineup_autosave_and_density_on_desktop_and_phone(self):
        from app.models import Gateway, MasterFlightSchedule, NeoRainLoadPlannerContact, StaffingPerson

        path = "/neorain/load-planner-lineup"
        def autosave(response):
            return response.request.method == "POST" and urlsplit(response.url).path == path

        with rain_browser() as host:
            fixture = host.fixture
            with fixture.app.app_context():
                gateway = Gateway.query.filter_by(code="RFD").one()
                master = MasterFlightSchedule(gateway_id=gateway.id, gateway_code=gateway.code, sort_name="night",
                    mission_type="departure", flight_number="UPS777", origin="RFD", destination="MEM",
                    active=True, active_days="monday,tuesday,wednesday,thursday,friday,saturday,sunday",
                    planned_time_local=time(1, 37))
                db.session.add(master)
                db.session.commit()
                planner_id = str(StaffingPerson.query.filter_by(employee_id="1700001").one().id)
            for engine, width in (("chromium", 1440), ("webkit", 320)):
                with self.subTest(engine=engine), getattr(fixture.pw, engine).launch() as browser:
                    mobile = width < 600
                    page = browser.new_context(viewport={"width": width, "height": 850},
                                               is_mobile=mobile, has_touch=mobile).new_page()
                    page.clock.install(time=host.sort_time.replace(tzinfo=ZoneInfo("America/Chicago")))
                    fixture().login(page)
                    fixture().ready(page, path)
                    lineup = page.locator("[data-lineup-page]")
                    missions = lineup.locator(".neorain-load-planner-table")
                    contacts = lineup.locator(".neorain-load-planner-contacts")
                    expect(lineup.get_by_role("button", name="SAVE", exact=True)).to_have_count(0)
                    rows = missions.locator("[data-lineup-scope]")
                    expect(rows).to_have_count(2)
                    for row in rows.all():
                        expect(row.locator("td")).to_have_count(4)
                        offsets = row.locator("td").evaluate_all("cells => cells.map(c => c.getBoundingClientRect().top)")
                        self.assertEqual(len(set(offsets)), 1)
                        self.assertLessEqual(row.bounding_box()["height"], 40)
                    expect(missions.get_by_label("STD 01:37")).to_be_visible()
                    master_picker = rows.first.locator("select")
                    current_picker = rows.last.locator("select")
                    expect(master_picker).to_have_css("color", "rgb(255, 255, 255)")
                    expect(master_picker).to_have_css("background-color", "rgb(16, 26, 39)")

                    def edit(set_value):
                        with page.expect_response(autosave) as response:
                            set_value()
                        return response.value

                    self.assertEqual(edit(lambda: master_picker.select_option(planner_id)).status, 200)
                    # Hold the first current-Sort submission while the operator clears it.
                    page.evaluate("""() => {
                        const fetch = window.fetch;
                        window.fetch = (...args) => {
                            window.fetch = fetch;
                            return new Promise(resolve => { window.releaseLineup = () => resolve(fetch(...args)); });
                        };
                    }""")
                    current_picker.select_option(planner_id)
                    page.wait_for_function("typeof window.releaseLineup === 'function'")
                    current_picker.select_option("")
                    with page.expect_response(lambda response: autosave(response) and
                            response.json().get("values", {}).get("planner_person_id") == ""):
                        page.evaluate("window.releaseLineup()")
                    fixture().ready(page, path)
                    expect(master_picker).to_have_value(planner_id)
                    expect(current_picker).to_have_value("")
                    self.assertEqual(edit(lambda: master_picker.select_option("")).status, 200)

                    if mobile:
                        contacts.locator("summary").tap()
                    else:
                        contact_table = contacts.locator("table")
                        self.assertGreater(contact_table.bounding_box()["x"], missions.bounding_box()["x"] + 12)
                        self.assertAlmostEqual(contact_table.bounding_box()["y"], missions.bounding_box()["y"], delta=1)
                    extension = contacts.get_by_role("textbox", name="Extension", exact=False)
                    radio = contacts.get_by_role("textbox", name="Radio Channel", exact=False)
                    expect(extension).to_have_css("color", "rgb(255, 255, 255)")
                    expect(extension).to_have_css("background-color", "rgb(16, 26, 39)")
                    extension.fill("0705")
                    self.assertEqual(edit(lambda: extension.press("Tab")).status, 200)
                    invalid = edit(lambda: radio.evaluate("""input => {
                        input.value = 'X'.repeat(65);
                        input.dispatchEvent(new Event('change', {bubbles: true}));
                    }"""))
                    self.assertEqual(invalid.status, 400)
                    expect(radio).to_have_value("X" * 65)
                    expect(contacts.get_by_role("alert")).to_contain_text("64 characters or fewer")
                    radio.fill("OPS 7")
                    self.assertEqual(edit(lambda: radio.press("Enter")).status, 200)
                    expect(lineup.locator('[data-feedback-state="success"]')).to_have_count(0)
                    fixture().ready(page, path + "?open_contacts=1")
                    expect(extension).to_have_value("0705")
                    expect(radio).to_have_value("OPS 7")
                    self.assertTrue(page.evaluate("document.documentElement.scrollWidth <= innerWidth + 1"))
                    with fixture.app.app_context():
                        contact = NeoRainLoadPlannerContact.query.one()
                        contact.radio_channel = "OTHER"
                        db.session.commit()
                    radio.fill("DRAFT")
                    self.assertEqual(edit(lambda: radio.press("Tab")).status, 409)
                    expect(radio).to_have_value("DRAFT")
                    expect(contacts.get_by_role("alert")).to_contain_text("changed while you were editing")
                    fixture().ready(page, path + "?open_contacts=1")
                    expect(radio).to_have_value("OTHER")
                    for field in (extension, radio):
                        field.fill("")
                        self.assertEqual(edit(lambda: field.press("Tab")).status, 200)

    def test_concurrent_contact_creation_and_watcher_rejection_on_postgres(self):
        from concurrent.futures import ThreadPoolExecutor
        from app.models import NeoRainLoadPlannerContact, StaffingPerson, User
        from tests.html_contracts import document

        with rain_browser() as host:
            app = host.fixture.app
            path = "/neorain/load-planner-lineup"

            def client_for(username):
                with app.app_context():
                    user = User.query.filter_by(username=username).one()
                    user_id, version = str(user.id), user.auth_session_version
                client = app.test_client()
                with client.session_transaction() as session:
                    session.update(_user_id=user_id, _fresh=True, auth_session_version=version)
                markup = document(client.get(path))
                token = markup.one("meta", name="csrf-token").attrs["content"]
                return client, token

            with app.app_context():
                planner_id = StaffingPerson.query.filter_by(employee_id="1700001").one().id

            def submit(client, token, extension):
                return client.post(path, data={"csrf_token": token, "action": "save_planner_contact",
                    "planner_person_id": planner_id, "expected_version": "", "extension": extension,
                    "radio_channel": "OPS"}).status_code

            first = client_for("drawer-admin")
            second = client_for("drawer-admin")
            with ThreadPoolExecutor(2) as workers:
                saves = [workers.submit(submit, *actor, str(index)) for index, actor in enumerate((first, second))]
                self.assertEqual(sorted(save.result() for save in saves), [302, 409])
            watcher = client_for("drawer-watcher")
            self.assertEqual(submit(*watcher, "403"), 403)
            with app.app_context():
                contact = NeoRainLoadPlannerContact.query.one()
                self.assertEqual(contact.staffing_person_id, planner_id)
                self.assertIn(contact.extension, {"0", "1"})

    def test_direction_panels_live_text_colors_and_clock_only_urgency(self):
        from app.services.google_rain_integration_mode import NEO_ONLY, set_rain_integration_mode
        from app.services.neorain_delay_info import add_neorain_delay_info

        with rain_browser() as host:
            fixture = host.fixture
            local = host.sort_time.replace(tzinfo=ZoneInfo("America/Chicago"))
            utc = local.astimezone(timezone.utc).replace(tzinfo=None)
            with fixture.app.app_context():
                operation = db.session.get(SortDateOperation, host.operation_id)
                set_rain_integration_mode(operation.gateway, "night", NEO_ONLY)
                arrival = db.session.get(SortDateMission, host.ids["arrival"])
                arrival.planned_datetime_utc, arrival.arrival_status, arrival.wave = utc, "arrived", "1"
                arrival.actual_block_in_datetime_utc = utc + timedelta(minutes=9)
                add_neorain_delay_info(arrival, 9, "WX", "Fixture hold")
                departure = db.session.get(SortDateMission, host.ids["departure"])
                departure.planned_datetime_utc = utc + timedelta(minutes=45)
                departure.eta_datetime_utc = departure.planned_datetime_utc
                departure.wave = "1"
                completed = SortDateMission(sort_date_operation_id=operation.id,
                    sort_date=operation.sort_date, gateway_code="RFD", sort_name="night", mission_type="departure",
                    flight_number="UPS1702", origin="RFD", destination="SDF", mission_source="manual",
                    departure_status="departed", planned_datetime_utc=utc, assigned_tail_number="N222UP",
                    actual_block_out_datetime_utc=utc - timedelta(minutes=3), timezone="America/Chicago", wave="2")
                moving = SortDateMission(sort_date_operation_id=operation.id, sort_date=operation.sort_date,
                    gateway_code="RFD", sort_name="night", mission_type="arrival", flight_number="UPS1733",
                    origin="SDF", destination="RFD", mission_source="manual", arrival_status="en_route",
                    planned_datetime_utc=utc, eta_datetime_utc=utc + timedelta(minutes=20),
                    assigned_tail_number="N333UP", timezone="America/Chicago", wave="2")
                db.session.add_all((completed, moving))
                db.session.commit()
                completed_id, moving_id = completed.id, moving.id

            for engine, width in (("chromium", 1600), ("webkit", 360)):
                with self.subTest(engine=engine), getattr(fixture.pw, engine).launch() as browser:
                    with fixture.app.app_context():
                        db.session.get(SortDateMission, host.ids["arrival"]).actual_block_in_datetime_utc = utc + timedelta(minutes=9)
                        db.session.get(SortDateMission, moving_id).arrival_status = "en_route"
                        db.session.get(SortDateMission, completed_id).actual_block_out_datetime_utc = utc - timedelta(minutes=3)
                        db.session.commit()
                    mobile = width < 600
                    context = browser.new_context(viewport={"width": width, "height": 900},
                                                  is_mobile=mobile, has_touch=mobile)
                    page = context.new_page()
                    page.clock.install(time=local)
                    fixture().login(page)

                    def colored(mission, attr):
                        return page.locator(f'[data-neorain-mission-id="{mission}"] [{attr}]:visible').first

                    def capture(name):
                        page.screenshot(path=fixture.evidence / f"{name}-{engine}.png", full_page=True)

                    def metric(key):
                        return page.locator(f'[data-neorain-flight-value="{key}"]')

                    def assert_panels():
                        data = page.locator(".neorain-flight-data")
                        titles = data.get_by_role("heading")
                        expect(titles).to_have_text(["INBOUND", "OUTBOUND"])
                        self.assertEqual(titles.first.bounding_box()["y"], titles.last.bounding_box()["y"])
                        self.assertLess(titles.first.bounding_box()["x"], titles.last.bounding_box()["x"])
                        for name in ("INBOUND", "OUTBOUND"):
                            table = data.get_by_role("table", name=name, exact=True)
                            expect(table.locator("thead th")).to_have_text(["Wave", "Late", "Min", "Avg", "W Rem"])
                            expect(table.locator("tbody th")).to_have_text(["1st", "2nd", "Total"])
                        self.assertTrue(page.evaluate("document.documentElement.scrollWidth <= innerWidth + 1"))

                    fixture().ready(page, "/neorain/inbound")
                    assert_panels()
                    expect(metric("inbound.combined.with_removed")).to_have_text("9")
                    expect(metric("outbound.combined.with_removed")).to_have_text("0")
                    expect(colored(host.ids["arrival"], "data-rain-arrival-status")).to_have_css("color", "rgb(137, 230, 180)")
                    expect(colored(host.ids["arrival"], 'data-rain-arrival-value="arrival_variance"')).to_have_css(
                        "color", "rgb(242, 163, 170)")
                    projected = colored(moving_id, 'data-rain-arrival-value="arrival_variance"')
                    expect(projected).to_have_text("+20")
                    expect(projected).to_have_css("color", "rgb(242, 163, 170)")
                    moving_text = colored(moving_id, "data-rain-arrival-status")
                    expect(moving_text).to_have_css("color", "rgb(159, 202, 255)")
                    self.assertIn(moving_text.evaluate("el => getComputedStyle(el, '::before').content"), ("none", "normal"))
                    page.locator("[data-show-delay-notes]").click()
                    expect(page.locator(".rain-saved-delays:visible").first).to_contain_text("Fixture hold")
                    capture("inbound")

                    fixture().ready(page, "/neorain/outbound")
                    assert_panels()
                    expect(metric("inbound.combined.with_removed")).to_have_text("9")
                    expect(colored(completed_id, "data-rain-variance")).to_have_text("-3")
                    expect(colored(completed_id, "data-rain-variance")).to_have_css("color", "rgb(137, 230, 180)")
                    if mobile:
                        page.locator(f'#mobile-flight-{host.ids["departure"]} [data-neorain-mobile-row-open]').click()
                    expect(page.get_by_text("Fueling Status", exact=True)).to_have_count(0)
                    neo = colored(host.ids["departure"], "data-neorain-scorpion-fuel")
                    self.assertEqual(neo.inner_text().upper(), "PENDING")
                    expect(neo).to_have_css("color", "rgb(181, 190, 201)")
                    capture("outbound")

                    # Only the existing revision response is needed when the clock crosses urgency.
                    with page.expect_response(lambda r: "/outbound/revision" in r.url) as unchanged:
                        page.clock.fast_forward(16 * 60 * 1000)
                    self.assertFalse(unchanged.value.json()["changed"])
                    self.assertEqual(neo.inner_text().upper(), "PENDING")
                    expect(neo).to_have_css("color", "rgb(255, 145, 156)")
                    with fixture.app.app_context():
                        db.session.get(SortDateMission, host.ids["arrival"]).actual_block_in_datetime_utc = utc + timedelta(minutes=12)
                        db.session.get(SortDateMission, moving_id).arrival_status = "on_ground"
                        db.session.get(SortDateMission, completed_id).actual_block_out_datetime_utc = utc
                        db.session.commit()
                    with page.expect_response(lambda r: "/outbound/revision" in r.url):
                        page.clock.fast_forward(16000)
                    expect(metric("inbound.combined.with_removed")).to_have_text("12")
                    expect(colored(completed_id, "data-rain-variance")).to_have_text("0")
                    expect(colored(completed_id, "data-rain-variance")).to_have_css("color", "rgb(137, 230, 180)")
                    fixture().ready(page, "/neorain/inbound")
                    expect(colored(moving_id, "data-rain-arrival-status")).to_have_css("color", "rgb(255, 207, 130)")
                    page.close()
                    context.close()
