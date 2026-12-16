"""NeoAccounts directory reads must stay bounded and retain single-account review semantics."""
from datetime import UTC, datetime
from unittest import TestCase

from flask_login import login_user
from sqlalchemy import event

from app import create_app
from app.extensions import db
from app.models import (
    AccountAccessRequest, AccountScopedRole, AccountSecurityEvent, FuelDriverIdentity, FuelVendorCompany,
    FuelVendorMembership, Gateway, GatewayMembership, GatewayNodeRole, NeoNode, PortalAppAccess, User,
)
from app.models.account_preference import AccountPreference
from app.services.access_control import ensure_default_gateway_and_nodes
from app.services.account_authority import Scope
from app.services.account_foundation import AccountConflict
from app.services.accounts_workspace import review_tokens, verify_review
from app.services.scoped_access_management import directory_roles, pending_attempts


class NeoAccountsBatchTest(TestCase):
    def setUp(self):
        app = create_app(type("Config", (), dict(
            SECRET_KEY="directory-batch-test", TESTING=True, AUTO_BOOTSTRAP_DATABASE=False,
            SQLALCHEMY_DATABASE_URI="sqlite:///:memory:", SQLALCHEMY_TRACK_MODIFICATIONS=False,
        )))
        ctx = app.test_request_context()
        ctx.push()
        self.addCleanup(ctx.pop)
        self.addCleanup(db.engine.dispose)
        self.addCleanup(db.session.remove)
        db.create_all()
        gateway = ensure_default_gateway_and_nodes()
        other = Gateway(code="OTHER", name="Other gateway")
        actor = User(username="admin", password_hash="unused", role="grandmaster")
        self.users = [User(username=f"subject-{i}", password_hash="unused") for i in range(25)]
        db.session.add_all([actor, other, *self.users])
        db.session.flush()
        login_user(actor)
        node = NeoNode.query.filter_by(code="rain").one()
        self.node = Scope("node", "neogateway", gateway.id, node.id)
        self.gateway = Scope("gateway", "neogateway", gateway.id)
        self.app = Scope("application", "neostaffing")
        self.a, self.b = self.users[:2]
        first = GatewayMembership(user_id=self.a.id, gateway_id=gateway.id, status="approved")
        second = GatewayMembership(user_id=self.a.id, gateway_id=other.id, status="approved")
        self.company = FuelVendorCompany(name="Fixture", name_key="fixture", gateway_id=gateway.id,
                                         verified_by_user_id=actor.id, verification_reference="fixture")
        receipt = AccountSecurityEvent(action="fixture", actor_user_id=actor.id, subject_user_id=self.b.id, details={})
        db.session.add_all([first, second, self.company, receipt])
        db.session.flush()
        self.grant = GatewayNodeRole(gateway_membership_id=first.id, node_id=node.id, role="operator", is_active=False)
        db.session.add_all([
            self.grant, GatewayNodeRole(gateway_membership_id=second.id, node_id=node.id, role="master"),
            PortalAppAccess(user_id=self.b.id, app_code="neostaffing", status="approved", role="operator"),
            PortalAppAccess(user_id=self.b.id, app_code="neogateway", status="approved", role="master"),
            AccountScopedRole(user_id=self.b.id, kind="gateway", scope_key=self.gateway.key, app_code="neogateway",
                              gateway_id=gateway.id, role="watcher", security_event_id=receipt.id),
            AccountAccessRequest(user_id=self.a.id, app_code="neostaffing", request_key="first", reason="correct"),
            AccountAccessRequest(user_id=self.a.id, app_code="neogateway", request_key="second", reason="other"),
            AccountAccessRequest(user_id=self.b.id, app_code="neostaffing", request_key="third", reason="old", state="denied"),
            AccountPreference(user_id=self.a.id), FuelDriverIdentity(user_id=self.a.id),
            FuelVendorMembership(user_id=self.a.id, company_id=self.company.id, verified_by_user_id=actor.id,
                                 verification_reference="fixture"),
        ])
        db.session.flush()

    def test_only_requested_scope_and_subjects(self):
        self.assertEqual(directory_roles([self.b], Scope("neoapps")), {self.b.id: self.b})
        self.assertEqual(directory_roles(self.users, self.node), {self.a.id: self.grant})
        self.assertEqual(directory_roles(self.users, self.app)[self.b.id].role, "operator")
        self.assertEqual(directory_roles(self.users, self.gateway)[self.b.id].role, "watcher")
        self.assertEqual(directory_roles([self.a], self.gateway), {})
        attempts = pending_attempts(self.users, self.app)
        self.assertEqual({uid: [row.reason for row in rows] for uid, rows in attempts.items()},
                         {self.a.id: ["correct"]})
        self.assertEqual(pending_attempts(self.users, self.gateway), {})

    def test_page_tokens_verify_independently_and_reject_stale_reviews(self):
        tokens = review_tokens(self.users)
        self.a.last_login = datetime.now(UTC).replace(tzinfo=None)
        db.session.flush()
        verify_review(self.a, tokens[self.a.id])
        verify_review(self.b, tokens[self.b.id])
        with self.assertRaises(AccountConflict):
            verify_review(self.a, tokens[self.b.id])
        self.company.version += 1
        db.session.flush()
        with self.assertRaises(AccountConflict):
            verify_review(self.a, tokens[self.a.id])
        verify_review(self.b, tokens[self.b.id])
        fresh = review_tokens(self.users)
        self.grant.is_active = True
        db.session.flush()
        with self.assertRaises(AccountConflict):
            verify_review(self.a, fresh[self.a.id])
        verify_review(self.b, fresh[self.b.id])

    def test_one_and_twenty_five_subjects_cost_the_same_number_of_selects(self):
        statements = []

        def capture(_connection, _cursor, sql, *_args):
            statements.append(sql)

        def reads(users):
            statements.clear()
            directory_roles(users, self.node)
            pending_attempts(users, self.app)
            review_tokens(users)
            self.assertTrue(all(sql.lstrip().upper().startswith("SELECT") for sql in statements))
            return len(statements)

        event.listen(db.engine, "before_cursor_execute", capture)
        try:
            self.assertEqual(reads([]), 0)
            single = reads([self.a])
            self.assertLessEqual(single, 13)
            self.assertEqual(reads(self.users), single)
        finally:
            event.remove(db.engine, "before_cursor_execute", capture)
