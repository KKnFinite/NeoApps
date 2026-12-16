"""Resolve administration from the current request, never from an app grant or a visit."""
from dataclasses import dataclass

from flask import abort, current_app, redirect, request, session, url_for
from flask_login import current_user, login_required

from app.neoaccounts import bp
from app.services.access_control import is_restricted_driver
from app.services.account_authority import Scope
from app.services.account_scope_runtime import NODE_PATHS, authority, scoped_active
from app.services.request_cache import request_cached


@dataclass(frozen=True)
class Destination:
    scope: Scope
    owner: str
    label: str
    gateway: str = ""

    def url(self, page=None):
        if not page and self.scope.kind == "neoapps":
            return url_for("auth.accounts_people")
        if not page:
            page = "roles" if self.scope.kind == "node" else "permissions"
        return url_for("auth.neoaccounts_" + page, owner=self.owner,
                       gateway=self.gateway or None, kind="application" if self.scope.kind == "application" else None)


def _destinations():
    if not current_user.is_authenticated or not current_user.is_active or is_restricted_driver(current_user):
        return {}
    evidence = authority(current_user)
    active = scoped_active()
    result = {}

    def include(scope, owner, name, gateway=""):
        # Legacy node administration is direct Master+ only. A staged parent
        # rank cannot take effect before the reviewed cutover.
        if not active and scope.kind in {"node", "gateway"}:
            allowed = (evidence.role(Scope("neoapps")) == "grandmaster" or
                       scope.kind == "node" and evidence.role(scope) in {"master", "grandmaster"})
        else:
            allowed = evidence.can_administer(scope)
        if allowed:
            result[scope.key] = Destination(scope, owner, name, gateway)

    include(Scope("neoapps"), "neoapps", "NeoApps")
    for owner, name in (("neogateway", "NeoGateway"), ("neostaffing", "NeoStaffing")):
        include(Scope("application", owner), owner, name)
    for gid, gateway in sorted(evidence.gateway_codes, key=lambda item: item[1]):
        if not active and gateway != current_app.config["DEFAULT_GATEWAY_CODE"]:
            continue
        include(Scope("gateway", "neogateway", gid), "neogateway", f"{gateway} · Gateway", gateway)
        for nid, code in sorted(evidence.node_codes, key=lambda item: item[1]):
            if code in NODE_PATHS:
                name = "MotherBrain" if code == "motherbrain" else "Neo" + code.title()
                include(Scope("node", "neogateway", gid, nid), NODE_PATHS[code], f"{gateway} · {name}", gateway)
    return result


def eligible():
    from app.services.account_security import platform_grandmaster
    return platform_grandmaster(current_user) or bool(destinations())


def destinations():
    return request_cached("neoaccounts.destinations", (current_user.id,), _destinations)


def origin():
    owner = request.path.strip("/").split("/")[0]
    if owner == "rfd":
        owner = "neogateway"
    if owner not in {*NODE_PATHS.values(), "neogateway", "neostaffing"}:
        return None
    gateway = current_app.config["DEFAULT_GATEWAY_CODE"]
    return next((d for d in destinations().values() if d.owner == owner and
                 ((d.gateway and d.gateway == gateway) or (not d.gateway and owner == "neostaffing"))), None)


def landing():
    available = destinations()
    if not available:
        abort(403)
    previous = session.get("neoaccounts_scope")
    if previous and previous[0] == current_user.id and previous[1] in available:
        return available[previous[1]].url()
    return next(iter(available.values())).url()


@bp.get("/")
@login_required
def home():
    return redirect(landing())


def workspace(scope, tabs, active_tab):
    available = destinations()
    selected = available.get(scope.key if scope else "neoapps")
    if selected is None:
        return None
    visit = [current_user.id, selected.scope.key]
    if request.method == "GET" and session.get("neoaccounts_scope") != visit:
        session["neoaccounts_scope"] = visit
    links = list(tabs) if selected.scope.kind == "neoapps" else []
    if selected.scope.kind == "neoapps" and not links:
        from app.neoaccounts.accounts import _tabs
        links = _tabs("")["workspace_tabs"]
    if selected.scope.kind != "application" and (scoped_active() or selected.scope.kind == "node"):
        links.append(("roles", "Role assignments", selected.url("roles")))
    elif selected.scope.kind == "application" and scoped_active():
        links.append(("application_access", "Application access", selected.url("application_access")))
    links.append(("permissions", "Permission rules", selected.url("permissions")))
    return dict(scopes=available.values(), selected=selected, links=links,
                active=active_tab or (request.endpoint or "").removeprefix("auth.scoped_").removeprefix("auth.neoaccounts_"))


@bp.app_context_processor
def navigation():
    return {"neoaccounts_eligible": eligible, "resolve_accounts_workspace": workspace,
            "account_origin": origin}
