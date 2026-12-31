"""Serialize local edits under the gateway and current operation locks."""

import re
from uuid import uuid4
from datetime import datetime

from flask import abort
from sqlalchemy.orm import joinedload

from app.extensions import db
from app.models import RampState, RampEdit, Crew, SortDateOperation
from app.services.neorain_overrides import edit_override
from .services import Slot, Mission, TOP, ROLL, BELLY


def require(ok, reason="Invalid or unavailable selection."):
    if not ok:
        raise ValueError(reason)


def number(v, high=9999):
    require(str(v).isascii() and str(v).isdigit() and len(str(v)) <= 4 and int(v) <= high)
    return int(v)


def time_input(value):
    require(
        value == "" or re.fullmatch(r"(?:[01][0-9]|2[0-3]):[0-5][0-9]", value), "Enter a valid HH:MM."
    )
    return value


def write_state(board, scope, data):
    record = board.records.get(scope)
    if record:
        if record.data != data:
            record.data = data
    elif data:
        db.session.add(RampState(gateway_id=board.gateway.id, scope=scope, data=data))


def set_slot(b, m, section, key, inherited=False):
    slot = next((s for s in m.crew_assignments if s.aircraft_section == section), None)
    if not slot:
        slot = Slot(sort_date_mission=m, aircraft_section=section)
        db.session.add(slot)
    crew_id = None
    if key not in ("", "VOID"):
        require(b.crew.get(key, {}).get("active"))
        crew_id = b.links.get(key)
        if not crew_id:
            p = b.crew[key]
            c = Crew(gateway_id=b.gateway.id, name=(p["first"] + " " + p["last"]).strip())
            db.session.add(c)
            db.session.flush()
            target = b.local if key.startswith("t") else b.node
            target.setdefault("links", {})[key] = b.links[key] = crew_id = c.id
    if section == TOP and m.mission_type == "departure":
        b.local.setdefault("source", {})[str(m.id)] = "carry" if inherited else "manual"
    if slot.id and slot.crew_id == crew_id and slot.required == (key != "VOID"):
        return
    slot.crew_id = crew_id
    slot.assigned_at_utc = datetime.utcnow() if crew_id else None
    slot.required = key != "VOID"
    slot.marked_not_required_at_utc = None if slot.required else datetime.utcnow()


def carry_forward(b, enabled):
    previous = (
        SortDateOperation.query.filter_by(
            gateway_id=b.gateway.id, gateway_code=b.gateway.code, sort_name=b.op.sort_name
        )
        .filter(SortDateOperation.sort_date < b.op.sort_date)
        .order_by(SortDateOperation.sort_date.desc())
        .first()
        if enabled
        else None
    )
    old = {}
    if previous:
        for flight, crew_id in (
            db.session.query(Mission.flight_number, Slot.crew_id)
            .join(Slot, Slot.sort_date_mission_id == Mission.id)
            .filter(
                Mission.sort_date_operation_id == previous.id,
                Mission.master_retirement.is_(None),
                Mission.mission_type == "departure",
                Slot.aircraft_section == TOP,
                Slot.required.is_(True),
            )
        ):
            old[flight] = b.reverse.get(crew_id) if flight not in old else None
    for r in b.rows:
        if r["inbound"] or r["cancel"] or r["out"] or r["complete"]:
            continue
        mid = str(r["id"])
        source = b.local.get("source", {}).get(mid)
        if source == "manual" or (source is None and r["slots"].get(TOP)):
            continue
        key = old.get(r["flight"])
        if enabled and key and key.startswith("p") and b.crew.get(key, {}).get("active"):
            set_slot(b, b.missions[r["id"]], TOP, key, True)
        elif not enabled and source == "carry":
            set_slot(b, b.missions[r["id"]], TOP, "", True)
    b.node["carry"] = enabled


def inherit_new_departures(op, added=None):
    # Called once from generation or master sync. Never change an existing mission on read.
    from types import SimpleNamespace
    from app.models import Gateway
    from .services import people

    if not op.gateway_id:
        return
    node = db.session.get(RampState, (op.gateway_id, "node"))
    if not node or not node.data.get("carry"):
        return
    db.session.flush()
    scope = "sort:" + str(op.id)
    record = db.session.get(RampState, (op.gateway_id, scope))
    # Generation flushes new missions. Fetch their canonical slots in one batch,
    # even when SQLAlchemy has expired the relationship on every departure.
    query = Mission.query.filter_by(
        sort_date_operation_id=op.id,
        gateway_code=op.gateway_code,
        sort_name=op.sort_name,
        sort_date=op.sort_date,
        mission_type="departure",
        master_retirement=None,
    )
    if added is not None:
        ids = [m.id for m in added if m.mission_type == "departure"]
        if not ids:
            return
        query = query.filter(Mission.id.in_(ids))
    missions = {m.id: m for m in query.options(joinedload(Mission.crew_assignments))}
    if not missions:
        return
    active = {"p" + str(p.id) for p in people(op.sort_name)} - set(node.data.get("inactive", []))
    links = node.data.get("links", {})
    from copy import deepcopy

    b = SimpleNamespace(
        op=op,
        gateway=db.session.get(Gateway, op.gateway_id),
        missions=missions,
        node=dict(node.data),
        local=deepcopy(record.data) if record else {},
        records={scope: record},
        links=links,
        reverse={v: k for k, v in links.items()},
        crew={key: {"active": True} for key in active if key in links},
        rows=[],
    )
    for m in missions.values():
        b.rows.append(
            dict(
                id=m.id,
                inbound=False,
                flight=m.flight_number,
                cancel=m.departure_status == "cancelled",
                complete=bool(m.ramp_load_completed_at_utc),
                out=bool(m.actual_block_out_datetime_utc),
                slots={
                    TOP: any(
                        s.aircraft_section == TOP and (s.crew_id or not s.required)
                        for s in m.crew_assignments
                    )
                },
            )
        )
    carry_forward(b, True)
    write_state(b, scope, b.local)


def roster_edit(b, key, field, value):
    if field == "add":
        require(
            b.op
            and isinstance(value, list)
            and len(value) == 2
            and all(isinstance(v, str) and 0 < len(v.strip()) <= 50 for v in value)
        )
        b.local.setdefault("temps", {})["t" + uuid4().hex] = dict(
            first=value[0].strip(), last=value[1].strip(), active=True, temporary=True
        )
    elif field == "order":
        require(
            isinstance(value, list)
            and all(isinstance(k, str) for k in value)
            and len(value) == len(b.crew)
            and set(value) == set(b.crew)
        )
        b.node["order"] = [k for k in value if k.startswith("p")]
        b.local["order"] = value
    else:
        require(key in b.crew and key.startswith(("p", "t")))
        temp = b.local.get("temps", {}).get(key)
        if field == "active":
            require(type(value) is bool)
            if temp:
                temp["active"] = value
            else:
                inactive = set(b.node.get("inactive", []))
                (inactive.discard if value else inactive.add)(key)
                b.node["inactive"] = sorted(inactive)
        else:
            require(field == "nick" and isinstance(value, str) and len(value.strip()) <= 24)
            nick = value.strip()
            names = {**b.node.get("names", {}), **b.local.get("temps", {})}
            require(
                not nick
                or not any(
                    k != key and p.get("nick", "").casefold() == nick.casefold()
                    for k, p in names.items()
                ),
                "Nickname already in use.",
            )
            if temp:
                temp["nick"] = nick
            else:
                b.node.setdefault("names", {})[key] = {"nick": nick}


def queue(b, key):
    return [
        str(r["id"]) + ":" + s
        for r in sorted(b.rows, key=lambda r: r["at"] or 10**12)
        if not (r["inbound"] or r["cancel"] or r["complete"] or r["out"])
        for s in r["sections"]
        if s in ROLL and r["slots"].get(s) == key and s not in r["fields"].get("done", [])
    ]


def mission_edit(b, page, r, field, section, value):
    m = b.missions[r["id"]]
    inbound = r["inbound"]
    facts = b.local.setdefault("missions", {}).setdefault(str(m.id), {})
    done = facts.get("done", [])
    if page == "mine":
        if not b.me or b.me not in r["slots"].values():
            abort(403)
        if field == "done":
            if r["slots"].get(section) != b.me:
                abort(403)
        elif field not in ("walk", "rlc") or r["slots"].get(TOP) != b.me:
            abort(403)
    elif page != "sim":
        abort(403)
    require(not r["cancel"], "Cancelled mission.")
    if field in ("block_in", "rlc"):
        require(inbound == (field == "block_in") and not r.get("out"))
        row, changed = edit_override(
            m,
            b.op,
            "block_in" if inbound else "ramp_load_complete",
            time_input(value),
            b.user,
            clear=value == "",
        )
        if changed:
            row.sync_status, row.sync_detail = "NEO_ONLY", "Reptile entry"
    elif field in ("walk", "report"):
        require(inbound == (field == "walk") and not r.get("out"))
        if field == "walk":
            require(r["tail"] or not value, "Assign an aircraft before recording WALK.")
            RampState.record_walk(facts, r["tail"], time_input(value))
        else:
            facts[field] = time_input(value)
    elif field in ("apu", "gpu", "hc"):
        require(r["tail"] and type(value) is bool and (inbound or field == "apu"))
        b.local.setdefault("tails", {}).setdefault(r["tail"], {})[field] = value
    elif field in ("v31", "v34"):
        require(
            field in [BELLY.get(s) for s in r["sections"]] and not r["complete"] and not r.get("out")
        )
        part = next(s for s in r["sections"] if BELLY.get(s) == field)
        require(part not in done)
        facts[field] = "" if value == "" else number(value)
        if not facts[field] and r["slots"].get(part) not in (None, "VOID"):
            set_slot(b, m, part, "")
    elif field == "slot":
        require(
            section in r["sections"] and section not in done and not r.get("out") and not r["complete"]
        )
        require(section not in BELLY or facts.get(BELLY[section]))
        if section == "other" and not r["slots"].get(section):
            require(
                any(
                    s in ROLL
                    and (s not in BELLY or facts.get(BELLY[s]))
                    and r["slots"].get(s) != "VOID"
                    and s not in done
                    for s in r["sections"]
                )
            )
        set_slot(b, m, section, value)
    elif field == "done":
        require(
            not inbound
            and section in ROLL
            and section in r["sections"]
            and r["slots"].get(section) in b.crew
            and not r["complete"]
            and not r["out"]
        )
        require(type(value) is bool and value != (section in done))
        if value:
            facts.setdefault("completed_by", {})[section] = b.user.id
        else:
            require(page == "mine" and section in r["undoable"], "Only your own completion can be undone.")
            facts["completed_by"].pop(section)
        facts["done"] = sorted(set(done) | {section} if value else set(done) - {section})
    elif field in ("percent31", "percent"):
        require(inbound and not r["complete"])
        require(field != "percent31" or "belly_31" in r["sections"])
        facts[field] = "" if value == "" else number(value, 100)
    elif inbound and field in ("voids", "empties", "front", "rear", "pmt", "omni"):
        if field == "omni":
            require(value in ("", "T1", "T2", "T3"))
        elif field == "pmt":
            require("front_p" in r["sections"] and len(value) <= 8)
        elif value != "":
            require(field not in ("front", "rear") or "front_p" in r["sections"])
            value = number(value)
        facts[field] = value
    else:
        abort(403)
    if field in ("slot", "v31", "v34"):
        token = str(m.id) + ":" + (section if field == "slot" else part)
        reassigned = field == "slot" and value != r["slots"].get(section, "")
        released = field != "slot" and not facts[field]
        if reassigned or released:
            for order in b.local.get("orders", {}).values():
                if token in order:
                    order.remove(token)


def apply(b, page, change, *, defer_state=False):
    field, value = change.get("field"), change.get("value")
    key, section = change.get("key", ""), change.get("section", "")
    require(all(isinstance(s, str) for s in (field, key, section)))
    require(isinstance(value, (str, bool, list, int)) and len(str(value)) < 16000)
    if not b.editor and page != "mine" and field != "preference":
        abort(403)
    if field == "preference":
        require(key in ("load", "unload", "format") and type(value) is bool)
        b.prefs[key] = value
        write_state(b, b.pref, b.prefs)
        return
    require(not b.op or not b.op.locked_at_utc, "Sort locked.")
    if page == "crews":
        roster_edit(b, key, field, value)
    elif page == "settings" and field == "default":
        require(isinstance(value, str) and key.isdigit() and len(key) < 16 and int(key) in b.masters)
        b.node.setdefault("reports", {})[str(int(key))] = time_input(value)
    elif page == "settings" and field in ("duration", "travel"):
        b.node[field] = number(value, 240)
    else:
        require(b.op, "No current Sort.")
        if page == "sim" and field == "carry":
            require(type(value) is bool)
            carry_forward(b, value)
        elif page == "sim" and field == "order":
            require(key in b.crew and isinstance(value, list) and all(isinstance(v, str) for v in value))
            actual = queue(b, key)
            require(not value or (len(value) == len(actual) and set(value) == set(actual)))
            b.local.setdefault("orders", {})[key] = value
        else:
            require(type(change.get("mission")) is int, "Choose a mission.")
            r = next((r for r in b.rows if r["id"] == change["mission"]), None)
            if not r and page == "mine":
                abort(403)
            require(r, "Refresh this Sort.")
            require(
                type(value) is bool if field in ("apu", "gpu", "hc", "done") else isinstance(value, str)
            )
            mission_edit(b, page, r, field, section, value)
    if not defer_state:
        write_state(b, "node", b.node)
        write_state(b, b.scope, b.local)
    db.session.add(
        RampEdit(
            gateway_id=b.gateway.id,
            operation_id=b.op.id if b.op else None,
            actor=b.user.id,
            change=change,
        )
    )
