"""Read-only People directory projection over the existing operational grants."""
from sqlalchemy import and_, case, func, or_

from app.models import GatewayMembership, GatewayNodeRole, NeoNode, PortalAppAccess, User
from app.models.user import ROLE_LEVELS
from app.services.account_authority import DEFAULT_NODE_ROLE
from app.services.account_scope_runtime import NODE_PATHS, scoped_active


# Every GatewayNodeRole uses this same hierarchy. These are effective thresholds,
# not a list of roles the administrator may grant.
MINIMUM_ROLES = tuple(sorted(ROLE_LEVELS, key=ROLE_LEVELS.get))


def people_node_filter(query, gateway, *, node="", minimum_role=""):
    """Narrow the already-authorized directory and project each matching role.

    The caller supplies the current gateway, never a gateway from query params.
    An unfiltered directory still includes inactive and restricted accounts.
    """
    nodes = (NeoNode.query.with_entities(NeoNode.id, NeoNode.code, NeoNode.name)
             .filter(NeoNode.is_active.is_(True), NeoNode.code.in_(tuple(NODE_PATHS)))
             .order_by(NeoNode.sort_order, NeoNode.code).all()) if gateway.is_active else []
    if not node and not minimum_role:
        return query, nodes, []

    selected = [item for item in nodes if not node or item.code == node]
    minimum = minimum_role or DEFAULT_NODE_ROLE
    if not selected or minimum not in MINIMUM_ROLES:
        return query.filter(False), nodes, []

    explicit = scoped_active()
    approved = and_(PortalAppAccess.is_active.is_(True), PortalAppAccess.status == "approved")
    if not explicit:
        # Only the legacy adapter inherits an absent app grant from membership.
        approved = or_(approved, PortalAppAccess.id.is_(None))

    query = (query.join(GatewayMembership, GatewayMembership.user_id == User.id)
             .outerjoin(PortalAppAccess, and_(PortalAppAccess.user_id == User.id,
                                              PortalAppAccess.app_code == "neogateway"))
             .join(NeoNode, NeoNode.id.in_([item.id for item in selected]))
             .outerjoin(GatewayNodeRole, and_(GatewayNodeRole.gateway_membership_id == GatewayMembership.id,
                                              GatewayNodeRole.node_id == NeoNode.id))
             .filter(User.is_active.is_(True), ~User.scorpion_vendor.has(),
                     GatewayMembership.gateway_id == gateway.id,
                     GatewayMembership.is_active.is_(True), GatewayMembership.status == "approved",
                     approved, NeoNode.is_active.is_(True),
                     or_(GatewayNodeRole.id.is_(None), GatewayNodeRole.is_active.is_(True))))

    # Mirror effective_node_role and permission_rules.user_can. Explicitly disabled
    # rows never fall back to Watcher. Platform oversight only raises an active
    # node Master after cutover, never a Watcher or an unrelated node grant.
    role = func.coalesce(GatewayNodeRole.role, DEFAULT_NODE_ROLE)
    if explicit:
        role = case((and_(User.role == "grandmaster", GatewayNodeRole.role == "master"),
                     "grandmaster"), else_=role)
    query = query.filter(role.in_([r for r in MINIMUM_ROLES if ROLE_LEVELS[r] >= ROLE_LEVELS[minimum]]))
    if len(selected) == 1:
        return query.add_columns(role), nodes, selected

    # One membership per gateway and one grant per membership/node. Each
    # aggregate has at most one non-null value. No lexical role comparison.
    columns = [func.max(case((NeoNode.id == item.id, role))) for item in selected]
    return query.group_by(User.id).add_columns(*columns), nodes, selected
