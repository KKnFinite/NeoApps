from datetime import datetime, timezone

from flask import abort, jsonify, make_response, redirect, render_template, request, url_for
from flask_login import current_user
from sqlalchemy.exc import IntegrityError

from app.auth.decorators import gateway_node_required
from app.extensions import db
from app.models import Gateway, SortDateOperation
from app.services.access_control import get_current_gateway, user_can_access_node
from app.services.gateway_matrix import physical_poll_windows
from app.services.operation_scope import current_operational_sort_operation
from . import bp
from .services import BELLY, Board, digest

access = gateway_node_required("reptile", minimum_role="operator")


def editor(gateway):
    return user_can_access_node(current_user, gateway.code, "reptile", minimum_role="simulator")


@bp.after_request
def private(response):
    response.headers["Cache-Control"] = "private, no-store"
    return response


@bp.get("")
@access
def index():
    return redirect(url_for("neoreptile.sim" if editor(get_current_gateway()) else "neoreptile.mine"))


def context(page, write=False):
    g = get_current_gateway()
    edit = editor(g)
    if page not in ("sim", "mine", "crews", "settings") or (page in ("crews", "settings") and not edit):
        abort(403)
    if write:
        Gateway.query.filter_by(id=g.id).with_for_update().one()
    op = current_operational_sort_operation(g)
    if op and write:
        op = SortDateOperation.query.filter_by(id=op.id).with_for_update().populate_existing().one()
    if op and (op.archived_at_utc or op.gateway_id not in (None, g.id) or op.gateway_code != g.code):
        abort(403)
    windows = physical_poll_windows(g, op.sort_date, op.sort_name) if op and page != "settings" else []
    if request.headers.get("X-Reptile-Live"):
        now = datetime.now(timezone.utc).timestamp() * 1000
        if not any(start <= now < end for start, end in windows):
            abort(409)
    return Board(g, op, current_user, edit, lock=write, page=page), windows


def snapshot(page, html=False):
    board, windows = context(page)
    data = board.payload(page)
    version = digest(data)
    if html:
        return render_template(
            "neonodes/neoreptile/index.html",
            gateway=board.gateway,
            ramp_editor=board.editor,
            data=data,
            version=version,
            poll_windows=windows,
        )
    if request.if_none_match.contains(version):
        return make_response("", 304)
    response = jsonify(data=data, version=version)
    response.set_etag(version)
    return response


@bp.get("/sim")
@access
def sim():
    return snapshot("sim", True)


@bp.get("/mine")
@access
def mine():
    return snapshot("mine", True)


@bp.get("/crews")
@access
def crews():
    return snapshot("crews", True)


@bp.get("/settings")
@access
def settings():
    return snapshot("settings", True)


@bp.get("/state/<page>")
@access
def state(page):
    return snapshot(page)


@bp.post("/state/<page>")
@access
def save(page):
    from .edits import apply, write_state

    body = request.get_json()
    if not isinstance(body, dict):
        abort(400)
    batch = "changes" in body
    changes = body.get("changes", [body.get("change")])
    if not isinstance(changes, list) or not 1 <= len(changes) <= 256:
        abort(400)
    seen = set()
    for change in changes:
        if not isinstance(change, dict):
            abort(400)
        if batch:
            field = change.get("field")
            mission = change.get("mission")
            # Only pair a slot command with its own volume, in that order.
            if field == "slot":
                section = change.get("section")
                if (page != "sim" or len(changes) != 2 or len(seen) != 1
                        or type(mission) is not int or not isinstance(section, str)
                        or (mission, BELLY.get(section)) not in seen):
                    abort(400)
                continue
            if (page not in ("sim", "mine") or type(mission) is not int
                    or field not in ("walk", "rlc", "block_in", "report", "v31", "v34",
                                     "voids", "empties", "front", "rear", "pmt", "omni", "percent31", "percent")
                    or (mission, field) in seen):
                abort(400)
            seen.add((mission, field))
    board, _ = context(page, True)
    data = board.payload(page)
    version = digest(data)
    if body.get("version") != version:
        return jsonify(error="The board changed. Review current values before saving.",
                       data=data, version=version), 409
    try:
        for index, change in enumerate(changes):
            if batch:
                row = next((row for row in data["rows"] if row["id"] == change["mission"]), None)
                if not row:
                    abort(403)
                if page == "sim" and (row["cancel"] or row["complete"] or row.get("out")):
                    raise ValueError("This mission is no longer active.")
            apply(board, page, change, defer_state=batch)
        if batch:
            write_state(board, "node", board.node)
            write_state(board, board.scope, board.local)
        db.session.commit()
    except (ValueError, IntegrityError) as exc:
        db.session.rollback()
        return jsonify(
            index=index,
            error=str(exc) if isinstance(exc, ValueError) else "Assignment changed. Reload the board."
        ), 400
    return snapshot(page)
