"""Reptile-owned metadata. Flight facts and section ownership live on Sort models."""

from datetime import datetime
from app.extensions import db


class RampState(db.Model):
    __tablename__ = "neoreptile_state"
    gateway_id = db.Column(db.Integer, db.ForeignKey("gateways.id"), primary_key=True)
    scope = db.Column(db.String(60), primary_key=True)
    data = db.Column(db.JSON, nullable=False)


class RampEdit(db.Model):
    __tablename__ = "neoreptile_edits"
    id = db.Column(db.Integer, primary_key=True)
    gateway_id = db.Column(db.Integer, db.ForeignKey("gateways.id"), nullable=False)
    operation_id = db.Column(db.Integer, nullable=True, index=True)
    actor = db.Column(db.Integer, nullable=False)
    at = db.Column(db.DateTime, default=datetime.utcnow, nullable=False)
    change = db.Column(db.JSON, nullable=False)
