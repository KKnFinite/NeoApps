"""Reptile-owned metadata. Flight facts and section ownership live on Sort models."""

from datetime import datetime
from app.extensions import db


class RampState(db.Model):
    __tablename__ = "neoreptile_state"
    gateway_id = db.Column(db.Integer, db.ForeignKey("gateways.id"), primary_key=True)
    scope = db.Column(db.String(60), primary_key=True)
    data = db.Column(db.JSON, nullable=False)

    @staticmethod
    def walk_for_tail(facts, tail):
        """Read only matching evidence within this Sort and arrival mission."""
        key = (tail or "").strip().upper()
        if not key:
            return ""
        if key == (facts.get("walk_tail") or "").strip().upper():
            return facts.get("walk") or ""
        return facts.get("prior_walks", {}).get(key, "")

    @staticmethod
    def record_walk(facts, tail, value):
        # Keep the original record until an explicit edit. A second aircraft
        # can finish the same mission without destroying the first one's WALK.
        key = (tail or "").strip().upper()
        previous = (facts.get("walk_tail") or "").strip().upper()
        if previous != key and facts.get("walk"):
            facts.setdefault("prior_walks", {})[previous] = facts["walk"]
        facts.get("prior_walks", {}).pop(key, None)
        facts.update(walk=value, walk_tail=key if value else "")


class RampEdit(db.Model):
    __tablename__ = "neoreptile_edits"
    id = db.Column(db.Integer, primary_key=True)
    gateway_id = db.Column(db.Integer, db.ForeignKey("gateways.id"), nullable=False)
    operation_id = db.Column(db.Integer, nullable=True, index=True)
    actor = db.Column(db.Integer, nullable=False)
    at = db.Column(db.DateTime, default=datetime.utcnow, nullable=False)
    change = db.Column(db.JSON, nullable=False)
