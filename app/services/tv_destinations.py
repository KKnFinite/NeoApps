"""Authorized full-page destinations for the operational TV screens."""
from dataclasses import dataclass

from flask import current_app, request, url_for
from flask_login import current_user

from app.neonodes.neoraiden.services import can_open_raiden
from app.services.access_control import user_can_access_node
from app.services.permission_rules import user_can


@dataclass(frozen=True)
class TVScreen:
    endpoint: str
    label: str
    node: str | None = None
    view_permission: str | None = None
    edit_permission: str | None = None

    def url(self, gateway):
        if self.node is None:
            if can_open_raiden(current_user, gateway):
                return url_for(self.endpoint, gateway=gateway.code, tv=1)
        elif (gateway.code == current_app.config["DEFAULT_GATEWAY_CODE"]
              and user_can_access_node(current_user, gateway.code, self.node)
              and (user_can(self.view_permission) or (self.edit_permission and user_can(self.edit_permission)))):
            return url_for(self.endpoint, tv=1)
        return None


LANDSCAPE_SCREENS = (
    TVScreen("neoraiden.index", "Raiden TV"),
    TVScreen("neosubzero.ucc", "DUCC TV", "subzero", "neosubzero.ucc.view", "neosubzero.ucc.edit"),
)


def tv_destinations(gateway):
    # Only Raiden supports historical Sort selection. Other screens deliberately
    # resolve their own current Sort instead of receiving an unsupported ID.
    if not any(screen.endpoint == request.endpoint for screen in LANDSCAPE_SCREENS):
        return ()
    return tuple((screen, href) for screen in LANDSCAPE_SCREENS
                 if screen.endpoint != request.endpoint and (href := screen.url(gateway)))
