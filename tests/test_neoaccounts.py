"""Standalone and legacy account entry must agree with current, local authority."""
import re
from unittest import TestCase
from uuid import uuid4

from flask import g

from app import create_app
from app.extensions import db
from app.models import (AccountAccessRequest, AccountSecurityEvent, Gateway, GatewayMembership,
                        GatewayNodeRole, NeoNode, NeoScorpionVendorAccount, PortalAppAccess)
from app.services.account_foundation_schema import ensure_account_history_guards
from app.services.account_scope_cutover import activate, review
from app.services.request_cache import clear_request_cache
from tests.test_account_security_phase1 import PASSWORD
from tests.test_accounts_workspace import Inputs
from tests.test_scoped_authorization import prepare_scope_fixture


ENTRY = "/account/open-app/neoaccounts"
ROLES = "/neoaccounts/neoscorpion/roles?gateway=RFD"
RAIN = "/neoaccounts/neorain/roles?gateway=RFD"


class NeoAccountsTest(TestCase):
    def setUp(self):
        self.app = create_app(type("Config", (), dict(
            SECRET_KEY="isolated-accounts", TESTING=True, AUTO_BOOTSTRAP_DATABASE=False,
            SQLALCHEMY_DATABASE_URI="sqlite:///:memory:", SQLALCHEMY_TRACK_MODIFICATIONS=False,
        )))
        context = self.app.app_context()
        context.push()
        self.addCleanup(context.pop)
        self.addCleanup(db.engine.dispose)
        self.addCleanup(db.session.remove)
        db.create_all()
        ensure_account_history_guards(db.session.connection())
        self.root, self.backup, self.subject, self.master, self.peer = prepare_scope_fixture()
        self.client = self.app.test_client()
        self.sign_in(self.master)

    def sign_in(self, user):
        with self.client.session_transaction() as session:
            session.clear()
            from app.services.auth_session_security import establish_authenticated_session
            session.update(_user_id=str(user.id), _fresh=True)
            establish_authenticated_session(session, user)
        g.pop("_login_user", None)
        clear_request_cache()

    def activate(self):
        from flask_login import login_user
        with self.app.test_request_context():
            login_user(self.root)
            activate(review()["token"], PASSWORD, "ACTIVATE SCOPED PERMISSIONS")
            db.session.commit()
        self.sign_in(self.master)

    def grant(self, user, code="scorpion"):
        return (GatewayNodeRole.query.join(GatewayMembership).join(NeoNode)
                .filter(GatewayMembership.user_id == user.id, NeoNode.code == code).one())

    def form(self, user):
        page = self.client.get(ROLES)
        self.assertEqual(page.status_code, 200)
        body = page.get_data(as_text=True)
        row = re.search(f'data-contextual-post="scoped-role-{user.id}"(.*?)</form>', body, re.S)
        self.assertIsNotNone(row)
        return {**Inputs(row.group()).values, "reason": "Reviewed job duties", "role": "simulator"}

    def test_automatic_first_scope_last_revocation_and_original_access(self):
        self.sign_in(self.subject)
        self.assertEqual(self.client.get(ENTRY).status_code, 403)
        self.assertNotIn(b"NeoAccounts", self.client.get("/my-account").data)
        self.grant(self.subject).role = "master"
        db.session.commit()
        self.assertEqual(self.client.get(ENTRY).location, ROLES)
        self.assertIn(b'data-app-destination="neoaccounts"', self.client.get("/my-account").data)
        self.grant(self.subject, "rain").role = "master"
        db.session.commit()
        page = self.client.get(RAIN)
        self.assertIn(b"RFD \xc2\xb7 NeoRain", page.data)
        self.assertNotIn(b"NeoSektor", page.data)
        self.assertEqual(self.client.get(ENTRY).location, RAIN)
        self.grant(self.subject, "rain").is_active = False
        db.session.commit()
        self.assertEqual(self.client.get(ENTRY).location, ROLES)
        self.assertEqual(self.client.get(RAIN).status_code, 403)
        self.grant(self.subject).role = "operator"
        db.session.commit()
        self.assertEqual(self.client.get(ENTRY).status_code, 403)
        self.assertEqual(self.client.post(ROLES).status_code, 403)
        self.assertEqual(self.client.get("/my-account").status_code, 200)

    def check_ceiling(self):
        data = self.form(self.subject)
        self.assertEqual(self.client.post(RAIN, data=data).status_code, 403)
        self.assertEqual(self.client.get(ROLES.replace("RFD", "MCI")).status_code, 403)
        self.assertEqual(self.client.get("/neoaccounts/neoapps/permissions").status_code, 403)
        self.assertNotEqual(self.client.get("/accounts").status_code, 200)
        for role in ("master", "grandmaster"):
            self.assertEqual(self.client.post(ROLES, data={**data, "role": role}).status_code, 400)
            self.assertEqual(self.grant(self.subject).role, "operator")
        for user in (self.master, self.peer, self.root):
            self.assertNotIn(f'data-contextual-post="scoped-role-{user.id}"'.encode(), self.client.get(ROLES).data)
        self.assertEqual(self.client.post(ROLES, data=data).status_code, 302)
        self.assertEqual(self.grant(self.subject).role, "simulator")
        self.assertEqual(self.client.post(ROLES, data=data).status_code, 409)
        data = self.form(self.subject)
        self.grant(self.master).is_active = False
        db.session.commit()
        self.assertEqual(self.client.post(ROLES, data=data).status_code, 403)
        self.assertEqual(self.grant(self.subject).role, "simulator")

    def test_original_ceiling(self):
        self.check_ceiling()

    def test_scoped_ceiling(self):
        self.activate()
        self.check_ceiling()

    def test_gateway_revocation_and_restricted_identity(self):
        self.activate()
        gateway = Gateway(code="MCI", name="Other gateway")
        db.session.add(gateway)
        db.session.flush()
        member = GatewayMembership(user_id=self.master.id, gateway_id=gateway.id, status="approved")
        db.session.add(member)
        db.session.flush()
        db.session.add(GatewayNodeRole(gateway_membership_id=member.id, role="master",
                                       node_id=NeoNode.query.filter_by(code="rain").one().id))
        db.session.commit()
        other = RAIN.replace("RFD", "MCI")
        self.assertEqual(self.client.get(other).status_code, 200)
        self.assertNotIn(self.subject.first_name.encode(), self.client.get(other).data)
        self.assertEqual(self.client.get(RAIN).status_code, 403)
        member.is_active = False
        db.session.commit()
        self.assertEqual(self.client.get(other).status_code, 403)
        app = PortalAppAccess.query.filter_by(user_id=self.master.id, app_code="neogateway").one()
        app.is_active = False
        db.session.commit()
        self.assertEqual(self.client.get(ENTRY).status_code, 403)
        db.session.add(NeoScorpionVendorAccount(user_id=self.backup.id, gateway_id=gateway.id,
                                               invited_by_user_id=self.root.id))
        db.session.commit()
        self.sign_in(self.backup)
        self.assertNotIn(b"NeoAccounts", self.client.get("/my-account").data)
        self.assertEqual(self.client.get(ROLES).status_code, 403)

    def test_scoped_inherited_oversight_and_protected_subject(self):
        self.activate()
        app = PortalAppAccess.query.filter_by(user_id=self.subject.id, app_code="neogateway").one()
        app.role = "grandmaster"
        db.session.commit()
        self.assertNotIn(f'data-contextual-post="scoped-role-{self.subject.id}"'.encode(), self.client.get(ROLES).data)
        self.sign_in(self.subject)
        self.assertEqual(self.client.get(RAIN).status_code, 200)
        self.assertEqual(self.client.get("/neoaccounts/neostaffing/permissions").status_code, 403)
        self.assertEqual(self.client.get("/neoaccounts/neogateway/accounts").status_code, 403)

    def test_application_and_platform_authority_stay_separate(self):
        self.activate()
        self.master.role = "master"
        db.session.add(PortalAppAccess(user_id=self.master.id, app_code="neostaffing", role="grandmaster",
                                       status="approved", is_active=True))
        db.session.commit()
        self.assertEqual(self.client.get("/neoaccounts/neostaffing/accounts").status_code, 200)
        self.assertEqual(self.client.get("/neoaccounts/neogateway/accounts").status_code, 403)
        self.sign_in(self.root)
        self.assertEqual(self.client.get(ENTRY).location, "/accounts")
        page = self.client.get("/accounts")
        self.assertIn(b"NeoAccounts", page.data)
        self.assertNotIn(b"Change Characters", page.data)
        self.assertIn(b"ID Errors", page.data)
        self.assertIn(b'data-operational-sidebar', page.data)
        self.assertEqual(self.client.get("/neoscorpion/permissions").status_code, 200)

    def test_cannot_request_or_grant_derived_app(self):
        self.sign_in(self.subject)
        account = self.client.get("/my-account")
        data = Inputs(account.data).values
        data.update(app_code="neoaccounts", reason="Forged request", request_key=str(uuid4()))
        self.assertEqual(self.client.post("/my-account/app-access", data=data).status_code, 400)
        self.assertFalse(AccountAccessRequest.query.filter_by(app_code="neoaccounts").count())
        self.assertFalse(PortalAppAccess.query.filter_by(app_code="neoaccounts").count())
        self.assertFalse(AccountSecurityEvent.query.filter_by(subject_user_id=self.subject.id).count())
