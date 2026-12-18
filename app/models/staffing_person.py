from datetime import datetime

from app.extensions import db


STAFFING_MANAGEMENT_CLASSIFICATIONS = (
    "part_time_supervisor",
    "full_time_supervisor",
    "twenty_c_full_time_supervisor",
    "full_time_specialist",
    "manager",
    "division_manager",
)
OPTIONAL_SENIORITY = ("seasonal", *STAFFING_MANAGEMENT_CLASSIFICATIONS)
SENIORITY_CHECK = "seniority_date IS NOT NULL OR classification IN " + repr(OPTIONAL_SENIORITY)

STAFFING_WRITABLE_CLASSIFICATIONS = (
    "seasonal",
    "pre_seniority",
    "part_time",
    "full_time_combo",
    *STAFFING_MANAGEMENT_CLASSIFICATIONS,
)

STAFFING_PHASE1_CLASSIFICATIONS = (
    "domiciled_full_time_combo",
    "non_domiciled_full_time_combo",
)

STAFFING_DATABASE_CLASSIFICATIONS = (
    *STAFFING_WRITABLE_CLASSIFICATIONS,
    *STAFFING_PHASE1_CLASSIFICATIONS,
)

# Normal mutation choices; the two domiciled Combo classifications remain
# database-valid without changing their existing write-enablement policy.
STAFFING_CLASSIFICATIONS = STAFFING_WRITABLE_CLASSIFICATIONS

STAFFING_EMPLOYEE_STATUSES = (
    "active",
    "disability",
    "comp",
    "military",
    "fmla",
)


class StaffingPerson(db.Model):
    __tablename__ = "staffing_people"
    __table_args__ = (
        db.CheckConstraint(
            SENIORITY_CHECK,
            name="ck_staffing_people_seniority_required",
        ),
        db.CheckConstraint(
            "classification IN ('part_time', 'full_time_combo', 'part_time_supervisor', "
            "'full_time_supervisor', 'twenty_c_full_time_supervisor', "
            "'full_time_specialist', 'manager', 'division_manager', "
            "'seasonal', 'domiciled_full_time_combo', "
            "'non_domiciled_full_time_combo', 'pre_seniority')",
            name="ck_staffing_people_classification",
        ),
        db.CheckConstraint(
            "employee_status IN ('active', 'disability', 'comp', 'military', 'fmla')",
            name="ck_staffing_people_employee_status",
        ),
    )

    id = db.Column(db.Integer, primary_key=True)
    # PostgreSQL bootstrap also installs audited strip/lower expression uniqueness
    # (neostaffing_employee_id_schema); create_all alone is not a schema upgrade.
    employee_id = db.Column(db.String(80), nullable=False, unique=True, index=True)
    first_name = db.Column(db.String(80), nullable=False)
    last_name = db.Column(db.String(80), nullable=False)
    seniority_date = db.Column(db.Date, nullable=True, index=True)
    phone_number = db.Column(db.String(40), nullable=True)
    classification = db.Column(db.String(40), nullable=False, index=True)
    employee_status = db.Column(
        db.String(24),
        nullable=False,
        default="active",
        index=True,
    )
    active = db.Column(db.Boolean, nullable=False, default=True, index=True)
    created_at = db.Column(db.DateTime, nullable=False, default=datetime.utcnow)
    updated_at = db.Column(
        db.DateTime,
        nullable=False,
        default=datetime.utcnow,
        onupdate=datetime.utcnow,
    )

    # Revision shared by canonical Home and the optional flow plan.
    shift_flow_version = db.Column(db.Integer, nullable=False, default=0, server_default="0")

    work_assignments = db.relationship(
        "StaffingWorkAssignment",
        back_populates="person",
        cascade="all, delete-orphan",
    )
    shift_flow_plan = db.relationship(
        "StaffingShiftFlowPlan", back_populates="person", uselist=False,
        cascade="all, delete-orphan"
    )
    leadership_assignments = db.relationship(
        "StaffingLeadershipAssignment",
        back_populates="person",
        cascade="all, delete-orphan",
    )
    reporting_relationships = db.relationship(
        "StaffingReportingRelationship",
        foreign_keys="StaffingReportingRelationship.person_id",
        back_populates="person",
    )
    direct_report_relationships = db.relationship(
        "StaffingReportingRelationship",
        foreign_keys="StaffingReportingRelationship.reports_to_person_id",
        back_populates="reports_to_person",
    )
    twenty_c_affiliations = db.relationship(
        "StaffingTwentyCAffiliation",
        foreign_keys="StaffingTwentyCAffiliation.twenty_c_person_id",
        back_populates="twenty_c_person",
    )
    twenty_c_supervisor_affiliations = db.relationship(
        "StaffingTwentyCAffiliation",
        foreign_keys="StaffingTwentyCAffiliation.ft_supervisor_person_id",
        back_populates="ft_supervisor_person",
    )
    daily_attendance_records = db.relationship(
        "StaffingDailyAttendance",
        back_populates="person",
        cascade="all, delete-orphan",
    )
    qualifications = db.relationship(
        "StaffingPersonQualification",
        back_populates="person",
        cascade="all, delete-orphan",
    )

    @property
    def full_name(self):
        return f"{self.first_name} {self.last_name}".strip()
