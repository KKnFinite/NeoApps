from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timedelta
from threading import Barrier

import pytest
from playwright.sync_api import expect

from app.extensions import db
from app.models import (PortalAppAccess, StaffingDailyAttendance, StaffingPerson, StaffingReportingRelationship,
                        StaffingTwentyCAffiliation, StaffingUnit, User)
from app.models.staffing_account_identity import StaffingAccountIdentity
from app.services import neostaffing as staffing
from app.services.neostaffing_attendance_authority import attendance_authority
from app.services.password_policy import set_user_password
from tests.browser import test_mobile_drawer as browser_fixture
from tests.browser import test_neoscorpion_fuel_entry_postgres as pg


def person(key, classification="part_time"):
    return staffing.create_person(dict(employee_id=key, first_name="Scope", last_name="Fixture",
                                      classification=classification, seniority_date="2004-08-15"))


@pytest.fixture(scope="module")
def staffing_site():
    browser_fixture.MobileDrawerBrowserTest.setUpClass()
    try:
        with browser_fixture.MobileDrawerBrowserTest.app.app_context():
            night = StaffingUnit(unit_type="sort", name="Night")
            ramp = StaffingUnit(unit_type="operation", name="Ramp", parent=night)
            unload = StaffingUnit(unit_type="department", name="Unload/Load", parent=ramp)
            shift = StaffingUnit(unit_type="department", name="Shift", parent=ramp)
            area = StaffingUnit(unit_type="work_area", name="RMP-39", parent=unload)
            door = StaffingUnit(unit_type="work_area", name="Door 34", parent=shift)
            db.session.add_all([night, ramp, unload, shift, area, door])
            db.session.commit()
            units = {unit.name: unit.id for unit in (night, ramp, unload, shift, area, door)}
        yield browser_fixture.MobileDrawerBrowserTest(), units
    finally:
        browser_fixture.MobileDrawerBrowserTest.tearDownClass()


@pytest.fixture(params=[("chromium", 1440), ("webkit", 390)], ids=["desktop-chromium", "mobile-webkit"])
def signed_in(staffing_site, request):
    site, units = staffing_site
    engine, width = request.param
    browser = getattr(browser_fixture.MobileDrawerBrowserTest.pw, engine).launch()
    try:
        page = browser.new_page(viewport={"width": width, "height": 870}, is_mobile=width == 390, has_touch=width == 390)
        site.login(page)
        yield page, units, engine
    finally:
        browser.close()


def test_breadcrumbs_and_create_keep_the_explicit_scope(signed_in, staffing_site):
    page, units, engine = signed_in
    site, _ = staffing_site
    query = "search=Fixture&classification=part_time&employee_status=fmla"
    page.goto(f"{site.origin}/neostaffing/people?work_area_id={units['RMP-39']}&{query}")
    roster = page.get_by_role("navigation", name="Roster scope")
    expect(roster.locator('[aria-current="location"]')).to_have_text("RMP-39")
    assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
    expect(roster.get_by_role("button", name="Unload/Load", exact=True)).to_have_count(1)
    roster.get_by_role("button", name="Unload/Load", exact=True).click()
    expect(roster.locator('[aria-current="location"]')).to_have_text("Unload/Load")
    expect(page.locator('input[name="search"]:visible').first).to_have_value("Fixture")
    assert "work_area_id" not in page.url and "employee_status=fmla" in page.url

    page.get_by_role("button", name="Add Union Employee", exact=True).click()
    form = page.locator('[data-people-add-drawer="employee"] form')
    form.locator('[name="employee_id"]').fill(f"created-{engine}")
    form.locator('[name="first_name"]').fill("New")
    form.locator('[name="last_name"]').fill("Fixture")
    form.locator('[name="classification"]').select_option("part_time")
    form.locator('[name="seniority_date"]').fill("08/15/904")
    form.locator('[data-employee-area-search]').fill("Door 34")
    form.get_by_role("button", name="Door 34", exact=True).click()
    form.get_by_role("button", name="Save Employee").click()
    expect(form.locator('[name="seniority_date"]')).to_be_focused()
    expect(form.locator('[data-employee-area-selected]')).to_contain_text("Door 34")
    form.locator('[name="seniority_date"]').fill("08/15/04")
    form.get_by_role("button", name="Save Employee").click()
    expect(page.get_by_text("Person added.", exact=True)).to_be_visible()
    expect(roster.locator('[aria-current="location"]')).to_have_text("Unload/Load")
    assert "work_area_id" not in page.url and "employee_status=fmla" in page.url
    with browser_fixture.MobileDrawerBrowserTest.app.app_context():
        employee = StaffingPerson.query.filter_by(employee_id=f"created-{engine}").one()
        assert staffing.assignment_service.shift_home(employee).work_area_unit_id == units["Door 34"]
    page.locator('[data-neostaffing-close-drawer]:visible').click()
    roster.get_by_role("button", name="Ramp", exact=True).click()
    expect(roster.locator('[aria-current="location"]')).to_have_text("Ramp")
    assert "department_id" not in page.url and "classification=part_time" in page.url
    roster.get_by_role("button", name="Night", exact=True).click()
    expect(roster.locator('[aria-current="location"]')).to_have_text("Night")
    assert "operation_id" not in page.url and "search=Fixture" in page.url
    page.goto(f"{site.origin}/neostaffing/board")
    expect(page.get_by_role("navigation", name="Viewing scope").locator('[aria-current="location"]')).to_have_text("Night")
    page.goto(f"{site.origin}/neostaffing/reports?report_type=seniority&work_area_id={units['RMP-39']}")
    scope = page.get_by_role("navigation", name="Viewing scope")
    expect(scope.locator('[aria-current="location"]')).to_have_text("RMP-39")
    scope.get_by_role("button", name="Ramp", exact=True).click()
    expect(scope.locator('[aria-current="location"]')).to_have_text("Ramp")
    assert "report_type=seniority" in page.url and "work_area_id" not in page.url
    page.goto(f"{site.origin}/neostaffing/org-chart?view=structure&unit_id={units['RMP-39']}")
    structure = page.get_by_role("navigation", name="Selected organizational unit")
    structure.get_by_role("button", name="Unload/Load", exact=True).click()
    expect(structure.locator('[aria-current="location"]')).to_have_text("Unload/Load")
    assert "view=structure" in page.url


def test_editor_converts_the_same_linked_employee_in_both_directions(signed_in, staffing_site):
    page, units, engine = signed_in
    site, _ = staffing_site
    username = f"convert-{engine}"
    key = "7019001" if engine == "chromium" else "7019002"
    with browser_fixture.MobileDrawerBrowserTest.app.app_context():
        employee = person(key)
        door = db.session.get(StaffingUnit, units["Door 34"])
        staffing.assign_work_area(employee, door)
        staffing.create_shift_flow_plan(employee, {"shift_flow_sort_start_work_area_id": door.id}, door)
        account = User(username=username, email=f"{username}@example.test", role="watcher",
                       first_name=employee.first_name, last_name=employee.last_name,
                       employee_id=key, email_verified_at=datetime.now())
        set_user_password(account, "BrowserFixture123!")
        db.session.add(account)
        db.session.flush()
        db.session.add(PortalAppAccess(user_id=account.id, app_code="neostaffing", status="approved",
                                       role="operator", is_active=True))
        db.session.commit()
        pid, uid = employee.id, account.id
        assert db.session.get(StaffingAccountIdentity, uid).person_id == pid

    url = f"{site.origin}/neostaffing/people?person_id={pid}"
    page.goto(url)
    editor = page.locator('dialog[data-employee-editor]')
    expect(editor).to_be_visible()
    classification = editor.locator('select[name="classification"]')
    confirm = editor.get_by_label("Confirm classification change")
    save = editor.locator('button[type="submit"]')
    expect(classification.locator('optgroup[label="Union"]')).to_have_count(1)
    expect(classification.locator('optgroup[label="Other employee classifications"] option[value="seasonal"]')).to_have_count(1)
    classification.select_option("full_time_supervisor")
    expect(editor.locator('[data-employee-classification-change]')).to_contain_text("ends any active")
    save.click()
    expect(confirm).to_be_focused()
    confirm.check()
    save.click()
    expect(page.get_by_text("Classification saved.", exact=False)).to_be_visible()
    page.get_by_role("button", name="Assign Management Work Area", exact=True).click()
    assign = page.locator('[data-management-assignment-form]')
    assign.locator('[name="person_id"]').select_option(str(pid))
    assign.locator('[name="unit_id"]').select_option(str(units["Unload/Load"]))
    assign.locator('button[type="submit"]').click()
    expect(page.get_by_text("Management assignment added.", exact=True)).to_be_visible()
    management_link = f'[data-management-person][href*="person_id={pid}"]'
    page.goto(f"{site.origin}/neostaffing/org-chart")
    expect(page.locator(management_link)).to_have_count(1)
    with browser_fixture.MobileDrawerBrowserTest.app.app_context():
        employee = db.session.get(StaffingPerson, pid)
        assert employee.classification == "full_time_supervisor"
        assert all(not assignment.active for assignment in employee.work_assignments)
        assert employee.shift_flow_plan is None
        assignment = next(row for row in employee.leadership_assignments if row.active)
        dependent = person(f"dependent-{engine}", "twenty_c_full_time_supervisor")
        affiliation = staffing.create_twenty_c_affiliation(dependent, employee,
            db.session.get(StaffingUnit, units["Night"]), "primary")
        staffing.update_reporting_relationship(dependent.id, employee.id, "none")
        old_relationship = StaffingReportingRelationship(person_id=dependent.id, reports_to_person_id=employee.id,
            active=False, effective_start=date(2020, 1, 1), effective_end=date(2021, 1, 1))
        db.session.add(old_relationship)
        db.session.commit()
        assert units["RMP-39"] in attendance_authority(db.session.get(User, uid)).work_area_ids
        assignment_id, affiliation_id, dependent_id = assignment.id, affiliation.id, dependent.id
        old_relationship_id = old_relationship.id

    page.goto(url)
    expect(editor).to_be_visible()
    classification.select_option("part_time")
    confirm.check()
    save.click()
    expect(page.get_by_text("Classification saved.", exact=False)).to_be_visible()
    with browser_fixture.MobileDrawerBrowserTest.app.app_context():
        employee = db.session.get(StaffingPerson, pid)
        account = db.session.get(User, uid)
        assert employee.employee_id == key and employee.classification == "part_time"
        assert employee.seniority_date == date(2004, 8, 15)
        assert db.session.get(StaffingAccountIdentity, uid).person_id == pid
        assert PortalAppAccess.query.filter_by(user_id=uid, app_code="neostaffing").one().role == "operator"
        assert not attendance_authority(account).work_area_ids
        assert not next(row for row in employee.leadership_assignments if row.id == assignment_id).active
        archived = db.session.get(StaffingTwentyCAffiliation, affiliation_id)
        assert not archived.active and archived.effective_end is not None
        assert not StaffingReportingRelationship.query.filter_by(person_id=dependent_id, active=True).count()
        assert db.session.get(StaffingReportingRelationship, old_relationship_id).effective_end == date(2021, 1, 1)
    page.goto(url)
    expect(editor.locator('.employee-assignment-summary')).to_contain_text("Unassigned")
    page.goto(f"{site.origin}/neostaffing/people?classification=part_time&search={key}")
    expect(page.locator(f'[data-v11-person-link][href*="person_id={pid}"]')).to_have_count(1)
    page.goto(f"{site.origin}/neostaffing/board")
    expect(page.locator(f'#v11-needs-assignment [data-board-person="{pid}"]')).to_have_count(1)
    page.goto(f"{site.origin}/neostaffing/org-chart")
    expect(page.locator(management_link)).to_have_count(0)


def test_concurrent_conversion_and_leadership_assignment(staffing_site):
    _, units = staffing_site
    app = browser_fixture.MobileDrawerBrowserTest.app
    with app.app_context():
        employee = person("scope-race", "full_time_supervisor")
        db.session.commit()
        pid = employee.id
        payload = dict(employee_id=employee.employee_id, first_name=employee.first_name,
            last_name=employee.last_name, seniority_date="08/15/2004", classification="part_time",
            expected_person_version=staffing.entity_version(employee),
            expected_assignment_version=staffing.assignment_service.version(employee),
            confirm_classification_change="yes")
    ready = Barrier(2, timeout=10)

    def convert():
        with app.app_context():
            employee = db.session.get(StaffingPerson, pid)
            ready.wait()
            staffing.save_employee_editor(employee, payload)
            db.session.commit()

    def assign():
        with app.app_context():
            employee = db.session.get(StaffingPerson, pid)
            department = db.session.get(StaffingUnit, units["Unload/Load"])
            ready.wait()
            try:
                staffing.create_leadership_assignment(employee, department)
                db.session.commit()
            except ValueError as error:
                db.session.rollback()
                assert "classification cannot lead" in str(error)

    with ThreadPoolExecutor(max_workers=2) as executor:
        conversion, assignment = executor.submit(convert), executor.submit(assign)
        conversion.result(timeout=15)
        assignment.result(timeout=15)
    with app.app_context():
        employee = db.session.get(StaffingPerson, pid)
        assert employee.classification == "part_time"
        assert all(not row.active for row in employee.leadership_assignments)


@pytest.mark.skipif(not pg.URI, reason="Requires disposable loopback PostgreSQL")
@pytest.mark.parametrize("engine,width", [("chromium", 1440), ("webkit", 390)])
def test_work_area_edits_and_both_conversions_use_one_save(engine, width):
    from app.models import SortDateOperation
    from app.services.neosubzero_staffing import DEICE_QUALIFICATION_KEY, employee_deice_context, set_staffing_person_qualification

    case = pg.FuelEntryBrowserTest()
    case.setUp()
    try:
        with case.app.app_context():
            night = StaffingUnit(unit_type="sort", name="Night")
            ramp = StaffingUnit(unit_type="operation", name="Ramp", parent=night)
            unload = StaffingUnit(unit_type="department", name="Unload/Load", parent=ramp)
            shift = StaffingUnit(unit_type="department", name="Shift", parent=ramp)
            area = StaffingUnit(unit_type="work_area", name="RMP-39", parent=unload)
            door = StaffingUnit(unit_type="work_area", name="Door 34", parent=shift)
            db.session.add_all([night, ramp, unload, shift, area, door])
            db.session.flush()
            employee = person("7022701", "full_time_supervisor")
            initial = staffing.create_leadership_assignment(employee, unload)
            set_staffing_person_qualification(employee, DEICE_QUALIFICATION_KEY, True)
            account = User(username="fixture227", email="fixture227@example.test", role="watcher",
                           first_name=employee.first_name, last_name=employee.last_name,
                           employee_id=employee.employee_id, email_verified_at=datetime.now())
            set_user_password(account, "BrowserFixture123!")
            db.session.add(account)
            db.session.flush()
            db.session.add(PortalAppAccess(user_id=account.id, app_code="neostaffing", status="approved",
                                          role="operator", is_active=True))
            operation = db.session.get(SortDateOperation, case.operation_id)
            marks = [
                StaffingDailyAttendance(person_id=employee.id, attendance_date=operation.sort_date - timedelta(days=1),
                    sort_unit_id=night.id, work_area_unit_id=area.id, status="here", note="historical"),
                StaffingDailyAttendance(person_id=employee.id, attendance_date=operation.sort_date,
                    sort_unit_id=night.id, work_area_unit_id=area.id, status="here", note="current",
                    sort_date_operation_id=operation.id),
            ]
            db.session.add_all(marks)
            db.session.commit()
            pid, uid, prior_leadership = employee.id, account.id, initial.id
            area_id, door_id, department_id, unload_id = area.id, door.id, shift.id, unload.id
            mark_ids = [mark.id for mark in marks]
            assert db.session.get(StaffingAccountIdentity, uid).person_id == pid

        with getattr(case.fixture.pw, engine).launch() as browser:
            page = browser.new_page(viewport={"width": width, "height": 870}, has_touch=width == 390)
            page.set_default_timeout(8000)
            case.fixture.login(page)
            case.fixture.ready(page, f"/neostaffing/people?department_id={unload_id}&person_id={pid}")
            editor = page.locator("dialog[data-employee-editor]")
            choice = editor.get_by_role("combobox", name="Classification", exact=True)
            work_area = editor.get_by_role("combobox", name="Work Area", exact=True)
            save = editor.get_by_role("button", name="SAVE", exact=True)
            expect(work_area).to_have_value(str(unload_id))
            choice.select_option("full_time_combo")
            expect(work_area).to_have_value("")
            work_area.select_option(str(area_id))
            editor.get_by_label("Confirm classification change").check()
            save.click()
            expect(page.get_by_text("Classification saved.", exact=True)).to_be_visible()
            expect(page.locator(f'[data-v11-person-link][href*="person_id={pid}"]')).to_have_count(1)
            assert f"work_area_id={area_id}" in page.url
            page.reload()
            page.get_by_role("link", name="Edit employee", exact=True).click()
            expect(work_area).to_have_value(str(area_id))
            work_area.select_option(str(door_id))
            assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
            expect(page.get_by_text("Employee saved.", exact=True)).to_have_count(0)
            save.click()
            expect(page.get_by_text("Employee saved.", exact=True)).to_be_visible()
            assert f"work_area_id={door_id}" in page.url
            with case.app.app_context():
                employee = db.session.get(StaffingPerson, pid)
                assert employee.shift_flow_plan.sort_start_work_area_id == door_id
                assert not next(row for row in employee.work_assignments if row.work_area_unit_id == area_id).active
            page.get_by_role("link", name="Edit employee", exact=True).click()
            expect(work_area).to_have_value(str(door_id))
            choice.select_option("full_time_supervisor")
            assert work_area.locator(f'option[value="{door_id}"]').evaluate("e => e.disabled")
            work_area.select_option(str(department_id))
            editor.get_by_label("Confirm classification change").check()
            save.click()
            expect(page.get_by_text("Classification saved.", exact=True)).to_be_visible()
            assert f"department_id={department_id}" in page.url
            expect(page.get_by_role("link", name="Edit employee", exact=True)).to_be_visible()

        with case.app.app_context():
            employee = db.session.get(StaffingPerson, pid)
            assert employee.classification == "full_time_supervisor"
            assert employee.shift_flow_plan is None
            assert all(not row.active for row in employee.work_assignments)
            assert not next(row for row in employee.leadership_assignments if row.id == prior_leadership).active
            assert next(row for row in employee.leadership_assignments if row.active).unit_id == department_id
            assert employee.employee_id == "7022701" and employee.seniority_date == date(2004, 8, 15)
            assert db.session.get(StaffingAccountIdentity, uid).person_id == pid
            assert employee_deice_context(employee)["qualified"]
            for mark_id, note in zip(mark_ids, ("historical", "current")):
                mark = db.session.get(StaffingDailyAttendance, mark_id)
                assert (mark.work_area_unit_id, mark.status, mark.note) == (area_id, "here", note)
    finally:
        case.doCleanups()
