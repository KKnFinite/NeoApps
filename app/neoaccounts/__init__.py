"""NeoAccounts navigation and assets. Existing auth endpoints remain stable."""
from flask import Blueprint

bp = Blueprint("neoaccounts", __name__, url_prefix="/neoaccounts",
               template_folder="templates")

from . import navigation  # noqa: E402,F401
