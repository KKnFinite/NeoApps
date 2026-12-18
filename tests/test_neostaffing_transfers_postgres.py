"""Personnel handoff serialization and non-destructive schema upgrade on loopback PG."""
import unittest
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
from sqlalchemy import inspect, text

from app.extensions import db
from app.models import StaffingLeadershipAssignment, StaffingPerson, StaffingUnit, StaffingWorkAssignment, User
from app.models.staffing_account_identity import StaffingAccountIdentity
from app.services import neostaffing as staffing
from app.services import neostaffing_editor_placement as editor
from app.services import neostaffing_transfers as transfers
from app.services.neostaffing_seniority_schema import sync_seniority_schema, CONSTRAINT
from tests import test_neostaffing_transfers as contracts
from tests import test_neostaffing_routes as fixture
from tests import test_motherbrain_block_out_authority_postgres as pg


@unittest.skipUnless(pg.URI,'Requires disposable loopback PostgreSQL')
class EmployeeTransferPostgresTest(contracts.EmployeeTransferTest):
    def setUp(self):
        pg.postgres_setup(self,fixture,super().setUp)
        from app.services.neostaffing_assignment_schema import sync_staffing_assignment_schema
        sync_staffing_assignment_schema();db.session.commit()

    def test_shared_editor_rejects_invalid_stale_and_out_of_scope_placement(self):
        employee = self.employee()
        destination = self.deice()
        values = contracts.fixtures.EmployeeEditorTest.values(self, employee)
        source = StaffingWorkAssignment.query.filter_by(person_id=employee.id, active=True).one()
        values.update(
            first_name="Should stay unchanged",
            editor_assignment_source=f"work:{source.id}",
            expected_placement_version=editor._version(employee, []),
        )
        path = f"/neostaffing/app-management/people/{employee.id}/update"
        invalid_requests = [
            {**values, "editor_work_area_id": self.department.id},
            {**values, "editor_work_area_id": destination.id, "expected_placement_version": "stale"},
            {**values, "editor_work_area_id": destination.id, "editor_assignment_source": "work:999999"},
        ]
        for invalid in invalid_requests:
            response = self.client.post(path, data=invalid)
            self.assertEqual(response.status_code, 400, response.text)
            self.assertIn("editor_work_area_id", response.json["field_errors"])
        operator = self._user("work-area-scope-editor")
        self._grant_app_access(operator, "neostaffing", "simulator")
        supervisor = self.person("scope-supervisor")
        db.session.add(StaffingLeadershipAssignment(person=supervisor, unit=self.department, leadership_level="department"))
        db.session.merge(StaffingAccountIdentity(user_id=operator.id, person_id=supervisor.id, state="linked", evidence="manual"))
        db.session.commit()
        self._login(operator.username)
        response = self.client.post(path, data={**values, "editor_work_area_id": destination.id})
        self.assertEqual(response.status_code, 400, response.text)
        self.assertIn("editor_work_area_id", response.json["field_errors"])
        out_of_scope = self.person("outside-unit", "part_time")
        staffing.assign_work_area(out_of_scope, destination)
        db.session.commit()
        response = self.client.get("/neostaffing/people/employee-editor", query_string={"person_id": out_of_scope.id})
        self.assertEqual(response.status_code, 403)
        response = self.client.post(
            f"/neostaffing/app-management/people/{out_of_scope.id}/update", data={
                **values, "expected_person_version": staffing.entity_version(out_of_scope),
                "employee_id": out_of_scope.employee_id, "editor_work_area_id": self.area.id,
            })
        self.assertEqual(response.status_code, 403)
        db.session.expire_all()
        self.assertTrue(source.active)
        self.assertEqual(source.work_area_unit_id, self.area.id)
        self.assertNotEqual(employee.first_name, "Should Stay Unchanged")

    def test_editor_moves_only_the_selected_full_time_combo_sort(self):
        employee = self.employee(classification="full_time_combo")
        day = StaffingUnit(unit_type="sort", name="Day")
        ramp = StaffingUnit(unit_type="operation", name="Ramp", parent=day)
        department = StaffingUnit(unit_type="department", name="Unload/Load", parent=ramp)
        first = StaffingUnit(unit_type="work_area", name="Door 1", parent=department)
        destination = StaffingUnit(unit_type="work_area", name="Door 2", parent=department)
        db.session.add_all([day, ramp, department, first, destination])
        db.session.flush()
        day_assignment = staffing.assign_work_area(employee, first)
        db.session.commit()
        values = contracts.fixtures.EmployeeEditorTest.values(self, employee)
        values.update(editor_assignment_source=f"work:{day_assignment.id}", editor_work_area_id=destination.id,
                      expected_placement_version=editor._version(employee, []))
        response = self.client.post(f"/neostaffing/app-management/people/{employee.id}/update", data=values)
        self.assertEqual(response.status_code, 200, response.text)
        db.session.expire_all()
        self.assertFalse(day_assignment.active)
        self.assertEqual(day_assignment.work_area_unit_id, first.id)
        self.assertEqual({row.work_area_unit_id for row in employee.work_assignments if row.active},
                         {self.area.id, destination.id})

    def test_competing_transfers_accept_one_revision_and_keep_one_active_placement(self):
        person=self.employee();destination=self.deice();values=self.transfer_values(person,destination)
        person_id=person.id;actor_id=User.query.filter_by(username='completion-admin').one().id
        third=staffing.create_unit(dict(unit_type='work_area',name='Fueling',parent_id=destination.parent_id));db.session.commit()
        choices=[destination.id,third.id];ready=Barrier(2)
        def worker(index):
            with self.app.app_context():
                try:
                    actor=db.session.get(User,actor_id);ready.wait(15)
                    transfers.transfer_employee(person_id,actor,{**values,'destination_work_area_id':choices[index]})
                    db.session.commit();return 'saved'
                except transfers.TransferConflict:
                    db.session.rollback();return 'conflict'
                finally:db.session.remove()
        with ThreadPoolExecutor(2) as pool:result=list(pool.map(worker,[0,1]))
        self.assertEqual(sorted(result),['conflict','saved'])
        db.session.remove()
        rows=StaffingWorkAssignment.query.filter_by(person_id=person_id).all()
        self.assertEqual(len(rows),2)
        self.assertEqual(sum(row.active for row in rows),1)
        self.assertIn(next(row.work_area_unit_id for row in rows if row.active),choices)

    def test_profile_edit_and_transfer_cannot_commit_stale_profile_or_placement(self):
        person=self.employee();values=self.transfer_values(person,self.deice())
        profile=contracts.fixtures.EmployeeEditorTest.values(self,person);profile['first_name']='New Profile'
        person_id=person.id;actor_id=User.query.filter_by(username='completion-admin').one().id
        ready=Barrier(2)
        def worker(index):
            with self.app.app_context():
                try:
                    actor=db.session.get(User,actor_id);ready.wait(15)
                    if index:staffing.save_employee_editor(db.session.get(StaffingPerson,person_id),profile)
                    else:transfers.transfer_employee(person_id,actor,values)
                    db.session.commit();return 'saved'
                except ValueError:
                    db.session.rollback();return 'conflict'
                finally:db.session.remove()
        with ThreadPoolExecutor(2) as pool:result=list(pool.map(worker,[0,1]))
        self.assertEqual(sorted(result),['conflict','saved'])
        db.session.remove()
        current=StaffingWorkAssignment.query.filter_by(person_id=person_id,active=True).one()
        saved=db.session.get(StaffingPerson,person_id)
        if result[0]=='saved':
            self.assertEqual(current.work_area_unit_id,int(values['destination_work_area_id']))
            self.assertEqual(saved.first_name,'Editor')
        else:
            self.assertEqual(current.work_area_unit_id,self.area.id)
            self.assertEqual(saved.first_name,'New profile')

    def test_concurrent_conversion_and_leadership_assignment_serialize_on_the_employee(self):
        employee = self.person("conversion-race", "full_time_supervisor")
        db.session.commit()
        person_id, department_id = employee.id, self.department.id
        values = {
            "employee_id": employee.employee_id,
            "first_name": employee.first_name,
            "last_name": employee.last_name,
            "seniority_date": employee.seniority_date.isoformat(),
            "expected_person_version": staffing.entity_version(employee),
            "classification": "part_time",
            "confirm_classification_change": "yes",
            "expected_assignment_version": staffing.assignment_service.version(employee),
        }
        ready = Barrier(2, timeout=10)

        def convert():
            with self.app.app_context():
                person = db.session.get(StaffingPerson, person_id)
                ready.wait()
                staffing.save_employee_editor(person, values)
                db.session.commit()

        def assign():
            with self.app.app_context():
                person = db.session.get(StaffingPerson, person_id)
                unit = db.session.get(StaffingUnit, department_id)
                ready.wait()
                try:
                    staffing.create_leadership_assignment(person, unit)
                    db.session.commit()
                except ValueError as error:
                    db.session.rollback()
                    self.assertIn("classification cannot lead", str(error))

        with ThreadPoolExecutor(max_workers=2) as executor:
            conversion, assignment = executor.submit(convert), executor.submit(assign)
            conversion.result(timeout=15)
            assignment.result(timeout=15)
        db.session.expire_all()
        self.assertEqual(employee.classification, "part_time")
        self.assertFalse(any(row.active for row in employee.leadership_assignments))

    def test_upgrade_existing_seasonal_check_for_management(self):
        db.session.execute(text(f"ALTER TABLE staffing_people DROP CONSTRAINT {CONSTRAINT}"))
        db.session.execute(text(f"ALTER TABLE staffing_people ADD CONSTRAINT {CONSTRAINT} "
                                "CHECK (seniority_date IS NOT NULL OR classification = 'seasonal')"))
        db.session.commit()
        sync_seniority_schema()
        db.session.commit()
        sync_seniority_schema()
        db.session.commit()
        for i, classification in enumerate(sorted(staffing.MANAGEMENT_CLASSIFICATIONS)):
            person = staffing.create_person(dict(employee_id=f"MGMT-{i}", first_name="No",
                last_name="Date", classification=classification))
            self.assertIsNone(person.seniority_date)
        db.session.commit()

    def test_nullable_upgrade_preserves_legacy_rows_and_rejects_undated_union(self):
        person=self.employee();identity=(person.id,person.employee_id,person.seniority_date)
        db.session.execute(text(f'ALTER TABLE staffing_people DROP CONSTRAINT {CONSTRAINT}'))
        db.session.execute(text('ALTER TABLE staffing_people ALTER COLUMN seniority_date SET NOT NULL'))
        db.session.commit()
        sync_seniority_schema();db.session.commit();sync_seniority_schema();db.session.commit()
        db.session.expire_all()
        self.assertEqual((person.id,person.employee_id,person.seniority_date),identity)
        self.assertTrue(next(c['nullable'] for c in inspect(db.engine).get_columns('staffing_people') if c['name']=='seniority_date'))
        seasonal=staffing.create_person(dict(employee_id='NULL-PG',first_name='No',last_name='Date',classification='seasonal'))
        db.session.commit();self.assertIsNone(seasonal.seniority_date)
        from sqlalchemy.exc import IntegrityError
        with self.assertRaises(IntegrityError):
            db.session.execute(text("UPDATE staffing_people SET classification='part_time' WHERE id=:id"),{'id':seasonal.id})
            db.session.commit()
        db.session.rollback();self.assertEqual(db.session.get(StaffingPerson,seasonal.id).classification,'seasonal')
