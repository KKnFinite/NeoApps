"""Serialize local edits under the gateway and current operation locks."""
import re
from uuid import uuid4
from datetime import datetime

from flask import abort

from app.extensions import db
from app.models import RampState, RampEdit
from app.services.neorain_overrides import edit_override
from .services import Crew, Slot, Mission, SortDateOperation, TOP, ROLL, BELLY


def require(ok, reason='Invalid or unavailable selection.'):
    if not ok:
        raise ValueError(reason)


def number(v, high=9999):
    require(str(v).isascii() and str(v).isdigit() and len(str(v)) <= 4 and int(v) <= high)
    return int(v)


def time_input(value):
    require(value == '' or re.fullmatch(r'(?:[01][0-9]|2[0-3]):[0-5][0-9]', value), 'Enter a valid HH:MM.')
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
    if key not in ('', 'VOID'):
        require(b.crew.get(key, {}).get('active'))
        crew_id = b.links.get(key)
        if not crew_id:
            p = b.crew[key]
            c = Crew(gateway_id=b.gateway.id, name=(p['first']+' '+p['last']).strip())
            db.session.add(c)
            db.session.flush()
            target = b.local if key.startswith('t') else b.node
            target.setdefault('links', {})[key] = b.links[key] = crew_id = c.id
    slot.crew_id = crew_id
    slot.assigned_at_utc = datetime.utcnow() if crew_id else None
    slot.required = key != 'VOID'
    slot.marked_not_required_at_utc = None if slot.required else datetime.utcnow()
    if section == TOP and m.mission_type == 'departure':
        b.local.setdefault('source', {})[str(m.id)] = 'carry' if inherited else 'manual'


def carry_forward(b, enabled):
    previous = SortDateOperation.query.filter_by(gateway_id=b.gateway.id, gateway_code=b.gateway.code,
        sort_name=b.op.sort_name).filter(SortDateOperation.sort_date < b.op.sort_date).order_by(
        SortDateOperation.sort_date.desc()).first() if enabled else None
    old = {}
    if previous:
        for flight, crew_id in db.session.query(Mission.flight_number, Slot.crew_id).join(
                Slot, Slot.sort_date_mission_id == Mission.id).filter(
                Mission.sort_date_operation_id == previous.id, Mission.master_retirement.is_(None),
                Mission.mission_type == 'departure', Slot.aircraft_section == TOP, Slot.required.is_(True)):
            old[flight] = b.reverse.get(crew_id) if flight not in old else None
    for r in b.rows:
        if r['inbound'] or r['cancel'] or r['out'] or r['complete']:
            continue
        mid = str(r['id'])
        source = b.local.get('source', {}).get(mid)
        if source == 'manual' or (source is None and r['slots'].get(TOP)):
            continue
        key = old.get(r['flight'])
        if enabled and key and key.startswith('p') and b.crew.get(key, {}).get('active'):
            set_slot(b, b.missions[r['id']], TOP, key, True)
        elif not enabled and source == 'carry':
            set_slot(b, b.missions[r['id']], TOP, '', True)
    b.node['carry'] = enabled


def roster_edit(b, key, field, value):
    if field == 'add':
        require(b.op and isinstance(value, list) and len(value)==2 and
                all(isinstance(v, str) and 0 < len(v.strip()) <= 50 for v in value))
        b.local.setdefault('temps', {})['t'+uuid4().hex] = dict(
            first=value[0].strip(), last=value[1].strip(), active=True, temporary=True)
    elif field == 'order':
        require(isinstance(value,list) and all(isinstance(k,str) for k in value)
                and len(value)==len(b.crew) and set(value)==set(b.crew))
        b.node['order'] = [k for k in value if k.startswith('p')]
        b.local['order'] = value
    else:
        require(key in b.crew and key.startswith(('p','t')))
        temp = b.local.get('temps', {}).get(key)
        if field == 'active':
            require(type(value) is bool)
            if temp:
                temp['active'] = value
            else:
                inactive = set(b.node.get('inactive', []))
                (inactive.discard if value else inactive.add)(key)
                b.node['inactive'] = sorted(inactive)
        else:
            require(field == 'nick' and isinstance(value, str) and len(value.strip()) <= 24)
            nick = value.strip()
            names = {**b.node.get('names', {}), **b.local.get('temps', {})}
            require(not nick or not any(k!=key and p.get('nick','').casefold()==nick.casefold()
                        for k,p in names.items()), 'Nickname already in use.')
            if temp:
                temp['nick'] = nick
            else:
                b.node.setdefault('names', {})[key] = {'nick':nick}


def queue(b, key):
    return [str(r['id'])+':'+s for r in sorted(b.rows, key=lambda r:r['at'] or 10**12)
            if not (r['inbound'] or r['cancel'] or r['complete'] or r['out'])
            for s in r['sections'] if s in ROLL and r['slots'].get(s)==key
            and s not in r['fields'].get('done', [])]


def mission_edit(b, page, r, field, section, value):
    m = b.missions[r['id']]
    inbound = r['inbound']
    facts = b.local.setdefault('missions', {}).setdefault(str(m.id), {})
    done = facts.get('done', [])
    if page == 'mine':
        if not b.me or b.me not in r['slots'].values():
            abort(403)
        if field == 'done':
            if r['slots'].get(section) != b.me:
                abort(403)
        elif field not in ('walk','rlc') or r['slots'].get(TOP) != b.me:
            abort(403)
    elif page == 'settings' and field == 'default' and r.get('master'):
        b.node.setdefault('reports', {})[str(r['master'])] = time_input(value)
        return
    elif page != 'sim':
        abort(403)
    require(not r['cancel'], 'Cancelled mission.')
    if field in ('block_in','rlc'):
        require(inbound == (field=='block_in'))
        row, changed = edit_override(m,b.op,'block_in' if inbound else 'ramp_load_complete',
                                      time_input(value),b.user,clear=value=='')
        if changed:
            row.sync_status, row.sync_detail = 'NEO_ONLY', 'Reptile entry'
    elif field in ('walk','report'):
        require(inbound == (field=='walk'))
        facts[field] = time_input(value)
    elif field in ('apu','gpu','hc'):
        require(r['tail'] and type(value) is bool and (inbound or field=='apu'))
        if field=='apu':
            b.node.setdefault('apu', {})[r['tail']] = value
        else:
            b.local.setdefault('tails', {}).setdefault(r['tail'], {})[field] = value
    elif field in ('v31','v34'):
        require(field in [BELLY.get(s) for s in r['sections']] and not r['complete'] and not r.get('out'))
        part = next(s for s in r['sections'] if BELLY.get(s)==field)
        require(part not in done)
        facts[field] = '' if value=='' else number(value)
        if not facts[field] and r['slots'].get(part) not in (None,'VOID'):
            set_slot(b,m,part,'')
    elif field == 'slot':
        require(section in r['sections'] and section not in done and not r.get('out') and not r['complete'])
        require(section not in BELLY or facts.get(BELLY[section]))
        require(not (section=='other' and m.mission_type!='departure'))
        set_slot(b,m,section,value)
    elif field == 'done':
        require(not inbound and section in ROLL and section in r['sections'] and
                r['slots'].get(section) in b.crew and not r['complete'] and not r['out'])
        require(type(value) is bool and (value or page=='mine'))
        facts['done'] = sorted(set(done)|{section} if value else set(done)-{section})
    elif inbound and field in ('voids','empties','front','rear','pmt','omni'):
        if field=='omni':
            require(value in ('','T1','T2','T3'))
        elif field=='pmt':
            require('front_p' in r['sections'] and len(value)<=8)
        elif value!='':
            require(field not in ('front','rear') or 'front_p' in r['sections'])
            value = number(value)
        facts[field] = value
    else:
        abort(403)
    if field in ('slot','v31','v34'):
        token = str(m.id)+':'+(section if field=='slot' else part)
        if field=='slot' or not facts[field]:
            for order in b.local.get('orders', {}).values():
                if token in order:
                    order.remove(token)


def apply(b, page, change):
    field, value = change.get('field'), change.get('value')
    key, section = change.get('key',''), change.get('section','')
    require(all(isinstance(s,str) for s in (field,key,section)))
    require(isinstance(value,(str,bool,list,int)) and len(str(value))<16000)
    if not b.editor and page != 'mine' and field != 'preference':
        abort(403)
    if field=='preference':
        require(key in ('load','unload','format') and type(value) is bool)
        b.prefs[key] = value
        write_state(b,b.pref,b.prefs)
        return
    require(not b.op or not b.op.locked_at_utc, 'Sort locked.')
    if page=='crews':
        roster_edit(b,key,field,value)
    elif page=='settings' and field in ('duration','travel'):
        b.node[field] = number(value,240)
    else:
        require(b.op, 'No current Sort.')
        if page=='sim' and field=='carry':
            require(type(value) is bool)
            carry_forward(b,value)
        elif page=='sim' and field=='order':
            require(key in b.crew and isinstance(value,list) and all(isinstance(v,str) for v in value))
            actual = queue(b,key)
            require(not value or (len(value)==len(actual) and set(value)==set(actual)))
            b.local.setdefault('orders', {})[key] = value
        else:
            r = next((r for r in b.rows if r['id']==change.get('mission')), None)
            require(r, 'Refresh this Sort.')
            require(type(value) is bool if field in ('apu','gpu','hc','done') else isinstance(value,str))
            mission_edit(b,page,r,field,section,value)
    write_state(b,'node',b.node)
    write_state(b,b.scope,b.local)
    db.session.add(RampEdit(gateway_id=b.gateway.id,operation_id=b.op.id if b.op else None,
                            actor=b.user.id,change=change))
