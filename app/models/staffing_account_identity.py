"""One reviewed staffing relationship per account, independent of access grants."""

from app.extensions import db


class StaffingAccountIdentity(db.Model):
    __tablename__ = "staffing_account_identities"
    user_id = db.Column(db.Integer, db.ForeignKey("users.id", ondelete="CASCADE"), primary_key=True)
    person_id = db.Column(
        db.Integer, db.ForeignKey("staffing_people.id", ondelete="SET NULL"), unique=True
    )
    state = db.Column(db.String(16), nullable=False, index=True)
    evidence = db.Column(db.String(64), nullable=False)
    decision = db.Column(db.String(16))
    user = db.relationship("User")
    person = db.relationship("StaffingPerson")
