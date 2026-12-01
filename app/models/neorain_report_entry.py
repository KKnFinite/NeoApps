from datetime import datetime
from sqlalchemy import event

from app.extensions import db


class NeoRainReportEntry(db.Model):
    """Sort-scoped operator fact or frozen Google fallback; never a Neo authority."""

    __tablename__ = "neorain_report_entries"
    __table_args__ = (
        db.UniqueConstraint("sort_date_operation_id", "field_name", "data_source", name="uq_neorain_report_entry_source"),
        db.CheckConstraint("data_source IN ('manual', 'google')", name="ck_neorain_report_entry_source"),
        db.Index("ix_neorain_report_entries_gateway_date", "gateway_id", "sort_date"),
    )

    id = db.Column(db.Integer, primary_key=True)
    gateway_id = db.Column(db.Integer, db.ForeignKey("gateways.id"), nullable=False)
    sort_date_operation_id = db.Column(db.Integer, db.ForeignKey("sort_date_operations.id"), nullable=False)
    sort_date = db.Column(db.Date, nullable=False)
    sort_name = db.Column(db.String(32), nullable=False)
    field_name = db.Column(db.String(64), nullable=False)
    value = db.Column(db.Text, nullable=False)
    data_source = db.Column(db.String(16), nullable=False)
    source_report_date = db.Column(db.Date, nullable=True)
    version = db.Column(db.Integer, nullable=False, default=1)
    created_at = db.Column(db.DateTime, nullable=False, default=datetime.utcnow)
    updated_at = db.Column(db.DateTime, nullable=False, default=datetime.utcnow, onupdate=datetime.utcnow)
    updated_by_user_id = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=True)

    operation = db.relationship("SortDateOperation", back_populates="neorain_report_entries")


class NeoRainStaffingPlan(db.Model):
    """A manual plan revision. Its id is the report editor's concurrency token."""

    __tablename__ = "neorain_staffing_plans"
    __table_args__ = (
        db.Index("ix_neorain_plan_as_of", "gateway_id", "sort_name", "field_name", "sort_date", "id"),
        db.CheckConstraint("quantity >= 0 AND quantity <= 999999999", name="ck_neorain_plan_count"),
    )

    id = db.Column(db.Integer, primary_key=True)
    gateway_id = db.Column(db.Integer, db.ForeignKey("gateways.id"), nullable=False)
    sort_date_operation_id = db.Column(db.Integer, db.ForeignKey("sort_date_operations.id"), nullable=False)
    sort_date = db.Column(db.Date, nullable=False)
    sort_name = db.Column(db.String(32), nullable=False)
    field_name = db.Column(db.String(64), nullable=False)
    quantity = db.Column(db.Integer)  # An explicit clear also carries forward.
    carries_forward = db.Column(db.Boolean, nullable=False)
    updated_by_user_id = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=False)
    created_at = db.Column(db.DateTime, nullable=False, default=datetime.utcnow)


@event.listens_for(NeoRainStaffingPlan.__table__, "after_create")
def _initialize_manual_hub_plans(table, connection, **kwargs):
    from app.services.neorain_staffing import adopt_existing_hub_plans
    adopt_existing_hub_plans(connection)
