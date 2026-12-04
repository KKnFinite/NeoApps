"""Signed-in employee creation using Chromium and WebKit with disposable records."""

from datetime import date
from unittest.mock import patch

import pytest
from playwright.sync_api import expect
from sqlalchemy.exc import OperationalError

from app.extensions import db
from app.models import StaffingLeadershipAssignment, StaffingPerson, StaffingReportingRelationship
from app.models import StaffingShiftFlowPlan, StaffingUnit, StaffingTwentyCAffiliation
from app.services import neostaffing as staffing
from tests.browser import test_mobile_drawer as browser_fixture


@pytest.fixture(scope="module")
def directory():
    fixture = browser_fixture.MobileDrawerBrowserTest
    fixture.setUpClass()
    try:
        with fixture.app.app_context():
            night = StaffingUnit(name="Night", unit_type="sort")
            ramp = StaffingUnit(name="Ramp", unit_type="operation", parent=night)
            shift = StaffingUnit(name="Shift", unit_type="department", parent=ramp)
            door = StaffingUnit(name="Door 34", unit_type="work_area", parent=shift)
            ballmat = StaffingUnit(name="West Ballmat", unit_type="work_area", parent=shift)
            db.session.add_all([night, ramp, shift, door, ballmat])
            for key in ("Primary", "Secondary"):
                supervisor = staffing.create_person(dict(employee_id=key, first_name=key,
                    last_name="Fixture", classification="full_time_supervisor", seniority_date="2000-01-01"))
                db.session.add(StaffingLeadershipAssignment(person=supervisor, unit=shift, leadership_level="department"))
            db.session.commit()
            values = {"door": str(door.id), "ballmat": str(ballmat.id)}
        yield fixture, values
    finally:
        fixture.tearDownClass()


def assert_error(form, field, message):
    expect(field).to_be_focused()
    expect(field).to_have_attribute("aria-invalid", "true")
    expect(form.locator("#" + field.get_attribute("aria-describedby").split()[-1])).to_contain_text(message)


@pytest.mark.parametrize("engine,mobile", [("chromium", False), ("webkit", True)])
@pytest.mark.parametrize("flow", ["employee", "management"])
def test_creation_retains_invalid_submission(directory, engine, mobile, flow):
    fixture, areas = directory
    browser = getattr(fixture.pw, engine).launch()
    try:
        page = browser.new_page(viewport={"width": 390 if mobile else 1440, "height": 900},
                                is_mobile=mobile, has_touch=mobile)
        helper = fixture()
        helper.login(page)
        helper.ready(page, "/neostaffing/people?work_area_id=" + areas["door"])
        page.locator(f'[data-people-open-add="{flow}"]').click()
        drawer = page.locator(f'[data-people-add-drawer="{flow}"]')
        form = drawer.locator("form")
        field = lambda name: form.locator(f'[name="{name}"]')
        employee_id = f"{engine}-{flow}"
        field("employee_id").fill("Primary")
        field("first_name").fill("New")
        field("last_name").fill("Fixture")
        field("employee_status").select_option("fmla")
        field("phone_number").fill("8155551234")
        field("classification").select_option("part_time" if flow == "employee" else "twenty_c_full_time_supervisor")
        if flow == "employee":
            form.locator("[data-employee-area-search]").fill("West Ballmat")
            form.get_by_role("button", name="West Ballmat", exact=True).click()
            form.locator(".neostaffing-shift-flow-optional summary").click()
            field("shift_flow_setup_work_area_id").select_option(areas["door"])
            field("shift_flow_sort_start_work_area_id").select_option(areas["ballmat"])
            field("shift_flow_ballmat_transition").select_option("2")
            field("shift_flow_final_door_work_area_id").select_option(areas["door"])
        else:
            expect(form.locator("[data-assignment-selected]")).to_contain_text("Door 34")
            form.locator("[data-assignment-search]").fill("West Ballmat")
            form.get_by_role("button", name="West Ballmat", exact=True).click()
            field("twenty_c_primary").select_option(index=1)
            field("twenty_c_secondary").select_option(index=2)

        submit = form.get_by_role("button", name="Save Employee" if flow == "employee" else "Save Management")
        seniority = field("seniority_date")
        seniority.fill("08/15/997")
        submit.click()
        assert_error(form, seniority, "valid seniority date")
        expect(seniority).to_have_value("08/15/997")
        expect(drawer).to_have_attribute("open", "")

        seniority.fill("08/15/97" if flow == "employee" else "08/15/04")
        seniority.press("Tab")
        expect(seniority).to_have_value("08/15/1997" if flow == "employee" else "08/15/2004")
        values = form.evaluate("form => Array.from(new FormData(form))")
        submit.click()
        assert_error(form, field("employee_id"), "Employee ID already exists")
        assert form.evaluate("form => Array.from(new FormData(form))") == values

        field("employee_id").fill(employee_id)
        if flow == "employee":
            final = field("shift_flow_final_door_work_area_id")
            final.evaluate("select => { select.selectedOptions[0].value = '999999'; }")
            submit.click()
            assert_error(form, final, "Final Door must be a Shift Work Area")
            expect(field("shift_flow_ballmat_transition")).to_have_value("2")
            final.evaluate("(select, id) => { select.selectedOptions[0].value = id; }", areas["door"])
            with fixture.app.app_context():
                assert StaffingPerson.query.filter_by(employee_id=employee_id).count() == 0
            with patch.object(staffing, "create_shift_flow_plan", side_effect=OperationalError(None, None, None)):
                submit.click()
                expect(form.locator("[data-person-save-error]")).to_contain_text("could not be confirmed")
            expect(field("employee_id")).to_have_value(employee_id)
            with fixture.app.app_context():
                assert StaffingPerson.query.filter_by(employee_id=employee_id).count() == 0

        with page.expect_navigation():
            submit.click()
        expect(page.get_by_text("Person added.", exact=True)).to_be_visible()
        expect(page.locator(f'[data-people-add-drawer="{flow}"] [name="employee_id"]')).to_have_value("")
        with fixture.app.app_context():
            person = StaffingPerson.query.filter_by(employee_id=employee_id).one()
            assert person.phone_number == "815-555-1234"
            assert person.employee_status == "fmla"
            if flow == "employee":
                assert person.seniority_date == date(1997, 8, 15)
                assert StaffingShiftFlowPlan.query.filter_by(staffing_person_id=person.id).one().ballmat_transition == 2
            else:
                assert person.seniority_date == date(2004, 8, 15)
                assert StaffingReportingRelationship.query.filter_by(person_id=person.id).count() == 1
                assert StaffingTwentyCAffiliation.query.filter_by(twenty_c_person_id=person.id).count() == 2
    finally:
        browser.close()
