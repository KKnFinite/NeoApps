from datetime import date, datetime, timedelta

import pytest
from playwright.sync_api import expect

from app.extensions import db
from app.models import PortalAppAccess, SortDateOperation, StaffingDailyAttendance, StaffingPerson, StaffingUnit, User
from app.models.staffing_account_identity import StaffingAccountIdentity
from app.services import neostaffing as staffing
from app.services.neosubzero_staffing import DEICE_QUALIFICATION_KEY, employee_deice_context, set_staffing_person_qualification
from app.services.password_policy import set_user_password
from tests.browser import test_neoscorpion_fuel_entry_postgres as pg


@pytest.mark.skipif(not pg.URI, reason="Requires disposable loopback PostgreSQL")
@pytest.mark.parametrize("engine,width", [("chromium", 1440), ("webkit", 390)])
def test_work_area_edits_and_both_conversions_use_one_save(engine, width):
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
            employee = staffing.create_person(dict(employee_id="7022701", first_name="Placement",
                last_name="Fixture", classification="full_time_supervisor", seniority_date="2004-08-15"))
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
            page = browser.new_page(viewport={"width": width, "height": 870}, is_mobile=width == 390, has_touch=width == 390)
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
