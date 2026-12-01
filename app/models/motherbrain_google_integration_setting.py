from datetime import datetime

from app.extensions import db


class MotherBrainGoogleIntegrationSetting(db.Model):
    __tablename__ = "motherbrain_google_integration_settings"
    __table_args__ = (
        db.UniqueConstraint(
            "gateway_id",
            "sort_name",
            name="uq_motherbrain_google_integration_gateway_sort",
        ),
    )

    id = db.Column(db.Integer, primary_key=True)
    gateway_id = db.Column(
        db.Integer,
        db.ForeignKey("gateways.id"),
        nullable=False,
        index=True,
    )
    gateway_code = db.Column(db.String(8), nullable=False, index=True)
    sort_name = db.Column(db.String(32), nullable=False, index=True)
    live_polling_enabled = db.Column(db.Boolean, nullable=False, default=False)
    ramp_staffing_reads_enabled = db.Column(db.Boolean, nullable=False, default=False, server_default=db.false())
    rain_integration_mode = db.Column(
        db.String(40),
        nullable=False,
        default="google_primary",
        server_default="google_primary",
    )
    rain_mirror_writes_enabled = db.Column(
        db.Boolean, nullable=False, default=False, server_default=db.false(),
    )
    # Kept deliberately independent from the Rain milestone migration bundle.
    # The operational bundle and final Scorpion fuel data migrate on different
    # schedules.
    rain_fuel_data_source = db.Column(
        db.String(16),
        nullable=False,
        default="google",
        server_default="google",
    )
    created_at = db.Column(db.DateTime, nullable=False, default=datetime.utcnow)
    updated_at = db.Column(
        db.DateTime,
        nullable=False,
        default=datetime.utcnow,
        onupdate=datetime.utcnow,
    )

    gateway = db.relationship("Gateway")


class NeoRainIntegrationEvent(db.Model):
    __tablename__ = "neorain_integration_events"
    __table_args__ = (db.Index("ix_rain_integration_scope_event", "gateway_id", "sort_name", "id"),)

    id = db.Column(db.Integer, primary_key=True)
    gateway_id = db.Column(db.Integer, db.ForeignKey("gateways.id"), nullable=False)
    sort_name = db.Column(db.String(32), nullable=False)
    actor_user_id = db.Column(db.Integer, db.ForeignKey("users.id"))
    action = db.Column(db.String(32), nullable=False)
    previous_mode = db.Column(db.String(40), nullable=False)
    mode = db.Column(db.String(40), nullable=False)
    previous_writes = db.Column(db.Boolean, nullable=False)
    writes = db.Column(db.Boolean, nullable=False)
    detail = db.Column(db.String(300), nullable=False)
    created_at = db.Column(db.DateTime, nullable=False, default=datetime.utcnow)
