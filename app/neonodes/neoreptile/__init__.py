from flask import Blueprint

bp = Blueprint("neoreptile", __name__)

from . import routes  # noqa: E402,F401
