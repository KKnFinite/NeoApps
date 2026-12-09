"""Twice-per-Sort private KRFD evidence on the existing delivery heartbeat.

No scripts, training libraries, scientific arrays or new worker.
FrostHistoryTask is a receipt/index, not a second operational activity database.
"""
import base64
import gzip
import hashlib
import gc
import json
import re
import zlib
from datetime import datetime, timedelta, timezone
from urllib.request import Request, urlopen

from flask import current_app, g, has_app_context
from sqlalchemy import func
from app.extensions import db
from app.models import FrostHistoryTask as Task, Gateway
from app.services import frost_history as jobs, frost_vault as vault
from app.services import frost_forecast as clock, frost_forecast_native as native
from app.services import frost_research, frost_model as model, frost_analysis as analysis, frost_atmosphere
from app.services.memory_diagnostics import memory_diagnostics, observe_process_memory
from app.services import frost_resources as priority
from app.services.frost_schedule import Schedule, cycle_identity, hourly_targets
from app.services import krfd_observations

VERSION='frost-auto-v1'
MAX_SNAPSHOT=1024*1024
MAX_STAGED=256*1024
UTC=timezone.utc


def now():return datetime.now(UTC)
def naive(at):return at.astimezone(UTC).replace(tzinfo=None)
def stamp(at):return at.astimezone(UTC).isoformat()
def slot(at):return at.astimezone(UTC).replace(minute=0,second=0,microsecond=0)
def identity(at):return cycle_identity(at)


def enabled(gateway):
    return (current_app.config["FROST_PROCESSING_ENABLED"] and gateway.is_active
            and gateway.code.upper()=='RFD' and current_app.config.get('FROST_AUTO_COLLECTION',True) is True)


def control(gateway_id):return jobs.task(gateway_id,'auto_control','collector',VERSION)


def pack(payload):
    raw=vault.canonical(payload)
    if len(raw)>MAX_SNAPSHOT:raise ValueError('Current forecast evidence exceeds the bounded capture limit.')
    encoded=base64.b64encode(gzip.compress(raw,mtime=0)).decode()
    if len(encoded)>MAX_STAGED:raise ValueError('Forecast staging exceeds the bounded compressed limit.')
    return encoded


def unpack(value):
    if not isinstance(value,str) or len(value)>MAX_STAGED:raise ValueError('Invalid bounded forecast staging.')
    decoder=zlib.decompressobj(31);raw=decoder.decompress(base64.b64decode(value,validate=True),MAX_SNAPSHOT+1)
    if len(raw)>MAX_SNAPSHOT or not decoder.eof or decoder.unused_data:raise ValueError('Malformed forecast staging.')
    return json.loads(raw,parse_constant=lambda _: (_ for _ in ()).throw(ValueError('Nonfinite forecast evidence.')))


def fetch(url, maximum):
    """Research transfers yield to operational traffic."""
    priority.checkpoint()
    return fetch_weather_source(url, maximum)


def fetch_weather_source(url, maximum):
    """One bounded request with original bytes and receipt."""
    allowed=(url==krfd_observations.METAR_URL or
        url=='https://api.weather.gov/points/42.1915,-89.0876' or
        re.fullmatch(r'https://api.weather.gov/gridpoints/LOT/\d+,\d+',url))
    if not allowed:raise ValueError('Unverified current-weather source URL.')
    request=Request(url,headers={'User-Agent':'NeoApps FROST KRFD research (neoapps.onrender.com)',
        'Accept':'application/geo+json,application/json'})
    with urlopen(request,timeout=10) as response:
        if response.geturl()!=url:raise ValueError('Unexpected weather-source redirect.')
        raw=response.read(maximum+1)
    if len(raw)>maximum:raise ValueError('Current weather response exceeds its size budget.')
    return raw,dict(url=url,retrieved_at_utc=stamp(now()),sha256=vault.digest(raw),bytes=len(raw))


@memory_diagnostics('frost_weather_acquisition')
def acquire():
    from app.services.frost_inference import normalize_metars
    from app.services.frost_weather import STATION
    # HRRR has the strictest admission requirement. Do not download other
    # weather or construct an SDK client for an attempt that cannot start it.
    if has_app_context() and current_app.config.get('FROST_AUTO_HRRR',True) and getattr(g,'frost_capture_gateway',None):
        from app.services import frost_hrrr_point as hrrr
        priority.checkpoint()
        if not hrrr.memory_available():priority.reclaim_memory()
        if not hrrr.memory_available():
            budget=jobs.memory_budget()
            raise priority.Deferred('HRRR deferred: hard memory guard plus 32 MiB transfer reserve.',
                details=dict(resource='memory',usage_bytes=budget['usage'],limit_bytes=budget['limit']))
    sources=[]
    def get(url,maximum):
        priority.checkpoint()
        raw,receipt=fetch(url,maximum)
        sources.append(dict(receipt,raw_base64=base64.b64encode(raw).decode()))
        return json.loads(raw),receipt
    cycle = getattr(g, 'frost_capture_cycle', None) if has_app_context() else None
    observations=[];errors=[]
    try:
        if krfd_observations.enabled():
            raw, receipt = krfd_observations.source(now())
            sources.append(dict(receipt, raw_base64=base64.b64encode(raw).decode()))
            metars = json.loads(raw)
        else:
            metars,receipt=get(krfd_observations.METAR_URL,krfd_observations.MAX_BYTES)
        observations=normalize_metars(metars)
        for row in observations:row['received_at_utc']=receipt['retrieved_at_utc']
    except priority.Deferred:
        raise
    except (ValueError, TypeError, AttributeError, KeyError, OSError) as error:
        if cycle is None:
            raise
        errors.append('KRFD observations unavailable: '+type(error).__name__)
    projected=[];additional=[];grid=None;cutoff=None
    try:
        points,_=get('https://api.weather.gov/points/42.1915,-89.0876',64*1024)
        x,y=points['geometry']['coordinates']
        if abs(x-STATION['longitude'])>.0001 or abs(y-STATION['latitude'])>.0001:raise ValueError('NWS location is not KRFD.')
        grid,_=get(points['properties']['forecastGridData'],512*1024)
        cutoff=now()
        # Score against the final capture cutoff once HRRR has returned.
    except priority.Deferred:
        raise
    except Exception as error:
        errors.append('NWS forecast unavailable: '+type(error).__name__)
    if cutoff is None:cutoff=now()
    native_point=None;native_forecasts=[];native_error='Lightweight HRRR capture disabled.';resources={}
    if has_app_context() and current_app.config.get('FROST_AUTO_HRRR',True) and getattr(g,'frost_capture_gateway',None):
        from app.services import frost_hrrr_point as hrrr
        reclaimed=False
        retained={}
        def guarded():
            nonlocal reclaimed
            priority.checkpoint()
            if not hrrr.memory_available() and not reclaimed:
                priority.reclaim_memory();reclaimed=True  # One reclamation, never relax admission.
            budget=jobs.memory_budget()
            if budget['usage'] is not None:
                resources['container_sample_peak_bytes']=max(resources.get('container_sample_peak_bytes',0),budget['usage'])
                resources['container_limit_bytes']=budget['limit']
            if not hrrr.memory_available():
                raise priority.Deferred('HRRR deferred: hard memory guard plus 32 MiB transfer reserve.',
                    details=dict(resource='memory',usage_bytes=budget['usage'],limit_bytes=budget['limit']))
            return True
        def retain(raw,receipt):
            if receipt['method']=='HEAD':return receipt
            guarded()
            if receipt['sha256'] in retained:
                resources['reused_source_objects']=resources.get('reused_source_objects',0)+1
                return dict(receipt,source_key=retained[receipt['sha256']])
            evidence=dict(schema=hrrr.VERSION,sha256=receipt['sha256'],raw_base64=base64.b64encode(raw).decode())
            # Content-addressed originals remain independently durable. The
            # cycle snapshot holds compact references, never all tile bodies.
            key=vault.put_json('weather',g.frost_capture_gateway,
                'hrrr-source-'+receipt['sha256'],evidence)
            retained[receipt['sha256']]=key
            resources['archived_source_objects']=len(retained)
            return dict(receipt,source_key=key)
        try:
            with vault.transport_scope():
                client=hrrr.Source(now,retain,guarded)
                native_point,native_forecasts=hrrr.collect(client,cutoff)
                resources.update(requests=client.calls,downloaded_bytes=client.bytes)
            native_error=None
        except priority.Deferred:
            raise
        except Exception as error:
            detail=str(error)[:180] if isinstance(error,(ValueError,RuntimeError,TimeoutError)) else type(error).__name__
            native_error='Lightweight HRRR unavailable: '+detail
            errors.append(native_error)
        cutoff=now()
    recent=analysis.features(stamp(cutoff),observations)
    if not recent['matched']:
        if cycle is None:
            raise ValueError('KRFD observations are missing/stale.')
        errors.append('KRFD observations are missing/stale at capture.')
    if grid is not None:
        try:
            project=clock.nws_grid_projector(grid,cutoff=cutoff)
            model_targets={cutoff+timedelta(hours=h):h for h in native.HORIZONS}
            projected=[dict(hours=h,**project(target)) for target,h in model_targets.items()]
            if cycle:
                additional=[project(target) for target in hourly_targets(cutoff,cycle.sort_end)
                            if target not in model_targets]
        except (ValueError, KeyError, TypeError, OverflowError) as error:
            errors.append('NWS forecast unavailable: '+type(error).__name__)
    return dict(station=STATION,cutoff_at_utc=stamp(cutoff),observations=observations,
        sources=sources,nws_forecasts=projected,nws_hourly=additional,native_forecasts=native_forecasts,native_point=native_point,errors=errors,
        native_unavailable=native_error,native_resources=resources)


def frozen_models():return frost_research.prospective_summary()['models']


def register_research(gateway_id,actor_id,raw):
    """Exact pinned JSON only; never enters FrostModelArtifact/approval registry."""
    if not jobs.memory_allows_work():raise RuntimeError('Research upload deferred for memory safety. Keep the selected file.')
    if not raw or len(raw)>model.MAX_BYTES:raise ValueError('Research JSON exceeds the 256 KiB limit.')
    digest=vault.digest(raw);expected=next((r for r in frozen_models() if r['sha256']==digest),None)
    if expected is None:raise ValueError('Artifact is not one of the eight exact frozen Phase 12 model files.')
    artifact=json.loads(raw,parse_constant=lambda _: (_ for _ in ()).throw(ValueError('Nonfinite research model.')))
    if (artifact['contract']!=native.contract(expected['hours']) or artifact['model_version']!=expected['model_version'] or
        artifact['schema']!='frost-native-experimental-candidate-v2' or artifact['policy']!='frost-native-exploratory-v2' or
        artifact['target']!=native.TARGET or any(artifact.get(k) is not False for k in
            ('approved','operationally_validated','physical_frost_probability','registry_compatible'))):
        raise ValueError('Research artifact contract mismatch.')
    for check in artifact['parity_checks']:
        if abs(model.score_vector(artifact,check['features'],len(native.FEATURES))-check['score'])>1e-9:raise ValueError('Research numerical self-test failed.')
    existing=Task.query.filter_by(gateway_id=gateway_id,kind='research_model',identity=f"h{expected['hours']}-{expected['kind']}",version=expected['model_version']).one_or_none()
    if existing:
        if existing.input_hash!=digest:raise ValueError('Immutable research identity conflict.')
        return existing,False
    with vault.transport_scope():
        key=vault.put_json('models',gateway_id,'research-'+expected['model_version'],artifact)
        manifest=vault.put_json('manifests',gateway_id,'research-'+digest,dict(schema=VERSION,model=expected,
            imported_by=actor_id,imported_at_utc=stamp(now()),approved=False,operationally_validated=False))
    row=Task(gateway_id=gateway_id,kind='research_model',identity=f"h{expected['hours']}-{expected['kind']}",
        version=expected['model_version'],input_hash=digest,source_key=key,result_key=manifest,status='ready',
        summary=dict(model=expected,imported_by=actor_id,imported_at_utc=stamp(now()),approved=False))
    db.session.add(row);db.session.flush()
    return row,True


@memory_diagnostics('frost_frozen_scoring')
def predictions(gateway_id,source):
    cutoff=clock.instant(source['cutoff_at_utc']);result=[];vectors={}
    history_complete=not analysis.features(stamp(cutoff),source['observations'])['incomplete_window']
    # Detach compact keys and release the read transaction before private I/O.
    registered=dict(db.session.query(Task.version,Task.source_key).filter_by(
        gateway_id=gateway_id,kind='research_model',status='ready').all())
    db.session.rollback()
    for entry in frozen_models():
        priority.checkpoint()
        h=entry['hours'];target=cutoff+timedelta(hours=h)
        value=dict(model_version=entry['model_version'],model_sha256=entry['sha256'],hours=h,threshold=.5,
            target=native.TARGET,target_at_utc=stamp(target),state='UNAVAILABLE',score=None,classification=None,
            physical_frost_probability=False)
        if not source.get('native_forecasts'):
            value['reason']=source.get('native_unavailable','Compatible native forecast evidence unavailable.')
        else:
            key=registered.get(entry['model_version'])
            if key is None:value['reason']='Exact frozen research artifact has not been privately registered.'
            elif not jobs.memory_allows_work():raise priority.Deferred('Research scoring deferred for memory safety.')
            else:
                try:
                    if h not in vectors:
                        vectors[h]=native.build(source['observations'],[s for s in source['native_forecasts'] if clock.instant(s['valid_at_utc'])<=target],
                            cutoff=stamp(cutoff),target=stamp(target),lead_hours=h)
                    vector=vectors[h]
                except (ValueError,KeyError,TypeError):
                    value['reason']='Native forecast contract rejected: unavailable, incomplete or future input evidence.'
                    result.append(value);continue
                if not vector['core_available'] or not history_complete:
                    value['reason']='Missing/stale core inputs or incomplete preceding observation window.'
                else:
                    artifact=vault.read_json(key,gateway_id,max_bytes=model.MAX_BYTES)
                    if vault.digest(vault.canonical(artifact))!=entry['sha256']:raise ValueError('Research model hash mismatch.')
                    priority.checkpoint()
                    if not jobs.memory_allows_work():raise priority.Deferred('Research scoring deferred for memory safety.')
                    score=model.score_vector(artifact,vector['features'],len(native.FEATURES))
                    value.update(state='SCORED',score=score,classification=score>=.5,vector=vector)
        result.append(value)
    return result


def missed_gap_identity(prior, current):
    """Stable 32-character receipt key; full UTC endpoints remain in summary."""
    pair = identity(prior) + '|' + identity(current)
    return 'gap-' + hashlib.sha256(pair.encode('ascii')).hexdigest()[:28]


def record_gap(ctrl,current,schedule):
    previous=(ctrl.summary or {}).get('last_slot')
    if previous:
        prior=clock.instant(previous);missed=schedule.missed(prior,current)
        if missed>0:
            gap=jobs.task(ctrl.gateway_id,'auto_gap',missed_gap_identity(prior,current),VERSION)
            gap.status='missed';gap.summary=dict(from_utc=stamp(prior),to_utc=stamp(current),intervals=missed,
                schedule='sort-opening-midpoint-v1',
                reason='No heartbeat capture during service downtime/suspension; never reconstruct pre-event predictions.')
    ctrl.summary=dict(ctrl.summary or {},last_slot=stamp(current),
        started_at_utc=(ctrl.summary or {}).get('started_at_utc') or stamp(current))
    db.session.commit()


@memory_diagnostics('frost_auto_capture')
@priority.cooperative_capture
@vault.capture_transport
def tick(gateway_id):
    """One small slot/delivery per heartbeat, serialized across real processes."""
    if not current_app.config["FROST_PROCESSING_ENABLED"]:
        return 0
    gateway=db.session.get(Gateway,gateway_id)
    if not gateway or not enabled(gateway):return 0
    at=now();schedule=Schedule.load(gateway);cycle=None;current=None
    row=Task.query.filter_by(gateway_id=gateway_id,kind='auto_capture',version=VERSION).filter(
        Task.status.in_(('staged','archive_retry')),Task.retry_at<=naive(at)).order_by(Task.identity).first()
    # Committed evidence may be delivered after hours; new acquisition may not.
    if row is None:
        for candidate in schedule.capture_cycles(at):
            hint=Task.query.with_entities(Task.status,Task.retry_at).filter_by(gateway_id=gateway_id,
                kind='auto_capture',identity=identity(candidate.start),version=VERSION).one_or_none()
            if hint and (hint.status in ('ready','failed','missed') or hint.retry_at>naive(at)):continue
            cycle=candidate;current=cycle.start;break
        if cycle is None:db.session.rollback();return 0
    # Hints never own work: canonical slot/lease checks are repeated below.
    ctrl=control(gateway_id);db.session.commit()
    batch=jobs.task(gateway_id,'worker','memory-budget','frost-worker-v1');batch_id=batch.id
    token=jobs.claim(batch,at=naive(now()))
    if not token:return 0
    try:
        ctrl=Task.query.filter_by(id=ctrl.id).with_for_update().one()
        if cycle is not None:record_gap(ctrl,current,schedule)
        Task.query.filter(Task.gateway_id==gateway_id,Task.kind=='auto_capture',Task.version==VERSION,
            *expired_capture_conditions(now())).update(dict(status='missed',lease_token=None,
                last_error='Slot expired without a committed capture; no historical reconstruction.'),synchronize_session=False)
        # Retry already committed evidence first. Never reacquire/backdate it.
        row=Task.query.filter_by(gateway_id=gateway_id,kind='auto_capture',version=VERSION).filter(
            Task.status.in_(('staged','archive_retry')),Task.retry_at<=naive(now())).order_by(Task.identity).first()
        if row is None:
            if cycle is None or not cycle.start<=now()<cycle.deadline:db.session.rollback();return 0
            row=jobs.task(gateway_id,'auto_capture',identity(current),VERSION)
            if row.status not in ('ready','failed','missed') and not (row.summary or {}).get('staged'):
                row.summary=dict(row.summary or {},schedule='sort-opening-midpoint-v1',
                    capture_deadline_at_utc=stamp(cycle.deadline))
        db.session.commit()
        if row.status in ('ready','failed','missed') or row.retry_at>naive(now()):db.session.rollback();return 0
        if not (row.summary or {}).get('staged'):
            priority.limit_to_window(lambda:cycle.start<=now()<cycle.deadline)
        db.session.rollback()  # No read transaction while yielding to foreground work.
        try:
            priority.checkpoint();resource_reason=None
        except priority.Deferred as exc:
            resource_reason=str(exc)
        if not resource_reason and not jobs.memory_allows_work():
            # Pools are closed by their owners; reclaim unreachable cyclic
            # graphs before deciding whether this due slot must suspend. The
            # exact same container threshold/headroom check still decides.
            priority.reclaim_memory()
        if resource_reason or not jobs.memory_allows_work():
            why=resource_reason or '75% / 128 MiB headroom protection'
            ctrl.summary=dict(ctrl.summary or {},last_attempt_utc=stamp(now()),resource_suspended_at_utc=stamp(now()),resource_reason=why)
            row.summary=dict(row.summary or {},resource_deferrals=(row.summary or {}).get('resource_deferrals',0)+1,last_resource_reason=why)
            row.retry_at=naive(now()+timedelta(minutes=1 if resource_reason else 5));row.last_error='Capture deferred: '+why
            db.session.commit();return 0
        queued=Task.query.filter_by(gateway_id=gateway_id,kind='auto_capture',version=VERSION).filter(Task.status.in_(('staged','archive_retry'))).count()
        if queued>=2 and row.status not in ('staged','archive_retry'):
            row.status='missed';row.last_error='Two durable staging slots await private storage; no unbounded backlog collected.'
            db.session.commit();return 0
        identifier=row.id;lease=jobs.claim(row,at=naive(now()))
        if not lease:return 0
        ctrl=db.session.get(Task,ctrl.id);ctrl.summary=dict(ctrl.summary or {},last_attempt_utc=stamp(now()),resource_suspended_at_utc=None,resource_reason=None)
        db.session.commit()
        try:
            row=db.session.get(Task,identifier)
            if not (row.summary or {}).get('staged'):
                if row.identity!=identity(current):raise ValueError('Old slot has no committed evidence; never manufacture a historical capture.')
                # Request-local gateway context, not mutable application config.
                g.frost_capture_gateway=gateway_id
                g.frost_capture_cycle=cycle
                db.session.rollback()  # No read transaction spanning weather acquisition.
                try:
                    # Reclaim closed SDK cycles before HRRR's stricter reserve
                    # admission; the exact memory thresholds remain unchanged.
                    priority.reclaim_memory()
                    with vault.transport_scope():
                        source=acquire()
                        if not cycle.start<=now()<cycle.deadline:
                            raise ValueError('Capture window expired; no historical prediction is permitted.')
                        scores=predictions(gateway_id,source)
                        atmosphere=frost_atmosphere.for_capture(source,scores)
                        atmosphere['hourly']=frost_atmosphere.hourly_for_sort(source,cycle)
                        if not cycle.start<=now()<cycle.deadline:
                            raise ValueError('Scoring window expired; no historical prediction is permitted.')
                        source.setdefault('native_resources',{}).update(priority.wait_metrics())
                finally:
                    g.pop('frost_capture_cycle',None)
                    # Preserve one owned client through staging/delivery; the
                    # outer capture scope closes and reclaims it on every exit.
                    gc.collect()
                payload=dict(schema_version=VERSION,gateway_id=gateway_id,slot_utc=stamp(current),
                    station=source['station'],captured_at_utc=stamp(now()),committed_at_utc=None,
                    source=source,predictions=scores,atmosphere=atmosphere,baseline=frost_research.prospective_summary()['baseline'],
                    approved=False,operationally_validated=False,physical_frost_probability=False)
                locked=Task.query.filter_by(id=identifier).with_for_update().one()
                if locked.lease_token!=lease:db.session.rollback();return 0
                locked.summary=dict(schedule='sort-opening-midpoint-v1',capture_deadline_at_utc=stamp(cycle.deadline),
                    resource_deferrals=(locked.summary or {}).get('resource_deferrals',0),
                    last_resource_reason=(locked.summary or {}).get('last_resource_reason'),
                    staged=pack(payload),captured_at_utc=payload['captured_at_utc'],
                    committed_at_utc=payload['committed_at_utc'],cutoff_at_utc=source['cutoff_at_utc'],
                    source_errors=source.get('errors',[]),nws_horizons=len(source.get('nws_forecasts',[])),
                    native_resources=source.get('native_resources',{}),
                    scored_hours=sorted({p['hours'] for p in scores if p['state']=='SCORED'}),scored=sum(p['state']=='SCORED' for p in scores),
                    unavailable=sum(p['state']!='SCORED' for p in scores),models=len(scores))
                locked.input_hash=vault.digest(vault.canonical(payload));locked.status='staged';db.session.commit()
                del source,scores,payload,locked  # Do not retain a duplicate decoded snapshot during delivery.
            row=db.session.get(Task,identifier);payload=unpack(row.summary['staged'])
            if vault.digest(vault.canonical(payload))!=row.input_hash:raise ValueError('Committed capture checksum mismatch.')
            if payload['committed_at_utc'] is None:
                # The evidence is already committed. Receipt time is AFTER that
                # commit, conservatively later on restart, never before it.
                payload['committed_at_utc']=stamp(now())
                locked=Task.query.filter_by(id=identifier).with_for_update().one()
                if locked.lease_token!=lease:db.session.rollback();return 0
                locked.summary=dict(locked.summary,staged=pack(payload),committed_at_utc=payload['committed_at_utc'])
                locked.input_hash=vault.digest(vault.canonical(payload));db.session.commit()
                row=db.session.get(Task,identifier)
            delivery_reason=priority.reason()
            if delivery_reason or not jobs.memory_allows_work():
                ctrl=db.session.get(Task,ctrl.id)
                ctrl.summary=dict(ctrl.summary or {},resource_suspended_at_utc=stamp(now()),resource_reason=delivery_reason or '75% / 128 MiB headroom protection')
                db.session.commit()
                if delivery_reason:raise priority.Deferred(delivery_reason)
                raise RuntimeError('Private delivery deferred for memory safety; committed evidence retained.')
            with vault.transport_scope(),observe_process_memory('frost_snapshot_archive'):
                capture_identity,digest=row.identity,row.input_hash
                summary={k:v for k,v in row.summary.items() if k!='staged'}
                from app.services.frost_ducc import display_summary
                summary['prediction_display']=display_summary(payload)
                db.session.rollback()
                key=vault.put_json('weather',gateway_id,'auto-'+capture_identity,payload)
                if vault.digest(vault.canonical(vault.read_json(key,gateway_id,max_bytes=MAX_SNAPSHOT)))!=digest:raise ValueError('Capture read-back checksum mismatch.')
            summary['archive_verified_at_utc']=stamp(now())
            if not jobs.finish(identifier,lease,status='ready',source_key=key,result_key=key,summary=summary):return 0
            ctrl=db.session.get(Task,ctrl.id);ctrl.summary=dict(ctrl.summary or {},last_success_utc=payload['captured_at_utc'],last_archive_utc=stamp(now()),
                source_errors=payload['source'].get('errors',[]),nws_horizons=len(payload['source'].get('nws_forecasts',[])),
                last_scored_utc=payload['captured_at_utc'] if any(p['state']=='SCORED' for p in payload['predictions']) else (ctrl.summary or {}).get('last_scored_utc'),
                last_fully_scored_utc=payload['captured_at_utc'] if len(payload['predictions'])==8 and all(p['state']=='SCORED' for p in payload['predictions']) else (ctrl.summary or {}).get('last_fully_scored_utc'),
                native_horizons=sorted({p['hours'] for p in payload['predictions'] if p['state']=='SCORED'}))
            db.session.commit()
            current_app.logger.info('FROST autonomous capture verified slot=%s gateway=%s sha256=%s',row.identity,gateway_id,row.input_hash)
            return 1
        except Exception as error:
            db.session.rollback();row=Task.query.filter_by(id=identifier).with_for_update().one()
            if row.lease_token==lease:
                staged=bool((row.summary or {}).get('staged'))
                contention=isinstance(error,priority.Deferred)
                if contention:
                    row.attempts=max(0,row.attempts-1)
                    row.summary=dict(row.summary or {},resource_deferrals=(row.summary or {}).get('resource_deferrals',0)+1,
                        last_resource_reason=str(error),last_resource_details=error.details)
                row.status='archive_retry' if staged else 'failed' if row.attempts>=3 else 'retry'
                row.retry_at=naive(now()+timedelta(seconds=60 if contention else min(3600,60*2**min(row.attempts,6))))
                row.lease_token=None;row.last_error=str(error) if contention else type(error).__name__+': acquisition/archive deferred; no success claimed.'
                row.updated_at=naive(now());db.session.commit()
            current_app.logger.warning('FROST autonomous capture deferred slot=%s error=%s',row.identity,type(error).__name__)
            return 0
    finally:
        jobs.finish(batch_id,token,status='ready',retry_at=naive(now()))


def status(gateway_id):
    from sqlalchemy import case, and_
    gateway=db.session.get(Gateway,gateway_id);is_enabled=bool(gateway and enabled(gateway))
    ctrl=Task.query.filter_by(gateway_id=gateway_id,kind='auto_control',identity='collector',version=VERSION).one_or_none()
    summary=ctrl.summary if ctrl else {}
    state=case((and_(*expired_capture_conditions(now())),'missed'),else_=Task.status)
    counts=dict(db.session.query(state,func.count(Task.id)).filter(Task.gateway_id==gateway_id,
        Task.kind=='auto_capture',Task.version==VERSION).group_by(state).all())
    totals=db.session.query(func.coalesce(func.sum(Task.summary['scored'].as_integer()),0),
        func.coalesce(func.sum(Task.summary['unavailable'].as_integer()),0)).filter(Task.gateway_id==gateway_id,
        Task.kind=='auto_capture',Task.version==VERSION,Task.status=='ready').one()
    missed_gaps=db.session.query(func.coalesce(func.sum(Task.summary['intervals'].as_integer()),0)).filter(
        Task.gateway_id==gateway_id,Task.kind=='auto_gap',Task.version==VERSION).scalar()
    recent=recent_captures(gateway_id)
    schedule=Schedule.load(gateway);scheduled=bool(is_enabled and schedule.eligible(now()))
    cycle=schedule.current_cycle(now())
    current_capture=next((r for r in recent if cycle and r['slot']==identity(cycle.start)),None)
    next_capture=schedule.next_capture(now()) if is_enabled else None
    resource_reason=(current_capture['error'] if current_capture and not current_capture['in_progress'] and
        current_capture['state'] in ('pending','retry','archive_retry') else None) or summary.get('resource_reason')
    last=summary.get('last_archive_utc');active=bool(scheduled and current_capture and current_capture['captured_at'] and not resource_reason)
    prediction_state=current_capture['prediction_state'] if current_capture else 'NOT YET SCORED'
    weather_state=current_capture['weather_state'] if current_capture else 'NOT CAPTURED'
    archive_state=current_capture['archive_state'] if current_capture else 'NOT ARCHIVED'
    if not is_enabled:state='AUTOMATIC COLLECTION DISABLED'
    elif not scheduled:state='SCHEDULED — OUTSIDE CONFIGURED SORT HOURS'
    else:state=f'WEATHER {weather_state} · PREDICTIONS {prediction_state} · ARCHIVE {archive_state}'
    matched_captures=db.session.query(func.count(func.distinct(Task.summary['capture_id'].as_integer()))).filter(
        Task.gateway_id==gateway_id,Task.kind=='auto_match',Task.version==VERSION,Task.status=='active').scalar()
    outcome_query=Task.query.filter_by(gateway_id=gateway_id,kind='xchange_outcome',version=VERSION)
    current_rows={r['slot']:r for r in recent}
    cycles=schedule.sort_cycles(now()) if is_enabled else ()
    coverage=dict(expected=len(cycles),due=sum(c.start<=now() for c in cycles),
        captured=sum(bool(current_rows.get(identity(c.start),{}).get('captured_at')) for c in cycles),
        fully_scored=sum(current_rows.get(identity(c.start),{}).get('scored')==8 for c in cycles),
        missed=sum(c.deadline<=now() and (identity(c.start) not in current_rows or current_rows[identity(c.start)]['state']=='missed') for c in cycles))
    return dict(enabled=is_enabled,active=active,state=state,cycle_coverage=coverage,
        weather_state=weather_state,prediction_state=prediction_state,archive_state=archive_state,
        prediction_ready=bool(current_capture and current_capture['captured_at'] and current_capture['scored']==current_capture['models']),
        last_fully_scored=summary.get('last_fully_scored_utc') or next((r['captured_at'] for r in recent if r['scored']==r['models']),None),
        last_attempt=summary.get('last_attempt_utc'),last_success=summary.get('last_success_utc'),last_archive=last,last_scored=summary.get('last_scored_utc'),
        next_capture=stamp(next_capture) if next_capture else None,archived=counts.get('ready',0),failed=counts.get('failed',0),
        missed=int(missed_gaps or 0)+counts.get('missed',0),
        pending=sum(n for key,n in counts.items() if key not in ('ready','failed','missed')),
        scored=int(totals[0]),unavailable=int(totals[1]),resource_suspended=bool(resource_reason),
        resource_reason=resource_reason,recent=recent,
        source_quality='; '.join(summary.get('source_errors',[])) or f"Latest capture: {summary.get('nws_horizons',0)} issued NWS target horizons retained",
        xchange_matches=outcome_query.filter_by(status='matched').count(),
        awaiting_outcomes=max(0,counts.get('ready',0)-int(matched_captures or 0)),
        outcome_records=outcome_query.count(),research_models=Task.query.filter_by(gateway_id=gateway_id,kind='research_model',status='ready').count(),
        source_limit='METAR/SPECI + issued NWS grid evidence; bounded HRRR KRFD chunks when verified and memory-safe. Exact frozen-model registration and complete native inputs are required for research scoring.',
        limitation='No Xchange record means UNKNOWN. Matched RecordIDs are not independent physical-frost observations; substantial evaluation stays LOCAL.')


def recent_captures(gateway_id):
    """24 compact index entries only; never fetch private weather on page load."""
    rows=Task.query.filter_by(gateway_id=gateway_id,kind='auto_capture',version=VERSION).order_by(Task.identity.desc()).limit(24).all()
    identifiers=[r.id for r in rows]
    matches=dict(db.session.query(Task.summary['capture_id'].as_integer(),func.count(Task.id)).filter(
        Task.gateway_id==gateway_id,Task.kind=='auto_match',Task.version==VERSION,Task.status=='active',
        Task.summary['capture_id'].as_integer().in_(identifiers)).group_by(Task.summary['capture_id'].as_integer()).all()) if identifiers else {}
    return [dict(id=r.id,slot=r.identity,state=capture_state(r),scored=(r.summary or {}).get('scored',0),
        **capture_states(r),
        unavailable=(r.summary or {}).get('unavailable',0),verified=(r.summary or {}).get('archive_verified_at_utc'),
        deferrals=(r.summary or {}).get('resource_deferrals',0),error=r.last_error,
        resource_details=(r.summary or {}).get('last_resource_details'),
        quality=(r.summary or {}).get('source_errors',[]),matches=matches.get(r.id,0)) for r in rows]


def expired_capture_conditions(at):
    """Uncommitted old slots cannot acquire weather, even outside Sort hours.

    This read-only projection never expires a live lease or committed archive
    retry. The next eligible worker retains the existing durable bookkeeping.
    """
    from sqlalchemy import or_
    deadline=Task.summary['capture_deadline_at_utc'].as_string()
    return (Task.status.in_(('pending','retry')),or_(deadline<=stamp(at),
        deadline.is_(None) & (Task.identity<identity(slot(at)))),
        Task.summary['captured_at_utc'].as_string().is_(None),
        Task.summary['staged'].as_string().is_(None),
        or_(Task.lease_token.is_(None),Task.retry_at<=naive(at)))


def capture_state(row):
    summary=row.summary or {}
    deadline=summary.get('capture_deadline_at_utc')
    expired=clock.instant(deadline)<=now() if deadline else row.identity<identity(slot(now()))
    if (row.status in ('pending','retry') and expired
            and not summary.get('captured_at_utc') and not summary.get('staged')
            and not (row.lease_token and row.retry_at>naive(now()))):return 'missed'
    return row.status


def capture_states(row):
    """Capture, model calculation and read-back verification are separate facts."""
    summary=row.summary or {};expected=summary.get('models') or 8
    scored=summary.get('scored',0);captured=summary.get('captured_at_utc')
    if scored==expected:prediction=f'SCORED {scored}/{expected} — EXPERIMENTAL'
    elif scored:prediction=f'PARTIAL {scored}/{expected} — EXPERIMENTAL'
    elif captured:prediction=f'UNAVAILABLE 0/{expected}'
    elif capture_state(row) in ('missed','failed'):prediction=capture_state(row).upper()+f' · 0/{expected}'
    elif row.lease_token and row.retry_at>naive(now()):prediction='IN PROGRESS · NOT YET SCORED'
    else:prediction='PENDING · NOT YET SCORED'
    return dict(models=expected,captured_at=captured,
        in_progress=bool(row.lease_token and row.retry_at>naive(now())),
        prediction_state=prediction,weather_state='CAPTURED' if captured else 'NOT CAPTURED',
        archive_state='VERIFIED' if row.status=='ready' and summary.get('archive_verified_at_utc') else
            'PENDING' if captured else 'NOT ARCHIVED')
