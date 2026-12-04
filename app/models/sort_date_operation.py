from datetime import datetime

from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import query_expression, validates

from app.extensions import db


class ManualTestSortArchive(db.Model):
    """Receipt for explicitly retiring an unscheduled operator-created test Sort."""
    __tablename__ = "manual_test_sort_archives"

    operation_id = db.Column(db.Integer, db.ForeignKey("sort_date_operations.id"), primary_key=True)
    actor_user_id = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=False)
    reason = db.Column(db.String(240), nullable=False)
    archived_at_utc = db.Column(db.DateTime, nullable=False)


class SortDateOperation(db.Model):
    __tablename__ = "sort_date_operations"
    ermac_publication_stamp = query_expression()
    ermac_minimum_rebuild_seconds = query_expression()
    __table_args__ = (
        db.Index('ix_subzero_archive_gateway_cursor', 'gateway_id', 'id'),
        db.Index('ix_subzero_archive_legacy_cursor', db.text('upper(gateway_code)'), 'id',
                 postgresql_where=db.text('gateway_id IS NULL'), sqlite_where=db.text('gateway_id IS NULL')),
        db.CheckConstraint(
            "window_minutes IS NULL OR window_minutes >= 0",
            name="ck_sort_date_operations_window_minutes_nonnegative",
        ),
        db.CheckConstraint(
            "first_wave_window_minutes IS NULL OR first_wave_window_minutes >= 0",
            name="ck_sort_date_operations_first_wave_window_minutes_nonnegative",
        ),
        db.CheckConstraint(
            "second_wave_window_minutes IS NULL OR second_wave_window_minutes >= 0",
            name="ck_sort_date_operations_second_wave_window_minutes_nonnegative",
        ),
        db.UniqueConstraint(
            "sort_date",
            "gateway_code",
            "sort_name",
            name="uq_sort_date_operations_gateway_date_sort",
        ),
    )

    id = db.Column(db.Integer, primary_key=True)
    gateway_id = db.Column(db.Integer, db.ForeignKey("gateways.id"), nullable=True, index=True)
    sort_date = db.Column(db.Date, nullable=False, index=True)
    gateway_code = db.Column(db.String(8), nullable=False, index=True)
    sort_name = db.Column(db.String(32), nullable=False, index=True)
    # Per-Sort operator removals survive regeneration and physical row deletion.
    mission_removals = db.Column(db.JSON(none_as_null=True).with_variant(JSONB(none_as_null=True), "postgresql"), nullable=True)
    ramp_staffing_observation = db.Column(db.JSON(none_as_null=True).with_variant(JSONB(none_as_null=True), 'postgresql'), nullable=True)
    window_minutes = db.Column(db.Integer, nullable=True)
    first_wave_window_minutes = db.Column(db.Integer, nullable=True)
    second_wave_window_minutes = db.Column(db.Integer, nullable=True)
    load_planner_extension = db.Column(db.String(64), nullable=True)
    load_planner_radio_channel = db.Column(db.String(64), nullable=True)
    generated_at_utc = db.Column(db.DateTime, nullable=False, default=datetime.utcnow)
    generated_by_user_id = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=True)
    locked_at_utc = db.Column(db.DateTime, nullable=True)
    archived_at_utc = db.Column(db.DateTime, nullable=True)
    flight_api_last_attempted_poll_at_utc = db.Column(db.DateTime, nullable=True)
    flight_api_last_successful_poll_at_utc = db.Column(db.DateTime, nullable=True)
    flight_api_last_failed_poll_at_utc = db.Column(db.DateTime, nullable=True)
    flight_api_last_poll_status = db.Column(db.String(32), nullable=False, default="")
    flight_api_last_poll_summary = db.Column(db.String(255), nullable=False, default="")
    flight_api_next_auto_poll_eligible_at_utc = db.Column(db.DateTime, nullable=True)
    flight_api_auto_poll_in_progress_at_utc = db.Column(db.DateTime, nullable=True)
    flight_api_auto_poll_lock_token = db.Column(db.String(64), nullable=False, default="")
    flight_api_last_poll_snapshot_json = db.Column(db.Text, nullable=True)
    created_at = db.Column(db.DateTime, nullable=False, default=datetime.utcnow)
    updated_at = db.Column(
        db.DateTime,
        nullable=False,
        default=datetime.utcnow,
        onupdate=datetime.utcnow,
    )

    missions = db.relationship("SortDateMission", back_populates="sort_date_operation")
    neorain_report_entries = db.relationship("NeoRainReportEntry", back_populates="operation")
    google_mission_links = db.relationship(
        "SortDateGoogleMissionLink",
        back_populates="sort_date_operation",
        cascade="all, delete-orphan",
    )
    gateway = db.relationship("Gateway")
    generated_by_user = db.relationship("User")

    @validates("window_minutes")
    def validate_window_minutes(self, key, value):
        if value in (None, ""):
            return None

        value = int(value)
        if value < 0:
            raise ValueError("window_minutes cannot be negative.")

        return value

    @validates("first_wave_window_minutes", "second_wave_window_minutes")
    def validate_optional_window_minutes(self, key, value):
        if value in (None, ""):
            return None

        value = int(value)
        if value < 0:
            raise ValueError(f"{key} cannot be negative.")

        return value
