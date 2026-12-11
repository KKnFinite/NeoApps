from tests.html_contracts import document
from tests.sql_contracts import measure_authority_reads
import unittest

from sqlalchemy import event

from app import create_app
from app.extensions import db
from app.models import Gateway, GatewayMembership, GatewayNodeRole, NeoNode, PortalAppAccess, User
from app.models.user import ROLE_LEVELS
from app.services.access_control import (
    DEFAULT_NEONODES,
    backfill_default_gateway_node_roles,
    ensure_default_gateway_and_nodes,
    get_current_gateway,
    get_default_gateway,
    get_user_gateway_membership,
    get_user_node_role,
    prime_user_node_roles_for_request,
    request_default_gateway_access_for_user,
    user_has_app_access,
    user_can_access_node,
    user_has_gateway_access,
)
from app.services.permission_rules import ensure_default_permission_rules
from app.services.password_policy import set_user_password


class AccessControlTest(unittest.TestCase):
    def setUp(self):
        TestConfig = type(
            "TestConfig",
            (),
            {
                "SECRET_KEY": "test",
                "TESTING": True,
                "SQLALCHEMY_DATABASE_URI": "sqlite:///:memory:",
                "SQLALCHEMY_TRACK_MODIFICATIONS": False,
            },
        )
        self.app = create_app(TestConfig)
        self.context = self.app.app_context()
        self.context.push()
        db.create_all()
        ensure_default_permission_rules()

    def tearDown(self):
        db.session.remove()
        db.drop_all()
        self.context.pop()

    def test_role_ladder_order_and_no_legacy_read_only_role(self):
        self.assertLess(ROLE_LEVELS["watcher"], ROLE_LEVELS["operator"])
        self.assertLess(ROLE_LEVELS["operator"], ROLE_LEVELS["simulator"])
        self.assertLess(ROLE_LEVELS["simulator"], ROLE_LEVELS["master"])
        self.assertLess(ROLE_LEVELS["master"], ROLE_LEVELS["grandmaster"])
        unsupported_role = "view" + "er"
        self.assertNotIn(unsupported_role, ROLE_LEVELS)

    def test_gateway_membership_has_no_role_column(self):
        self.assertNotIn("role", GatewayMembership.__table__.columns)

    def test_default_gateway_and_nodes_are_seeded_for_rfd(self):
        gateway = ensure_default_gateway_and_nodes()
        db.session.commit()

        self.assertEqual(gateway.code, "RFD")
        self.assertEqual(gateway.name, "NeoGateway")
        self.assertTrue(gateway.is_active)
        self.assertEqual(get_default_gateway().code, "RFD")
        self.assertEqual(get_current_gateway().code, "RFD")
        self.assertEqual(
            {node.code for node in NeoNode.query.filter_by(is_active=True).all()},
            {code for code, _name, _sort_order in DEFAULT_NEONODES},
        )

    def test_approved_gateway_membership_grants_default_watcher_node_access(self):
        user = self._user("watcher_user")
        gateway = ensure_default_gateway_and_nodes()
        db.session.add(
            GatewayMembership(
                user_id=user.id,
                gateway_id=gateway.id,
                status="approved",
                is_active=True,
            )
        )
        db.session.commit()

        self.assertTrue(user_has_gateway_access(user, "RFD"))
        for node_code, _name, _sort_order in DEFAULT_NEONODES:
            with self.subTest(node_code=node_code):
                self.assertEqual(get_user_node_role(user, "RFD", node_code), "watcher")
                self.assertTrue(user_can_access_node(user, "RFD", node_code))
                self.assertFalse(
                    user_can_access_node(
                        user,
                        "RFD",
                        node_code,
                        minimum_role="operator",
                    )
                )

    def test_no_gateway_membership_denies_gateway_node_and_data_access(self):
        user = self._user("no_gateway_user")
        ensure_default_gateway_and_nodes()
        db.session.commit()

        self.assertFalse(user_has_gateway_access(user, "RFD"))
        self.assertIsNone(get_user_gateway_membership(user, "RFD"))
        self.assertIsNone(get_user_node_role(user, "RFD", "motherbrain"))
        self.assertFalse(user_can_access_node(user, "RFD", "motherbrain"))

        client = self.app.test_client()
        client.post(
            "/login",
            data={"username": "no_gateway_user", "password": "TestPassword123!"},
        )
        response = client.get("/motherbrain", follow_redirects=False)
        self.assertEqual(response.status_code, 302)
        self.assertEqual(response.location, "/access-pending")

    def test_approved_rfd_only_login_redirects_to_gateway(self):
        user, _membership = self._approved_user("approved_hub_user")
        db.session.commit()
        client = self.app.test_client()

        response = client.post(
            "/login",
            data={"username": user.username, "password": "TestPassword123!"},
            follow_redirects=False,
        )

        self.assertEqual(response.status_code, 302)
        self.assertEqual(response.location, "/rfd")

    def test_blocked_users_land_on_access_pending_and_cannot_access_rfd_or_sektor_launcher(self):
        gateway = ensure_default_gateway_and_nodes()
        pending = self._user("pending_hub_user")
        denied = self._user("denied_hub_user")
        no_membership = self._user("no_membership_hub_user")
        db.session.add(
            GatewayMembership(
                user_id=pending.id,
                gateway_id=gateway.id,
                status="pending",
                is_active=True,
            )
        )
        db.session.add(
            GatewayMembership(
                user_id=denied.id,
                gateway_id=gateway.id,
                status="denied",
                is_active=True,
            )
        )
        db.session.commit()

        for user in (pending, denied, no_membership):
            client = self.app.test_client()
            client.post(
                "/login",
                data={"username": user.username, "password": "TestPassword123!"},
                follow_redirects=False,
            )
            login = client.post(
                "/login",
                data={"username": user.username, "password": "TestPassword123!"},
                follow_redirects=False,
            )
            self.assertEqual(login.location, "/access-pending")

            for path in ("/rfd", "/rfd/sektor"):
                with self.subTest(username=user.username, path=path):
                    response = client.get(path, follow_redirects=False)
                    self.assertEqual(response.status_code, 302)
                    self.assertEqual(response.location, "/access-pending")

    def test_watcher_can_see_rfd_hub_but_cannot_enter_motherbrain(self):
        self._approved_user("watcher_hub_user")
        db.session.commit()
        client = self.app.test_client()
        client.post(
            "/login",
            data={"username": "watcher_hub_user", "password": "TestPassword123!"},
        )

        hub = client.get("/rfd")
        motherbrain = client.get("/motherbrain", follow_redirects=False)

        self.assertEqual(hub.status_code, 200)
        root = document(hub)
        launcher = root.one(cls='gateway-node-launcher')
        self.assertEqual(root.one('title').text, 'RFD | NeoGateway')
        card = launcher.one('article', 'gateway-node-motherbrain')
        self.assertEqual(card.attrs['aria-disabled'], 'true')
        self.assertIn('No Access', card.text)
        self.assertFalse(card.findall('a'))
        for node in ('sektor', 'ermac', 'scorpion'):
            self.assertEqual(launcher.one('a', f'gateway-node-{node}').attrs['href'], f'/neo{node}')
        self.assertEqual(len(launcher.one(cls='gateway-node-grid').findall(cls='gateway-node-card')), 6)
        self.assertFalse(root.findall(**{'data-operational-sidebar': None}))
        menu = root.one(**{'data-drawer-view':'menu'})
        self.assertFalse(menu.findall('form', action='/logout'))
        self.assertEqual(root.one('form', action='/logout').attrs['method'], 'post')
        for forbidden in ('Master Schedule', 'User Management', 'Access Requests'):
            self.assertNotIn(forbidden, menu.text)
        self.assertEqual(motherbrain.status_code, 302)
        self.assertEqual(motherbrain.location, '/rfd')

    def test_change_characters_menu_filters_accessible_node_targets(self):
        self._approved_user("watcher_character_user")
        db.session.commit()
        client = self.app.test_client()
        client.post(
            "/login",
            data={"username": "watcher_character_user", "password": "TestPassword123!"},
        )

        response = client.get("/neoermac")
        switcher = self._character_switcher_html(response)

        self.assertIn("Change Characters", switcher)
        self.assertIn("Neo", switcher)
        self.assertNotIn('href="/rfd"', switcher)
        self.assertNotIn("Gateway", switcher)
        self.assertNotIn("RFD Hub", switcher)
        self.assertIn('class="character-switcher-icon"', switcher)
        self.assertIn('class="character-switcher-label neo-menu-text"', switcher)
        self.assertIn("neo-brand__neo neo-word", switcher)
        self.assertIn("neo-brand__node node-word", switcher)
        self.assertIn('href="/neosektor"', switcher)
        self.assertIn(
            'src="/static/images/optimized/newlogo_sektor_small.webp',
            switcher,
        )
        self.assertIn("Sektor", switcher)
        self.assertIn('href="/neoscorpion"', switcher)
        self.assertIn(
            'src="/static/images/optimized/newlogo_scorpion_menu.png',
            switcher,
        )
        self.assertIn("Scorpion", switcher)
        self.assertNotIn('href="/neoermac"', switcher)
        self.assertIn('class="character-switcher-link node-ermac is-active" aria-current="true"', switcher)
        self.assertIn('>Current</span>', switcher)
        self.assertNotIn('href="/motherbrain"', switcher)
        self.assertNotIn("MotherBrain", switcher)
        self.assertNotIn("Reptile", switcher)
        self.assertIn('href="/neosubzero/"', switcher)
        self.assertIn('href="/neorain"', switcher)

    def test_change_characters_shows_motherbrain_only_with_motherbrain_access(self):
        _user, membership = self._approved_user("simulator_character_user")
        motherbrain = NeoNode.query.filter_by(code="motherbrain").one()
        db.session.add(
            GatewayNodeRole(
                gateway_membership_id=membership.id,
                node_id=motherbrain.id,
                role="simulator",
                is_active=True,
            )
        )
        db.session.commit()
        client = self.app.test_client()
        client.post(
            "/login",
            data={
                "username": "simulator_character_user",
                "password": "TestPassword123!",
            },
        )

        response = client.get("/neoermac")
        switcher = self._character_switcher_html(response)

        self.assertIn('href="/motherbrain"', switcher)
        self.assertIn(
            'src="/static/images/optimized/newlogo_motherbrain_small.webp',
            switcher,
        )
        self.assertIn('class="character-switcher-label neo-menu-text"', switcher)
        self.assertIn("MotherBrain", switcher)

    def test_change_characters_appears_on_authenticated_node_and_gateway_shells(self):
        self._approved_user("ermac_character_user")
        db.session.commit()
        client = self.app.test_client()
        client.post(
            "/login",
            data={"username": "ermac_character_user", "password": "TestPassword123!"},
        )

        rfd_response = client.get("/rfd")
        self.assertEqual(rfd_response.status_code, 200)
        self.assertIn(b"Change Characters", rfd_response.data)
        self.assertIn(b"data-character-switcher", rfd_response.data)

        for path in ("/neoermac", "/neosektor"):
            with self.subTest(path=path):
                response = client.get(path)
                self.assertEqual(response.status_code, 200)
                switcher = self._character_switcher_html(response)
                self.assertIn("Change Characters", switcher)
                self.assertNotIn(f'href="{path}"', switcher)
                if path == "/neosektor":
                    self.assertIn(
                        'src="/static/images/optimized/newlogo_ermac_small.webp',
                        switcher,
                    )

    def test_simulator_or_higher_can_enter_motherbrain(self):
        user, membership = self._approved_user("simulator_motherbrain_user")
        motherbrain = NeoNode.query.filter_by(code="motherbrain").first()
        db.session.add(
            GatewayNodeRole(
                gateway_membership_id=membership.id,
                node_id=motherbrain.id,
                role="simulator",
                is_active=True,
            )
        )
        db.session.commit()
        client = self.app.test_client()
        client.post(
            "/login",
            data={"username": user.username, "password": "TestPassword123!"},
        )

        response = client.get("/motherbrain", follow_redirects=True)

        self.assertEqual(response.status_code, 200)
        self.assertIn(b"MANAGE SORT", response.data)
        self.assertIn(b"data-motherbrain-dashboard", response.data)
        self.assertIn(b'src="/static/images/optimized/newlogo_motherbrain_small.webp', response.data)
        self.assertNotIn(b"motherbrain-dashboard-brand neo-brand-title", response.data)
        self.assertNotIn(b"motherbrain-current-sort-overview", response.data)
        self.assertNotIn(b"motherbrain_logo1.png", response.data)

    def test_approved_rfd_user_can_launch_neosektor(self):
        self._approved_user("sektor_launcher_user")
        db.session.commit()
        client = self.app.test_client()
        client.post(
            "/login",
            data={"username": "sektor_launcher_user", "password": "TestPassword123!"},
        )

        hub = client.get("/rfd")
        launch = client.get("/rfd/sektor", follow_redirects=False)
        internal_dashboard = client.get("/neosektor")

        self.assertEqual(hub.status_code, 200)
        self.assertIn(b"NeoSektor", hub.data)
        self.assertIn(b'href="/neosektor"', hub.data)
        self.assertNotIn(b'href="/rfd/sektor"', hub.data)
        self.assertEqual(internal_dashboard.status_code, 200)
        self.assertIn(b"NeoSektor", internal_dashboard.data)
        self.assertEqual(launch.status_code, 302)
        self.assertEqual(launch.location, "https://neosektor.onrender.com/")

    def test_approved_rfd_user_can_open_neoermac_from_hub(self):
        self._approved_user("ermac_launcher_user")
        db.session.commit()
        client = self.app.test_client()
        client.post(
            "/login",
            data={"username": "ermac_launcher_user", "password": "TestPassword123!"},
        )

        hub = client.get("/rfd")
        ermac = client.get("/neoermac")

        self.assertEqual(hub.status_code, 200)
        self.assertIn(b"NeoErmac", hub.data)
        self.assertIn(b'href="/neoermac"', hub.data)
        self.assertEqual(ermac.status_code, 200)
        self.assertIn(b"NeoErmac", ermac.data)

    def test_specific_gateway_node_role_overrides_default_watcher_per_node(self):
        user = self._user("node_role_user")
        gateway = ensure_default_gateway_and_nodes()
        membership = GatewayMembership(
            user_id=user.id,
            gateway_id=gateway.id,
            status="approved",
            is_active=True,
        )
        db.session.add(membership)
        db.session.flush()

        sektor = NeoNode.query.filter_by(code="sektor").first()
        db.session.add(
            GatewayNodeRole(
                gateway_membership_id=membership.id,
                node_id=sektor.id,
                role="operator",
                is_active=True,
            )
        )
        db.session.commit()

        self.assertEqual(get_user_node_role(user, "RFD", "sektor"), "operator")
        self.assertEqual(get_user_node_role(user, "RFD", "ermac"), "watcher")
        self.assertTrue(
            user_can_access_node(user, "RFD", "sektor", minimum_role="operator")
        )
        self.assertFalse(
            user_can_access_node(user, "RFD", "ermac", minimum_role="operator")
        )

    def test_shared_shell_node_roles_are_batched_and_reuse_request_cache(self):
        user, membership = self._approved_user("batched_shell_user")
        sektor = NeoNode.query.filter_by(code="sektor").one()
        rain = NeoNode.query.filter_by(code="rain").one()
        rain.is_active = False
        db.session.add(
            GatewayNodeRole(
                gateway_membership_id=membership.id,
                node_id=sektor.id,
                role="operator",
                is_active=True,
            )
        )
        db.session.commit()
        user_id = user.id
        statements = []

        def capture(_connection, _cursor, statement, _parameters, _context, _many):
            statements.append(statement.strip())

        with self.app.test_request_context("/neoermac"):
            event.listen(db.engine, "before_cursor_execute", capture)
            try:
                roles = prime_user_node_roles_for_request(
                    user,
                    "RFD",
                    ("sektor", "ermac", "rain"),
                )
                self.assertEqual(roles["sektor"], "operator")
                self.assertEqual(roles["ermac"], "watcher")
                self.assertIsNone(roles["rain"])
                self.assertEqual(get_user_node_role(user, "RFD", "sektor"), "operator")
                self.assertEqual(get_user_node_role(user, "RFD", "ermac"), "watcher")
                self.assertIsNone(get_user_node_role(user, "RFD", "rain"))
                prime_user_node_roles_for_request(
                    user,
                    "RFD",
                    ("sektor", "ermac", "rain"),
                )
            finally:
                event.remove(db.engine, "before_cursor_execute", capture)

        selects = [statement for statement in statements if statement.upper().startswith("SELECT")]
        writes = [
            statement
            for statement in statements
            if statement.upper().startswith(("INSERT", "UPDATE", "DELETE"))
        ]
        self.assertEqual(len(selects), 2)
        self.assertEqual(sum('from account_authorization_states' in s.lower() for s in selects), 1)
        self.assertEqual(sum('from gateways' in s.lower() for s in selects), 1)
        self.assertEqual(writes, [])
        self.assertEqual(user.id, user_id)

    def test_character_switcher_batch_is_bounded_and_read_only(self):
        user = self._user("bounded_shell_user")
        backfill_default_gateway_node_roles(user, role="watcher")
        db.session.commit()
        client = self.app.test_client()
        client.post(
            "/login",
            data={"username": user.username, "password": "TestPassword123!"},
        )
        statements = []

        def capture(_connection, _cursor, statement, _parameters, _context, _many):
            statements.append(statement.strip())

        event.listen(db.engine, "before_cursor_execute", capture)
        try:
            with measure_authority_reads() as authority_reads:
                response = client.get("/neoermac")
        finally:
            event.remove(db.engine, "before_cursor_execute", capture)

        self.assertEqual(response.status_code, 200)
        switcher = self._character_switcher_html(response)
        self.assertIn('href="/neosektor"', switcher)
        self.assertIn('href="/neoscorpion"', switcher)
        self.assertNotIn('href="/neoermac"', switcher)
        selects = [statement for statement in statements if statement.upper().startswith("SELECT")]
        writes = [
            statement
            for statement in statements
            if statement.upper().startswith(("INSERT", "UPDATE", "DELETE"))
        ]
        self.assertTrue(all(s.lstrip().upper().startswith('SELECT') for s in authority_reads))
        self.assertLessEqual(len(authority_reads), 6)
        self.assertLessEqual(len(selects) - len(authority_reads), 10)
        self.assertEqual(writes, [])

    def test_user_can_have_rfd_access_without_dfw_access(self):
        user = self._user("rfd_only_user")
        rfd = ensure_default_gateway_and_nodes()
        db.session.add(Gateway(code="DFW", name="NeoDFW", is_active=True))
        db.session.add(
            GatewayMembership(
                user_id=user.id,
                gateway_id=rfd.id,
                status="approved",
                is_active=True,
            )
        )
        db.session.commit()

        self.assertTrue(user_has_gateway_access(user, "RFD"))
        self.assertFalse(user_has_gateway_access(user, "DFW"))
        self.assertFalse(user_can_access_node(user, "DFW", "motherbrain"))

    def test_new_account_defaults_to_pending_rfd_access_request(self):
        user = self._user("pending_user")

        membership = request_default_gateway_access_for_user(user)
        db.session.commit()
        app_access = PortalAppAccess.query.filter_by(
            user_id=user.id,
            app_code="neogateway",
        ).one()

        self.assertEqual(membership.gateway.code, "RFD")
        self.assertEqual(membership.status, "pending")
        self.assertEqual(app_access.status, "pending")
        self.assertTrue(membership.is_active)
        self.assertFalse(user_has_app_access(user, "neogateway"))
        self.assertFalse(user_has_gateway_access(user, "RFD"))
        self.assertEqual(GatewayNodeRole.query.count(), 0)

    def test_existing_approved_gateway_membership_backfills_neogateway_app_access(self):
        user, membership = self._approved_user("legacy_gateway_user")
        db.session.commit()

        self.assertEqual(PortalAppAccess.query.count(), 0)
        self.assertTrue(user_has_app_access(user, "neogateway"))
        access = PortalAppAccess.query.filter_by(
            user_id=user.id,
            app_code="neogateway",
        ).one()

        self.assertEqual(access.status, "approved")
        self.assertEqual(access.role, "watcher")
        self.assertTrue(user_has_gateway_access(user, "RFD"))
        self.assertIsNotNone(membership)

    def test_user_without_neogateway_app_access_cannot_open_neogateway(self):
        user, _membership = self._approved_user("denied_app_user")
        db.session.add(
            PortalAppAccess(
                user_id=user.id,
                app_code="neogateway",
                status="denied",
                role="watcher",
                is_active=True,
            )
        )
        db.session.commit()
        client = self.app.test_client()
        client.post(
            "/login",
            data={"username": user.username, "password": "TestPassword123!"},
        )

        response = client.get("/rfd", follow_redirects=False)

        self.assertFalse(user_has_gateway_access(user, "RFD"))
        self.assertEqual(response.status_code, 302)
        self.assertEqual(response.location, "/access-pending")

    def test_backfill_grants_admin_approved_rfd_roles_only(self):
        user = self._user("admin_user")
        db.session.add(Gateway(code="DFW", name="NeoDFW", is_active=True))
        db.session.flush()

        membership = backfill_default_gateway_node_roles(user, role="grandmaster")
        db.session.commit()

        self.assertEqual(membership.gateway.code, "RFD")
        self.assertEqual(membership.status, "approved")
        self.assertTrue(user_has_app_access(user, "neogateway"))
        self.assertTrue(user_can_access_node(user, "RFD", "motherbrain", "grandmaster"))
        self.assertFalse(user_has_gateway_access(user, "DFW"))

    def _user(self, username):
        user = User(username=username, role="watcher")
        set_user_password(user, "TestPassword123!")
        db.session.add(user)
        db.session.flush()
        return user

    def _approved_user(self, username):
        user = self._user(username)
        gateway = ensure_default_gateway_and_nodes()
        membership = GatewayMembership(
            user_id=user.id,
            gateway_id=gateway.id,
            status="approved",
            is_active=True,
        )
        db.session.add(membership)
        db.session.flush()
        return user, membership

    def _character_switcher_html(self, response):
        html = response.data.decode()
        self.assertIn("data-character-switcher", html)
        return html.split("data-character-switcher", 1)[1].split("</details>", 1)[0]


if __name__ == "__main__":
    unittest.main()
