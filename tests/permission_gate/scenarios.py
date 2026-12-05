"""Stateful operations which need historical data seeded separately from employee actions."""
from datetime import date

from flask_login import login_user

from app.extensions import db
from app.models import StaffingVacationQualifyingHoliday, User
from app.services import fuel_driver_accounts, neostaffing_vacation
from app.services.access_control import get_current_gateway
from tests.test_account_security_phase1 import PASSWORD
from tests.test_fuel_driver_accounts_postgres import FuelDriverAccountsPostgresTest
from tests.test_neostaffing_vacation_selection import NeoStaffingVacationSelectionTest
from tests.test_mission_removal_postgres import MissionRemovalTest
from tests.test_neostaffing_employee_recovery import EmployeeRecoveryTest


class VendorLifecycle(FuelDriverAccountsPostgresTest):
    def test_verify_disable_and_reenable(self):
        actor_id, _ = self.prepare()
        with self.app.test_request_context():
            login_user(db.session.get(User, actor_id))
            company = fuel_driver_accounts.create_company(get_current_gateway().id, 'Permission fixture', 'Synthetic vendor verification')
            db.session.commit()
            for active in (False, True):
                version = company.version
                fuel_driver_accounts.set_company_active(company.id, active, version, 'Synthetic vendor status verification', PASSWORD)
                db.session.commit()
                self.assertEqual((company.is_active, company.version), (active, version + 1))


class LegacyHoliday(NeoStaffingVacationSelectionTest):
    def setUp(self):
        super().setUp()
        self.actor = self._user('holiday_permission', 'grandmaster')
        self.day = date(self.YEAR, 7, 4)
        self.rule = neostaffing_vacation.save_qualifying_holiday(None, self.day, 'Fixture holiday', self.actor)
        db.session.add(StaffingVacationQualifyingHoliday(
            holiday_date=self.day, name='Migrated holiday', created_by_user_id=self.actor.id,
            updated_by_user_id=self.actor.id))
        db.session.commit()

    def test_remove_superseded_date(self):
        self.assertEqual(StaffingVacationQualifyingHoliday.query.count(), 1)
        neostaffing_vacation.delete_qualifying_holiday(self.rule, self.actor)
        db.session.commit()
        self.assertEqual(StaffingVacationQualifyingHoliday.query.count(), 0)


class RecordedMission(MissionRemovalTest):
    def setUp(self):
        from app.models import NeoSubZeroPretreatState
        super().setUp()
        self.mission = self.seed()
        self.evidence = NeoSubZeroPretreatState(sort_date_operation_id=self.op.id,
            tail_number=self.mission.assigned_tail_number, pass1_started_at_utc=self.op.generated_at_utc)
        db.session.add(self.evidence)
        db.session.commit()

    def test_history_prevents_removal(self):
        from app.models import NeoSubZeroPretreatState, SortDateMission
        self.assertEqual(self.remove(self.mission).status_code, 409)
        db.session.expire_all()
        self.assertEqual(db.session.get(NeoSubZeroPretreatState, self.evidence.id).pass1_started_at_utc,
                         self.op.generated_at_utc)
        self.assertIsNotNone(db.session.get(SortDateMission, self.mission.id))
        self.assertFalse(self.op.mission_removals)


class RecoveryGraph(EmployeeRecoveryTest):
    def test_all_registered_recovery_edges(self):
        from sqlalchemy import false, select
        from app.services.neostaffing_employee_recovery import OWNED, SHARED

        # The actual collect/restore queries traverse metadata at runtime. Empty
        # edge probes still require PostgreSQL lock and column privileges.
        tables = db.metadata.tables
        for name in sorted(OWNED):
            table = tables[name]
            db.session.execute(select(table).where(false()).with_for_update())
            db.session.execute(table.delete().where(false()))
            # PostgreSQL checks INSERT permissions for all restored columns.
            db.session.execute(table.insert().from_select(list(table.c), select(table).where(false())))
            for fk in table.foreign_keys:
                db.session.execute(select(fk.column).where(false()).with_for_update(read=True, key_share=True))
        for table in tables.values():
            for fk in table.foreign_keys:
                if fk.column.table.name not in OWNED:
                    continue
                db.session.execute(select(table).where(false()).with_for_update())
                if fk.parent.nullable and table.name in SHARED:
                    db.session.execute(table.update().where(false()).values({fk.parent: None}))
        db.session.rollback()

    def test_linked_employee_refusal_preserves_account_and_person(self):
        from app.models import PortalAppAccess, StaffingPerson
        from app.models.staffing_account_identity import StaffingAccountIdentity
        from app.models.staffing_employee_recovery import StaffingEmployeeRecovery
        from tests.test_account_security_phase1 import fixture_user

        user = fixture_user("recovery-link-fixture", platform="watcher")
        self.person.employee_id = user.employee_id = "7488192"
        user.first_name, user.last_name = self.person.first_name, self.person.last_name
        if not PortalAppAccess.query.filter_by(user_id=user.id, app_code="neostaffing").first():
            db.session.add(PortalAppAccess(user_id=user.id, app_code="neostaffing",
                                          status="approved", is_active=True, role="watcher"))
        db.session.commit()
        link = db.session.get(StaffingAccountIdentity, user.id)
        self.assertEqual((link.person_id, link.state), (self.pid, "linked"))
        def grants():
            return [(row.id, row.app_code, row.status, row.role, row.is_active)
                    for row in PortalAppAccess.query.filter_by(user_id=user.id).order_by(PortalAppAccess.id)]
        before = grants()
        with self.assertRaisesRegex(ValueError, "safe deletion policy.*staffing_account_identities"):
            self.delete()
        db.session.rollback()
        self.assertEqual(grants(), before)
        self.assertIsNotNone(db.session.get(StaffingPerson, self.pid))
        self.assertEqual((link.person_id, link.state), (self.pid, "linked"))
        self.assertEqual(StaffingEmployeeRecovery.query.filter_by(person_id=self.pid).count(), 0)
