"""Explicit canonical scope projection and isolated candidate comparison.

The deployed permission_rules/user_can engine remains authoritative. This module
reads canonical adapters without calling getters which can seed missing grants.
Staged roles are evaluated separately; old and new rights are never unioned.
"""
from dataclasses import dataclass

from sqlalchemy import and_, literal, select, union_all

from app.extensions import db
from app.models import AccountScopedRole, Gateway, GatewayMembership, GatewayNodeRole, NeoNode, PortalAppAccess, User
from app.models.neoscorpion_vendor import NeoScorpionVendorAccount
from app.models.user import ROLE_LEVELS


APP_CODES = frozenset({"neogateway", "neostaffing", "neobid"})
DEFAULT_NODE_ROLE = "watcher"


def effective_node_role(grant):
    """Resolve a node grant after the account, app, gateway and node gates pass."""
    if grant is None:
        return DEFAULT_NODE_ROLE
    return grant.role if grant.is_active else None


@dataclass(frozen=True)
class Scope:
    kind: str
    app_code: str | None = None
    gateway_id: int | None = None
    node_id: int | None = None

    def __post_init__(self):
        positive = lambda value: type(value) is int and value > 0
        valid = (
            self.kind == "neoapps" and self.app_code is None and self.gateway_id is None and self.node_id is None
            or self.kind == "application" and isinstance(self.app_code, str) and self.app_code in APP_CODES and self.gateway_id is None and self.node_id is None
            or self.kind == "gateway" and self.app_code == "neogateway" and positive(self.gateway_id) and self.node_id is None
            or self.kind == "node" and self.app_code == "neogateway" and positive(self.gateway_id) and positive(self.node_id)
        )
        if not valid:
            raise ValueError("Invalid explicit account scope.")

    @property
    def key(self):
        if self.kind == "neoapps":
            return "neoapps"
        if self.kind == "application":
            return "app:" + self.app_code
        if self.kind == "gateway":
            return f"gateway:{self.gateway_id}"
        return f"node:{self.gateway_id}:{self.node_id}"


@dataclass(frozen=True)
class Authority:
    user_id: int
    session_version: int
    active: bool
    restricted: bool
    # Tuples, not ORM objects or long-lived authorization caches.
    roles: tuple[tuple[str, str], ...]
    applications: frozenset[str]
    gateways: frozenset[int]
    nodes: frozenset[int]
    gateway_codes: tuple = ()
    node_codes: tuple = ()

    def role(self, scope):
        if not self.active or self.restricted:
            return None
        if scope.kind != "neoapps" and scope.app_code not in self.applications:
            return None
        if scope.kind in {"gateway", "node"} and scope.gateway_id not in self.gateways:
            return None
        if scope.kind == "node" and scope.node_id not in self.nodes:
            return None
        return dict(self.roles).get(scope.key)

    def can_administer(self, scope):
        """Parent oversight is a capability, not an inherited operational role."""
        if self.role(Scope("neoapps")) == "grandmaster":
            return True
        if scope.kind == "application":
            return (self.role(Scope("neoapps")) == "master"
                    and self.role(scope) == "grandmaster")
        if scope.kind in {"gateway", "node"}:
            if scope.gateway_id not in self.gateways or 'neogateway' not in self.applications:
                return False
            if scope.kind=='node' and scope.node_id not in self.nodes:
                return False
            parent=self.role(Scope('application','neogateway'))=='grandmaster'
            gateway=self.role(Scope('gateway','neogateway',scope.gateway_id))=='grandmaster'
            return parent or gateway or (scope.kind=='node' and self.role(scope)=='master')
        return False


def read_authority(user_id, *, proposed=False):
    """Read-only bounded adapter. No seeding, autoflush, mutations or global cache."""
    with db.session.no_autoflush:
        from app.services.account_scope_runtime import scoped_active
        explicit=scoped_active()
        # One consistent statement. Keep the projections additive rather than
        # multiplying application rows by memberships and node grants.
        records = [
            select(literal("user").label("kind"), User.id.label("id"), User.role.label("role"),
                   User.is_active.label("is_active"), User.auth_session_version.label("reference"),
                   NeoScorpionVendorAccount.user_id.is_not(None).label("flag"), literal("").label("code"))
            .outerjoin(NeoScorpionVendorAccount, NeoScorpionVendorAccount.user_id == User.id)
            .where(User.id == user_id),
            select(literal("gateway"), Gateway.id, None, Gateway.is_active, None,
                   and_(GatewayMembership.status == "approved", GatewayMembership.is_active.is_(True)), Gateway.code)
            .outerjoin(GatewayMembership, and_(GatewayMembership.gateway_id == Gateway.id,
                                                GatewayMembership.user_id == user_id)),
            select(literal("node"), NeoNode.id, None, NeoNode.is_active, None, False, NeoNode.code),
            select(literal("grant"), GatewayNodeRole.node_id, GatewayNodeRole.role, GatewayNodeRole.is_active,
                   GatewayMembership.gateway_id, False, None)
            .join(GatewayMembership).where(GatewayMembership.user_id == user_id),
        ]
        # Pair each approved application with its role without losing explicit
        # denial/revocation rows needed to suppress the legacy fallback.
        records.append(select(literal("application"), PortalAppAccess.id,
                              PortalAppAccess.role, PortalAppAccess.is_active,
                              None, PortalAppAccess.status == "approved", PortalAppAccess.app_code).where(PortalAppAccess.user_id == user_id))
        if explicit:
            records.append(select(literal("rank"), AccountScopedRole.gateway_id, AccountScopedRole.role,
                                  AccountScopedRole.is_active, None, False, None)
                           .where(AccountScopedRole.user_id == user_id, AccountScopedRole.kind == "gateway"))
        rows = db.session.execute(union_all(*records)).all()
        user = next(r for r in rows if r.kind == "user")
        memberships = [r for r in rows if r.kind == "gateway" and r.is_active]
        nodes = [r for r in rows if r.kind == "node" and r.is_active]
        apps = {r.code: r for r in rows if r.kind == "application"}
        entitled_apps = {code for code, r in apps.items() if r.is_active and r.flag}
        gateways = {m.id for m in memberships if m.flag}
        # Preserve the live adapter's documented legacy app fallback ONLY on the
        # current side of comparison. An explicit denial/tombstone always wins.
        app_roles = {code: apps[code].role for code in entitled_apps}
        if not explicit and "neogateway" not in apps and gateways:
            entitled_apps.add("neogateway")
            app_roles["neogateway"] = user.role
        roles = {"neoapps": user.role}
        roles.update({"app:" + code: role for code, role in app_roles.items()})
        roles.update({f"gateway:{r.id}": r.role for r in rows if r.kind == "rank" and r.is_active})
        grant_map = {(r.reference, r.id): r for r in rows if r.kind == "grant"}
        for gateway_id in gateways:
            for node in nodes:
                role = effective_node_role(grant_map.get((gateway_id, node.id)))
                if role:
                    roles[f"node:{gateway_id}:{node.id}"] = role
        if proposed and not explicit:
            roles = {r.scope_key: r.role for r in db.session.query(AccountScopedRole.scope_key, AccountScopedRole.role)
                     .filter_by(user_id=user_id, is_active=True).all()}
        return Authority(user.id, user.reference, user.is_active, user.flag,
                         tuple(sorted(roles.items())), frozenset(entitled_apps), frozenset(gateways),
                         frozenset(n.id for n in nodes),
                         tuple((m.id, m.code) for m in memberships),
                         tuple((n.id, n.code) for n in nodes))


def compare_authority(user_id, scopes):
    """Return differences for explicit review; never authorizes a request."""
    before, after = read_authority(user_id), read_authority(user_id, proposed=True)
    return tuple({"scope": scope.key, "current_role": before.role(scope), "proposed_role": after.role(scope),
                  "current_admin": before.can_administer(scope), "proposed_admin": after.can_administer(scope)}
                 for scope in scopes if (before.role(scope), before.can_administer(scope))
                 != (after.role(scope), after.can_administer(scope)))
