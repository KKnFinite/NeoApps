"""Read-only presentation fingerprints; never used as authorization or write tokens."""
import hashlib
import json

from flask import current_app


def fingerprint(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(",", ":")).encode()).hexdigest()[:24]


def lineup_common(state, client_version=None):
    common = {key: state[key] for key in ("destination_choices", "pull_times")}
    version = fingerprint(common)
    if client_version == version:
        for key in common:
            del state[key]
    return version


def outbound_snapshot(context):
    """Render both existing row layouts once, keyed by canonical mission identity."""
    macros = current_app.jinja_env.get_template("neonodes/neoermac/_outbound_rows.html").module
    rendered = {}
    order = []
    safe = True
    for row in context["rows"]:
        key = f"m{row['mission_id']}" if row.get("mission_id") is not None else f"master:{row['master_id']}"
        if key in rendered:
            safe = False
        row["transport_key"] = key
        order.append(key)
        rendered[key] = {"desktop": macros.desktop(row), "mobile": macros.mobile(row)}
    operation = context.get("operation")
    manifest = {
        "scope": f"outbound-v1:{operation.gateway_id}:{operation.id}" if operation else "outbound-v1:none",
        "rows": {key: fingerprint(value) for key, value in rendered.items()},
    }
    return {"manifest": manifest, "order": order, "rows": rendered, "safe": safe}


def outbound_response(context, snapshot, client_manifest, *, fallback=None):
    # Bound untrusted metadata parsing. Absent/old/invalid clients get the
    # existing full fragment; operation changes and empty layouts also reset.
    previous = None
    if client_manifest and len(client_manifest) <= 16000:
        try:
            previous = json.loads(client_manifest)
        except (ValueError, TypeError):
            pass
    valid = (
        snapshot["safe"] and bool(snapshot["order"])
        and isinstance(previous, dict)
        and previous.get("scope") == snapshot["manifest"]["scope"]
        and isinstance(previous.get("rows"), dict) and bool(previous["rows"])
        and all(isinstance(k, str) and isinstance(v, str) for k, v in previous["rows"].items())
    )
    if valid:
        changed = {key: value for key, value in snapshot["rows"].items()
                   if previous["rows"].get(key) != snapshot["manifest"]["rows"][key]}
        return {"row_delta": {"order": snapshot["order"], "rows": changed}, "row_manifest": snapshot["manifest"]}
    if fallback is not None:
        return fallback
    html = current_app.jinja_env.get_template("neonodes/neoermac/_view_outbound_content.html").render(
        rows=context["rows"], **({"row_html": snapshot["rows"]} if snapshot["safe"] else {}),
    )
    return {"content_html": html, "row_manifest": snapshot["manifest"] if snapshot["safe"] else None}



def prepare_door_delivery(content):
    # The private partition supplies ULD data separately. Strip duplicate
    # copies and prehash each record once, outside the warm request path.
    state = {key: value for key, value in content["state"].items()
             if key not in ("requests", "on_the_way_events", "uld_workspace")}
    workspace = content["workspace"]
    return {"state": state, "workspace": workspace, "delivery": {
        "state": fingerprint([state, workspace["operation_id"]]),
        **{key: [fingerprint(row[2]) for row in workspace[key]]
           for key in ("requests", "on_the_way_events")},
    }}


def door_delivery(content, workspace_doors, viewer_id, scope, lifecycle, prior):
    """Compute a viewer version using only freshly authorized ULD records."""
    workspace = content["workspace"]
    stamp = content["delivery"]
    selected = {
        key: [index for index, (door, owner, _) in enumerate(workspace[key])
              if door in workspace_doors or owner == viewer_id]
        for key in ("requests", "on_the_way_events")
    }
    revision = fingerprint([scope, lifecycle, stamp["state"],
        {key: [stamp[key][index] for index in indices] for key, indices in selected.items()}])
    if revision == prior:
        return revision, None
    visible = {key: [workspace[key][index][2] for index in indices] for key, indices in selected.items()}
    state = {**content["state"], **visible, "uld_workspace": {"operation_id": workspace["operation_id"], **visible}}
    html = state.get("pull_content_html", "")
    if "<!-- neoermac-csrf -->" in html:
        from app.services.csrf import csrf_field
        state["pull_content_html"] = html.replace("<!-- neoermac-csrf -->", str(csrf_field()))
    return revision, {"state": state}
