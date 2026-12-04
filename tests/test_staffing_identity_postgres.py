"""Transaction and browser coverage with synthetic identities on loopback PostgreSQL."""

from concurrent.futures import ThreadPoolExecutor
from threading import Barrier, Thread
from unittest.mock import patch
from uuid import uuid4
import unittest

from werkzeug.serving import make_server
from app.extensions import db
from app.models import Gateway, PortalAppAccess, StaffingLeadershipAssignment, StaffingPerson, StaffingUnit, User
from app.services import neostaffing as staffing
from app.services.permission_rules import ensure_default_permission_rules
from app.services.staffing_identity import Identity, actionable_identity_errors, linked_person, synchronize
from app.services.staffing_identity_reconciliation import reconcile_accounts, _access_records
from tests import test_account_foundation_postgres as fixture
from tests.test_account_security_phase1 import fixture_user, PASSWORD


def employee():
    return f"{uuid4().int % 1_000_000:07d}"


def applicant():
    return fixture_user("review" + uuid4().hex[:9])


def person_for(user, key, first=None):
    person = StaffingPerson(
        employee_id=key,
        first_name=first or user.first_name,
        last_name=user.last_name,
        classification="seasonal",
    )
    db.session.add(person)
    return person


@unittest.skipUnless(fixture.URI, "Requires disposable local PostgreSQL")
class StaffingIdentityTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        fixture.AccountFoundationPostgresTest.setUpClass.__func__(cls)
        with cls.app.app_context():
            ensure_default_permission_rules()
            from app.services.neosektor_sheets_compat import (
                ensure_neosektor_integration_setting,
                NEO_ONLY,
            )

            ensure_neosektor_integration_setting(Gateway.query.first()).integration_mode = NEO_ONLY
            db.session.commit()

    @classmethod
    def tearDownClass(cls):
        fixture.AccountFoundationPostgresTest.tearDownClass.__func__(cls)

    def test_link_from_each_side_and_reconciliation(self):
        with self.app.app_context():
            key = employee()
            user = applicant()
            user.employee_id = key
            db.session.commit()
            before = _access_records()
            self.assertEqual(db.session.get(Identity, user.id).state, "unmatched")
            person = person_for(user, key)
            db.session.commit()
            self.assertEqual(linked_person(user).id, person.id)
            person.employee_id = employee()
            db.session.flush()
            self.assertIsNone(linked_person(user))
            db.session.rollback()
            self.assertEqual(linked_person(user).id, person.id)
            person.employee_id = employee()
            db.session.commit()
            user.employee_id = person.employee_id
            db.session.commit()
            self.assertEqual(linked_person(user).id, person.id)
            person.first_name = "Conflicting"
            db.session.commit()
            self.assertIsNone(linked_person(user))
            self.assertEqual(_access_records(), before)
            receipt = reconcile_accounts(user, Gateway.query.first())
            self.assertEqual(receipt["accounts"], User.query.count())
            db.session.commit()
            self.assertIsNone(reconcile_accounts(user, Gateway.query.first()))
            self.assertEqual(_access_records(), before)

    def test_concurrent_person_creation_and_id_correction(self):
        with self.app.app_context():
            key = employee()
            user = applicant()
            user_id = user.id
            db.session.commit()
        barrier = Barrier(2)

        def change(create):
            with self.app.app_context():
                user = db.session.get(User, user_id)
                if create:
                    person_for(user, key)
                else:
                    user.employee_id = key
                barrier.wait(10)
                db.session.commit()

        with ThreadPoolExecutor(max_workers=2) as pool:
            list(pool.map(change, [True, False]))
        with self.app.app_context():
            self.assertEqual(linked_person(db.session.get(User, user_id)).employee_id, key)

    def test_people_create_matches_padded_legacy_id_without_changing_access(self):
        client = self.app.test_client()
        with self.app.app_context():
            key = employee()
            user = applicant()
            user.employee_id = f"\t{key}\u00a0"
            owner = fixture_user("owner" + uuid4().hex[:8], platform="grandmaster")
            db.session.add(PortalAppAccess(
                user_id=owner.id, app_code="neostaffing", status="approved", role="master",
                is_active=True,
            ))
            suffix = uuid4().hex[:8]
            unit = None
            for kind, label in (
                ("sort", "Night"), ("operation", "Hub"),
                ("department", "Outbound"), ("work_area", "Primary"),
            ):
                unit = staffing.create_unit({
                    "unit_type": kind, "name": f"{label} {suffix}",
                    "parent_id": unit.id if unit else None,
                })
            db.session.commit()
            form = dict(creation_flow="employee", employee_id=key, first_name=user.first_name,
                        last_name=user.last_name, classification="seasonal",
                        initial_work_area_unit_id=unit.id, shared_editor="1")
            uid, email = user.id, owner.email
            before = _access_records()
        client.post("/login", data={"email": email, "password": PASSWORD})
        result = client.post("/neostaffing/app-management/people", data=form)
        self.assertEqual(result.status_code, 200, result.text)
        with self.app.app_context():
            user = db.session.get(User, uid)
            self.assertEqual(db.session.get(Identity, uid).state, "linked")
            self.assertEqual(linked_person(user).id, result.json["person_id"])
            self.assertEqual(user.employee_id, f"\t{key}\u00a0")
            self.assertEqual(_access_records(), before)

    def test_people_actions_and_board_supervisors_in_both_browsers(self):
        from playwright.sync_api import expect, sync_playwright

        server = make_server("127.0.0.1", 0, self.app, threaded=True)
        thread = Thread(target=server.serve_forever, daemon=True)
        thread.start()
        origin = f"http://127.0.0.1:{server.server_port}"
        try:
            with sync_playwright() as pw:
                for engine, width in (("chromium", 1440), ("webkit", 390)):
                    with self.subTest(engine=engine):
                        with self.app.app_context():
                            owner = fixture_user("owner" + uuid4().hex[:8], platform="grandmaster")
                            db.session.add(PortalAppAccess(
                                user_id=owner.id, app_code="neostaffing", status="approved",
                                role="master", is_active=True,
                            ))
                            account = applicant()
                            union_id, supervisor_id = employee(), employee()
                            account.employee_id = f"\t{union_id}\u00a0"
                            account.first_name = "Taylor"
                            sort = StaffingUnit.query.filter_by(unit_type="sort", name="Night").one_or_none()
                            if sort is None:
                                sort = staffing.create_unit({"unit_type": "sort", "name": "Night"})
                            operation = staffing.create_unit(dict(unit_type="operation", name=f"Hub {engine}", parent_id=sort.id))
                            department = staffing.create_unit(dict(unit_type="department", name="Outbound", parent_id=operation.id))
                            main_area = staffing.create_unit(dict(unit_type="work_area", name="Primary", parent_id=department.id))
                            other_area = staffing.create_unit(dict(unit_type="work_area", name="Secondary", parent_id=department.id))
                            db.session.commit()
                            area_id, other_id, uid, email = main_area.id, other_area.id, account.id, owner.email
                        browser = getattr(pw, engine).launch()
                        try:
                            page = browser.new_page(viewport={"width": width, "height": 900}, has_touch=width == 390)
                            page.goto(origin + "/login")
                            page.locator("[name=email]").fill(email)
                            page.locator("[name=password]").fill(PASSWORD)
                            page.locator("form button[type=submit]").first.click()
                            page.wait_for_url(lambda url: "/login" not in url)
                            people_url = f"{origin}/neostaffing/people?work_area_id={area_id}"
                            page.goto(people_url)
                            union = page.get_by_role("button", name="Add Union Employee", exact=True)
                            management = page.get_by_role("button", name="Add Management Employee", exact=True)
                            assign = page.get_by_role("button", name="Assign Management Work Area", exact=True)
                            for button in (union, management, assign):
                                expect(button).to_be_visible()
                            if width > 500:
                                self.assertEqual(len({button.bounding_box()["y"] for button in (union, management, assign)}), 1)
                            self.assertLessEqual(page.evaluate("document.documentElement.scrollWidth"), width)

                            union.click()
                            form = page.locator('[data-people-add-drawer="employee"] form')
                            form.locator("[name=employee_id]").fill(union_id)
                            form.locator("[name=first_name]").fill("Taylor")
                            form.locator("[name=last_name]").fill("Fixture")
                            form.locator("[name=classification]").select_option("seasonal")
                            form.locator("[name=seniority_date]").press_sequentially("01012020")
                            expect(form.locator("[name=seniority_date]")).to_have_value("01/01/2020")
                            self.assertEqual(form.evaluate("(form) => [...form.querySelectorAll(':invalid')].map(el => el.name)"), [])
                            with page.expect_response(lambda r: r.request.method == "POST"
                                                      and r.url.endswith("/app-management/people"), timeout=10000) as saved:
                                form.get_by_role("button", name="SAVE EMPLOYEE", exact=True).click()
                            self.assertEqual(saved.value.status, 200)
                            expect(page.get_by_text("Person added.", exact=True)).to_be_visible()
                            with self.app.app_context():
                                self.assertEqual(linked_person(db.session.get(User, uid)).employee_id, union_id)

                            page.goto(origin + "/neostaffing/people")
                            management.click()
                            form = page.locator('[data-people-add-drawer="management"] form')
                            form.locator("[name=employee_id]").fill(supervisor_id)
                            form.locator("[name=first_name]").fill("Morgan")
                            form.locator("[name=last_name]").fill("Example")
                            form.locator("[name=classification]").select_option("part_time_supervisor")
                            form.locator("[name=seniority_date]").fill("01/01/2020")
                            with page.expect_response(lambda r: r.request.method == "POST"
                                                      and r.url.endswith("/app-management/people"), timeout=10000) as saved:
                                form.locator("button[type=submit]").click()
                            self.assertEqual(saved.value.status, 200)
                            expect(page.get_by_text("Person added.", exact=True)).to_be_visible()
                            with self.app.app_context():
                                person_id = StaffingPerson.query.filter_by(employee_id=supervisor_id).one().id

                            page.goto(origin + "/neostaffing/people")
                            assign.click()
                            form = page.locator('[data-people-add-drawer="assign-management"] form')
                            form.locator("[name=person_id]").select_option(str(person_id))
                            form.locator("[name=unit_id]").select_option(str(area_id))
                            with page.expect_response(lambda r: r.request.method == "POST"
                                                      and r.url.endswith("/management-assignments"), timeout=10000) as saved:
                                form.get_by_role("button", name="ASSIGN MANAGEMENT", exact=True).click()
                            self.assertEqual(saved.value.status, 200)
                            self.assertEqual(saved.value.request.headers.get("x-neoapps-contextual-form"), "staffing-assignment")
                            page.wait_for_url("**/neostaffing/people?*")
                            expect(page.get_by_text("Management assignment added.", exact=True)).to_be_visible()

                            page.goto(origin + "/neostaffing/board")
                            primary = page.locator(f'[data-board-area="{area_id}"]')
                            secondary = page.locator(f'[data-board-area="{other_id}"]')
                            expect(primary.locator(".v11-board-supervisor")).to_have_text("PT Sup: M. Example")
                            expect(primary.locator("header h2")).to_have_text("Primary")
                            expect(primary.locator("header > strong")).to_have_text("1")
                            expect(secondary.locator(".v11-board-supervisor")).to_be_empty()
                            with self.app.app_context():
                                assignment = StaffingLeadershipAssignment.query.filter_by(
                                    person_id=person_id, unit_id=area_id, active=True,
                                ).one()
                                staffing.delete_leadership_assignment(assignment)
                                staffing.create_leadership_assignment(assignment.person, db.session.get(StaffingUnit, other_id))
                                db.session.commit()
                            page.reload()
                            expect(primary.locator(".v11-board-supervisor")).to_be_empty()
                            expect(secondary.locator(".v11-board-supervisor")).to_have_text("PT Sup: M. Example")
                        finally:
                            browser.close()

                        signup = dict(first_name="Morgan", last_name="Example", employee_id=supervisor_id,
                                      email=f"{uuid4().hex}@example.test", password=PASSWORD, confirm_password=PASSWORD,
                                      supervisor_name="Synthetic Supervisor", work_area="Hub", access_reason="Staffing",
                                      app_codes=["neostaffing"])
                        client = self.app.test_client()
                        with patch("app.auth.routes.email_service.send_email_verification", return_value={"sent": False}):
                            result = client.post("/create-account", data=signup)
                        self.assertEqual(result.status_code, 200, result.text[:500])
                        with self.app.app_context():
                            user = User.query.filter_by(email=signup["email"]).one()
                            self.assertEqual(db.session.get(Identity, user.id).state, "pending")
                            PortalAppAccess.query.filter_by(user_id=user.id, app_code="neostaffing").one().status = "approved"
                            db.session.commit()
                            self.assertEqual(linked_person(user).id, person_id)
        finally:
            server.shutdown()
            thread.join()

    def test_ambiguity_pending_and_restricted(self):
        from app.models import FuelDriverIdentity, GatewayMembership

        with self.app.app_context():
            key = employee()
            user = applicant()
            user.employee_id = key
            p = person_for(user, key)
            db.session.commit()
            access = PortalAppAccess.query.filter_by(user_id=user.id).one()
            member = GatewayMembership.query.filter_by(user_id=user.id).one()
            member.status = access.status = "pending"
            db.session.commit()
            self.assertIsNone(linked_person(user))
            access.status = "approved"
            db.session.commit()
            self.assertEqual(linked_person(user).id, p.id)
            other = person_for(user, " " + key)
            db.session.commit()
            self.assertEqual(db.session.get(Identity, user.id).state, "ambiguous")
            self.assertIsNone(linked_person(user))
            db.session.delete(other)
            db.session.commit()
            self.assertEqual(linked_person(user).id, p.id)
            db.session.add(
                FuelDriverIdentity(
                    user_id=user.id, account_type="vendor_supervisor", requested_driver=True
                )
            )
            db.session.commit()
            self.assertIsNone(db.session.get(Identity, user.id))
            self.assertIsNone(linked_person(user))

    def test_admin_id_corrections_stale_reviews_and_existing_grants(self):
        client = self.app.test_client()
        with self.app.app_context():
            actor = fixture_user("owner" + uuid4().hex[:8], platform="grandmaster")
            user = applicant()
            key = employee()
            user.employee_id = None
            person = person_for(user, key)
            db.session.commit()
            uid, pid, login = user.id, person.id, actor.email
            evidence = db.session.get(Identity, uid).evidence
            original_access = _access_records()
        client.post("/login", data={"email": login, "password": PASSWORD})
        url = f"/accounts/id-errors/{uid}"
        body = {"action": "account", "employee_id": key, "evidence": evidence}
        self.assertEqual(client.post(url, data=body).status_code, 302)
        self.assertEqual(client.post(url, data=body).status_code, 409)
        with self.app.app_context():
            user = db.session.get(User, uid)
            self.assertEqual(linked_person(user).id, pid)
            person = db.session.get(StaffingPerson, pid)
            old_key = person.employee_id = employee()
            db.session.commit()
            body = dict(
                action="staffing",
                employee_id=key,
                evidence=db.session.get(Identity, uid).evidence,
                person_id=pid,
                previous_id=old_key,
                previous_first=person.first_name,
                previous_last=person.last_name,
            )
        self.assertEqual(client.post(url, data=body).status_code, 302)
        with self.app.app_context():
            self.assertEqual(linked_person(db.session.get(User, uid)).employee_id, key)
            self.assertEqual(_access_records(), original_access)

    def test_accepting_a_changed_candidate_keeps_the_account_unlinked(self):
        client = self.app.test_client()
        with self.app.app_context():
            user = applicant()
            user.employee_id = employee()
            original = person_for(user, user.employee_id)
            owner = fixture_user("owner" + uuid4().hex[:8], platform="grandmaster")
            db.session.commit()
            self.assertEqual(linked_person(user).id, original.id)
            second = person_for(user, employee())
            user.employee_id = second.employee_id
            db.session.commit()
            row = db.session.get(Identity, user.id)
            self.assertEqual(row.state, "conflicting")
            uid, token, email = user.id, row.evidence, owner.email
        client.post("/login", data={"email": email, "password": PASSWORD})
        client.post(f"/accounts/id-errors/{uid}", data={"action": "accept", "evidence": token})
        with self.app.app_context():
            row = db.session.get(Identity, uid)
            self.assertEqual(row.state, "accepted")
            user = db.session.get(User, uid)
            self.assertIsNone(linked_person(user))
            receipt = (row.evidence, row.decision)
            for active in (False, True):
                user.is_active = active
                db.session.commit()
                self.assertEqual((row.state, row.evidence, row.decision), ("accepted", *receipt))

    def test_inactive_errors_and_decisions_stay_historical_until_reactivation(self):
        with self.app.app_context():
            variants = {"missing": None, "invalid": "Legacy ID", "unmatched": employee(), "conflicting": employee()}
            accounts = {}
            for expected, key in variants.items():
                user = applicant()
                user.employee_id = key
                if expected == "conflicting":
                    person_for(user, key, first="Different")
                accounts[expected] = user
            db.session.commit()
            snapshots = {}
            for expected, user in accounts.items():
                row = db.session.get(Identity, user.id)
                self.assertEqual(row.state, expected)
                snapshots[user.id] = (row.state, row.evidence, row.person_id)
                user.is_active = False
            db.session.commit()

            inactive_ids = list(snapshots)
            before = _access_records()
            self.assertEqual(actionable_identity_errors().filter(Identity.user_id.in_(inactive_ids)).count(), 0)
            self.assertEqual(synchronize(db.session, inactive_ids), dict.fromkeys(inactive_ids, "inactive"))
            db.session.commit()
            self.assertEqual(_access_records(), before)
            for user_id, snapshot in snapshots.items():
                row = db.session.get(Identity, user_id)
                self.assertEqual((row.state, row.evidence, row.person_id), snapshot)

            missing = accounts["missing"]
            new_id = employee()
            missing.employee_id = new_id
            person = person_for(missing, new_id)
            db.session.commit()
            self.assertEqual(db.session.get(Identity, missing.id).state, "missing")
            missing.is_active = True
            db.session.commit()
            self.assertEqual(linked_person(missing), person)
            self.assertEqual(_access_records()[PortalAppAccess.__tablename__], before[PortalAppAccess.__tablename__])

    def test_inactive_number_claim_and_historical_person_reservation(self):
        with self.app.app_context():
            key = employee()
            active = applicant()
            active.employee_id = key
            person = person_for(active, key)
            db.session.commit()
            self.assertEqual(linked_person(active), person)

            legacy = applicant()
            legacy.employee_id = " " + key
            legacy.is_active = False
            db.session.commit()
            self.assertEqual(linked_person(active), person)
            legacy.is_active = True
            db.session.commit()
            self.assertEqual(actionable_identity_errors().filter(Identity.user_id == active.id).one().state, "ambiguous")
            legacy.is_active = False
            db.session.commit()
            self.assertEqual(linked_person(active), person)

            active.is_active = False
            legacy.is_active = True
            legacy.first_name = active.first_name
            db.session.commit()
            self.assertEqual(db.session.get(Identity, active.id).person_id, person.id)
            self.assertEqual(actionable_identity_errors().filter(Identity.user_id == legacy.id).one().state, "conflicting")
            self.assertIsNone(linked_person(legacy))

    def test_inactive_upgrade_rechecks_existing_ambiguous_active_accounts_once(self):
        from app.models import AccountSecurityEvent
        from app.services.staffing_identity_reconciliation import ACTION

        with self.app.app_context():
            event = db.session.begin_nested()
            try:
                active = applicant()
                active.employee_id = employee()
                person = person_for(active, active.employee_id)
                legacy = applicant()
                legacy.employee_id = " " + active.employee_id
                legacy.is_active = False
                db.session.flush()
                db.session.flush()  # Persist the receipt staged by the flush hook before simulating the legacy row.
                row = db.session.get(Identity, active.id)
                row.state = "ambiguous"
                db.session.add(AccountSecurityEvent(actor_user_id=active.id, subject_user_id=active.id,
                                                    action=ACTION, details={"previous": True}))
                db.session.flush()
                before = _access_records()
                receipt = reconcile_accounts(active, Gateway.query.first())
                self.assertGreaterEqual(receipt["rechecked_active_accounts"], 1)
                self.assertEqual(linked_person(active), person)
                self.assertEqual(_access_records(), before)
                self.assertIsNone(reconcile_accounts(active, Gateway.query.first()))
            finally:
                event.rollback()

    def test_desktop_mobile_approved_watcher_and_admin_review(self):
        from playwright.sync_api import sync_playwright, expect

        server = make_server("127.0.0.1", 0, self.app, threaded=True)
        thread = Thread(target=server.serve_forever, daemon=True)
        thread.start()
        origin = f"http://127.0.0.1:{server.server_port}"

        def login(page, email):
            page.goto(origin + "/login")
            page.locator("[name=email]").fill(email)
            page.locator("[name=password]").fill(PASSWORD)
            page.locator("form button[type=submit]").first.click()
            page.wait_for_url(lambda url: "/login" not in url)

        try:
            with sync_playwright() as pw:
                for engine, width in (("chromium", 1280), ("webkit", 390)):
                    with self.subTest(engine=engine), self.app.app_context():
                        key = employee()
                        user = applicant()
                        user.employee_id = key
                        owner = fixture_user("owner" + uuid4().hex[:8], platform="grandmaster")
                        db.session.commit()
                        user_id, owner_email, email = user.id, owner.email, user.email
                        browser = getattr(pw, engine).launch()
                        try:
                            viewer = browser.new_page(
                                viewport={"width": width, "height": 844}, has_touch=width < 500
                            )
                            login(viewer, email)
                            self.assertNotIn("/access-pending", viewer.url)
                            viewer.goto(origin + "/access-pending")
                            self.assertNotIn("/access-pending", viewer.url)
                            expect(viewer.get_by_role("link", name="Open NeoSektor")).to_be_visible()
                            viewer.get_by_role("link", name="Open NeoSektor").click()
                            viewer.goto(origin + "/neosektor?dashboard=1")
                            counts = viewer.locator('a[href*="live-counts"]:visible').first
                            counts.click()
                            self.assertIn("live-counts", viewer.url)
                            self.assertEqual(viewer.goto(origin + "/neosektor/live-counts").status, 200)
                            self.assertEqual(viewer.goto(origin + "/accounts/id-errors").status, 403)
                            admin = browser.new_page(
                                viewport={"width": width, "height": 844}, has_touch=width < 500
                            )
                            login(admin, owner_email)
                            admin.goto(origin + "/accounts/requests")
                            admin.get_by_role("link", name="ID Errors", exact=False).click()
                            article = admin.locator("article").filter(has_text=key)
                            expect(article).to_be_visible()
                            self.assertLessEqual(
                                admin.evaluate("document.documentElement.scrollWidth"), width
                            )
                            def error_count():
                                return admin.locator("article.aa-section").count()

                            count = error_count()
                            expect(admin.get_by_role("link", name=f"ID Errors ({count})")).to_be_visible()
                            form = article.locator('form:has([name="action"][value="accept"])')
                            stale = form.evaluate("form => Object.fromEntries(new FormData(form))")
                            user.is_active = False
                            db.session.commit()
                            self.assertEqual(admin.request.post(origin + f"/accounts/id-errors/{user_id}", form=stale).status, 409)
                            admin.reload()
                            expect(article).to_have_count(0)
                            expect(admin.get_by_role("link", name=f"ID Errors ({count - 1})")).to_be_visible()
                            admin.goto(origin + "/accounts/requests")
                            expect(admin.get_by_role("link", name=f"ID Errors ({count - 1})")).to_be_visible()
                            admin.get_by_role("link", name=f"ID Errors ({count - 1})").click()
                            expect(article).to_have_count(0)
                            user.is_active = True
                            db.session.commit()
                            admin.reload()
                            expect(admin.get_by_role("link", name=f"ID Errors ({count})")).to_be_visible()
                            with admin.expect_response(lambda response: response.request.method == "POST") as decision:
                                article.get_by_role("button", name="Accept Without Linking").click()
                            self.assertEqual(decision.value.status, 200)
                            self.assertEqual(decision.value.request.headers.get("x-neoapps-contextual-form"), "staffing-id-resolution")
                            expect(admin.get_by_text("Staffing identity decision saved.", exact=True)).to_have_css("color", "rgb(162, 242, 196)")
                            expect(article).to_have_count(0)
                            db.session.expire_all()
                            self.assertEqual(db.session.get(Identity, user_id).state, "accepted")
                            self.assertEqual(viewer.goto(origin + "/neosektor/live-counts").status, 200)
                            person = person_for(user, key, first="Other")
                            db.session.commit()
                            admin.reload()
                            with admin.expect_response(lambda response: response.request.method == "POST") as decision:
                                article.get_by_role("button", name="Approve link", exact=False).click()
                            self.assertEqual(decision.value.status, 200)
                            self.assertEqual(decision.value.request.headers.get("x-neoapps-contextual-form"), "staffing-id-resolution")
                            expect(admin.get_by_text("Staffing identity decision saved.", exact=True)).to_have_css("color", "rgb(162, 242, 196)")
                            expect(article).to_have_count(0)
                            db.session.expire_all()
                            self.assertEqual(linked_person(user).id, person.id)
                        finally:
                            browser.close()
        finally:
            server.shutdown()
            thread.join(5)
            server.server_close()
