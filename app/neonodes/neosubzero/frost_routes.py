"""Minimal private source-evidence administration; never writes spray records."""
import io
from flask import abort,current_app,flash,jsonify,render_template,request,send_file,redirect,url_for
from flask_login import current_user
from sqlalchemy.exc import IntegrityError
from app.neonodes.neosubzero import bp
from app.auth.decorators import gateway_node_required
from app.extensions import db
from app.models import FrostDocument,FrostDocumentAudit,NeoSubZeroArchiveDelivery,FrostHistoryTask
from app.services.access_control import get_current_gateway
from app.services.permission_rules import user_can
from app.services import frost_documents as documents,frost_vault as vault
from app.services.frost_xchange import MAX_DOCUMENT_BYTES
from app.services.neoscorpion_learning_vault import learning_vault_status
from app.services import frost_history as history, frost_analysis
from app.services import frost_model as model, frost_model_registry as models
from app.services import frost_local_backfill as backfill
from app.services import frost_research
from app.services import frost_auto
from app.services import frost_departures
from app.services.form_feedback import FormFieldError, flash_form_feedback


@bp.before_app_request
def frost_upload_limit():
    if request.path=='/neosubzero/frost-vault' and request.method=='POST':
        request.max_content_length=MAX_DOCUMENT_BYTES+65536
    elif request.path in ('/neosubzero/frost-vault/models','/neosubzero/frost-vault/research-models') and request.method=='POST':
        request.max_content_length=model.MAX_BYTES+65536
    elif request.path=='/neosubzero/frost-vault/backfill/publish' and request.method=='POST':
        request.max_content_length=backfill.MAX_ZIP+65536


def authorized(*, processing=False):
    # Reuse MotherBrain's configured SubZero administration authority.
    if not user_can('neosubzero.settings.edit'): abort(403)
    if processing and not current_app.config["FROST_PROCESSING_ENABLED"]:
        abort(409, 'FROST processing is temporarily suspended.')
    return get_current_gateway()


@bp.route('/frost-vault/intelligence-settings', methods=['GET', 'POST'])
@gateway_node_required('subzero')
def frost_intelligence_settings():
    from app.services import frost_intelligence as intelligence
    if not user_can('neosubzero.settings.view'):
        abort(403)
    gateway = get_current_gateway()
    if request.method == 'GET':
        response = jsonify(ok=True, settings=intelligence.read(gateway.id),
            operational_prerequisite=intelligence.operational_prerequisite(gateway.id))
        response.headers['Cache-Control'] = 'no-store'
        return response
    if not intelligence.can_edit(current_user):
        abort(403)
    if not current_app.config["FROST_PROCESSING_ENABLED"]:
        return jsonify(ok=False,error='FROST processing is temporarily suspended.'),409
    data = request.get_json() if request.is_json else request.form
    if request.is_json and not isinstance(data, dict):
        abort(400)
    if not request.is_json and any(data.get(key) not in (None, 'on') for key in intelligence.KEYS + ('confirm_operational',)):
        abort(400)
    values = {key: data.get(key) if request.is_json else data.get(key) == 'on' for key in intelligence.KEYS}
    confirm = data.get('confirm_operational') is True if request.is_json else data.get('confirm_operational') == 'on'
    try:
        result = intelligence.save(gateway.id, values, data.get('expected_revision'), confirm_operational=confirm)
        db.session.commit()
    except PermissionError:
        db.session.rollback()
        abort(403)
    except (ValueError, IntegrityError) as error:
        db.session.rollback()
        message = str(error) if isinstance(error, ValueError) else 'Concurrent FROST settings change. Reload current values.'
        if request.is_json:
            return jsonify(ok=False, error=message), 409
        from app.neonodes.neosubzero.routes import settings_response
        return settings_response(gateway, user_can('neosubzero.settings.edit'),
            frost_draft=values, frost_expected=data.get('expected_revision'),
            frost_confirm=confirm, frost_error=message, frost_field=getattr(error, 'field', None)), 409
    if request.is_json:
        return jsonify(ok=True, settings=result)
    flash_form_feedback('subzero-frost-intelligence', 'FROST INTELLIGENCE SETTINGS SAVED.')
    return redirect(url_for('neosubzero.settings'))


def catalog(gateway):
    return FrostDocument.query.filter_by(gateway_id=gateway.id).order_by(FrostDocument.id.desc())


@bp.route('/frost-vault',methods=['GET','POST'])
@gateway_node_required('subzero')
def frost_vault():
    gateway=authorized(processing=request.method=='POST');error=None;status=200
    if request.method=='POST':
        try:
            upload=request.files.get('document')
            if upload is None: raise FormFieldError('document', 'Choose an original CSV export.')
            raw=upload.stream.read(MAX_DOCUMENT_BYTES+1)
            document,created=documents.stage(gateway,current_user,upload.filename,raw)
            db.session.commit()
            if request.headers.get('X-Requested-With')=='XMLHttpRequest':
                return jsonify(ok=created,message='Original safely staged; off-site verification pending.' if created else 'Exact duplicate already preserved.',document_id=document.id),200 if created else 409
            flash('Original safely staged; off-site verification pending.' if created else 'Exact duplicate already preserved.','success' if created else 'error')
        except (ValueError,IntegrityError) as exc:
            db.session.rollback();error=str(exc) if isinstance(exc,ValueError) else 'This document was imported by another request. Reload the catalog; no duplicate was created.'
            status=400 if isinstance(exc,ValueError) else 409
            if request.headers.get('X-Requested-With')=='XMLHttpRequest': return jsonify(ok=False,error=error,field=getattr(exc,'field',None)),status
    before=request.args.get('before',type=int)
    query=catalog(gateway)
    if before: query=query.filter(FrostDocument.id<before)
    items=query.limit(51).all()
    imported_id=request.args.get('imported',type=int)
    imported=catalog(gateway).filter_by(id=imported_id).one_or_none() if imported_id else None
    import_message=f'IMPORTED: {imported.original_filename}. Original securely saved.' if imported else None
    research_context = {}
    if current_app.config["FROST_PROCESSING_ENABLED"]:
        research_context = dict(history=history.health(gateway.id),
            model_status=models.status(gateway.id,before=request.args.get('models_before',type=int)),
            research=frost_research.status(),auto_collection=frost_auto.status(gateway.id),
            departure_correlation=frost_departures.status(gateway.id),local_backfill=backfill.pending(gateway.id))
    return render_template('neonodes/neosubzero/frost_vault.html',gateway=gateway,
        documents=items[:50],next_before=items[49].id if len(items)>50 else None,error=error,import_message=import_message,
        vault_status=learning_vault_status(),categories=vault.CATEGORIES,**research_context,
        receipts=NeoSubZeroArchiveDelivery.query.filter_by(gateway_id=gateway.id).order_by(NeoSubZeroArchiveDelivery.id.desc()).limit(100).all()),status


@bp.route('/frost-vault/forecast-validation')
@gateway_node_required('subzero')
def frost_forecast_validation():
    authorized()
    study=frost_research.status()
    if study is None:
        return jsonify(error='Research summary unavailable; no successful validation claimed.'),503
    response=jsonify(study)
    response.headers['Cache-Control']='private, no-store'
    response.headers['Content-Disposition']='attachment; filename="frost-forecast-research.json"'
    response.headers['X-Content-Type-Options']='nosniff'
    return response


@bp.route('/frost-vault/status')
@gateway_node_required('subzero')
def frost_vault_status():
    gateway=authorized(processing=True)
    rows=catalog(gateway).limit(100).all()
    response=jsonify(ok=True,auto_collection=frost_auto.status(gateway.id),departure_correlation=frost_departures.status(gateway.id),history=history.health(gateway.id),documents=[dict(id=row.id,archived=bool(row.archived_at_utc),error=row.last_error,
        attempts=row.attempts) for row in rows])
    response.headers['Cache-Control']='no-store'
    return response


@bp.route('/frost-vault/research-models',methods=['POST'])
@gateway_node_required('subzero')
def frost_research_models():
    gateway=authorized(processing=True)
    try:
        upload=request.files.get('model')
        if not upload or not upload.filename.lower().endswith('.json'):raise ValueError('Choose an exact frozen research JSON artifact.')
        _,created=frost_auto.register_research(gateway.id,current_user.id,upload.stream.read(model.MAX_BYTES+1))
        db.session.commit()
        return jsonify(ok=True,message='Private research artifact verified. NOT approved or operational.' if created else 'Exact research artifact already registered. NOT approved or operational.',models=models.status(gateway.id))
    except (ValueError,KeyError,TypeError,RuntimeError,IntegrityError) as error:
        db.session.rollback()
        return jsonify(ok=False,error='Concurrent research registration; reload before retrying.' if isinstance(error,IntegrityError) else str(error)),409 if isinstance(error,IntegrityError) else 503 if isinstance(error,RuntimeError) else 400


@bp.route('/frost-vault/auto-evidence')
@gateway_node_required('subzero')
def frost_auto_catalog():
    gateway=authorized();before=request.args.get('before',type=int)
    query=FrostHistoryTask.query.filter_by(gateway_id=gateway.id,version=frost_auto.VERSION,status='ready').filter(
        FrostHistoryTask.kind.in_(('auto_capture','xchange_page')))
    if before:query=query.filter(FrostHistoryTask.id<before)
    rows=query.order_by(FrostHistoryTask.id.desc()).limit(101).all()
    response=jsonify(schema=frost_auto.VERSION,evidence=[dict(id=r.id,kind=r.kind,identity=r.identity,sha256=r.input_hash,
        url=f'/neosubzero/frost-vault/auto-evidence/{r.id}') for r in rows[:100]],next_before=rows[99].id if len(rows)>100 else None)
    response.headers['Cache-Control']='private, no-store'
    return response


@bp.route('/frost-vault/departure-evidence')
@gateway_node_required('subzero')
def frost_departure_catalog():
    gateway=authorized();before=request.args.get('before',type=int)
    query=FrostHistoryTask.query.filter_by(gateway_id=gateway.id,version=frost_departures.VERSION,status='ready').filter(
        FrostHistoryTask.kind.in_(('departure_revision','departure_link')))
    if before:query=query.filter(FrostHistoryTask.id<before)
    rows=query.order_by(FrostHistoryTask.id.desc()).limit(51).all()
    response=jsonify(schema=frost_departures.VERSION,evidence=[dict(id=r.id,kind=r.kind,identity=r.identity,sha256=r.input_hash,
        url=f'/neosubzero/frost-vault/departure-evidence/{r.id}') for r in rows[:50]],next_before=rows[49].id if len(rows)>50 else None)
    response.headers['Cache-Control']='private, no-store'
    return response


@bp.route('/frost-vault/departure-evidence/<int:identifier>')
@gateway_node_required('subzero')
def frost_departure_download(identifier):
    gateway=authorized()
    if not history.memory_allows_work():return 'Evidence transfer deferred for memory safety.',503
    row=FrostHistoryTask.query.filter_by(id=identifier,gateway_id=gateway.id,version=frost_departures.VERSION,status='ready').filter(
        FrostHistoryTask.kind.in_(('departure_revision','departure_link'))).first_or_404()
    try:
        payload=vault.read_json(row.result_key,gateway.id,max_bytes=16384)
        if vault.digest(vault.canonical(payload))!=row.input_hash:raise ValueError('Evidence hash mismatch.')
        response=jsonify(payload)
        response.headers.update({'Cache-Control':'private, no-store','X-Content-Type-Options':'nosniff'})
        return response
    except (ValueError,RuntimeError):return 'Evidence could not be verified; original preserved.',503


@bp.route('/frost-vault/auto-evidence/<int:identifier>')
@gateway_node_required('subzero')
def frost_auto_download(identifier):
    gateway=authorized()
    if not history.memory_allows_work():return 'Evidence transfer deferred for memory safety.',503
    row=FrostHistoryTask.query.filter_by(id=identifier,gateway_id=gateway.id,version=frost_auto.VERSION,status='ready').filter(
        FrostHistoryTask.kind.in_(('auto_capture','xchange_page'))).first_or_404()
    try:
        payload=vault.read_json(row.result_key,gateway.id,max_bytes=frost_auto.MAX_SNAPSHOT)
        if vault.digest(vault.canonical(payload))!=row.input_hash:raise ValueError('Evidence hash mismatch.')
        response=jsonify(payload)
        response.headers.update({'Cache-Control':'private, no-store','X-Content-Type-Options':'nosniff'})
        return response
    except (ValueError,RuntimeError):return 'Evidence could not be verified; original preserved.',503


@bp.route('/frost-vault/auto-evidence/<int:identifier>/hrrr/<string:digest>')
@gateway_node_required('subzero')
def frost_auto_hrrr_download(identifier,digest):
    import re
    gateway=authorized()
    if not re.fullmatch('[a-f0-9]{64}',digest):abort(404)
    if not history.memory_allows_work():return 'Evidence transfer deferred for memory safety.',503
    row=FrostHistoryTask.query.filter_by(id=identifier,gateway_id=gateway.id,version=frost_auto.VERSION,status='ready',kind='auto_capture').first_or_404()
    try:
        payload=vault.read_json(row.result_key,gateway.id,max_bytes=frost_auto.MAX_SNAPSHOT)
        if vault.digest(vault.canonical(payload))!=row.input_hash:raise ValueError('Capture hash mismatch.')
        source=next((r for r in (payload['source'].get('native_point') or {}).get('source_receipts',[]) if r['sha256']==digest and r.get('source_key')),None)
        if source is None:abort(404)
        from app.services import frost_hrrr_point as hrrr
        original=vault.read_json(source['source_key'],gateway.id,max_bytes=7*1024**2)
        import base64
        raw=base64.b64decode(original['raw_base64'],validate=True)
        if len(raw)>hrrr.MAX_SOURCE or len(raw)!=source['bytes'] or vault.digest(raw)!=digest or original['sha256']!=digest:raise ValueError('HRRR source hash mismatch.')
        response=jsonify(original)
        response.headers.update({'Cache-Control':'private, no-store','X-Content-Type-Options':'nosniff'})
        return response
    except (ValueError,RuntimeError):return 'HRRR evidence could not be verified; original preserved.',503


@bp.route('/frost-vault/dataset-manifest')
@gateway_node_required('subzero')
def frost_dataset_manifest():
    from app.services.csrf import csrf_token
    gateway=authorized()
    response=jsonify(manifest=models.dataset_manifest(gateway.id),csrf_token=csrf_token())
    response.headers['Cache-Control']='private, no-store'
    return response


@bp.route('/frost-vault/observations')
@gateway_node_required('subzero')
def frost_outcome_catalog():
    gateway=authorized()
    before=request.args.get('before',type=int)
    query=NeoSubZeroArchiveDelivery.query.filter_by(gateway_id=gateway.id).filter(
        NeoSubZeroArchiveDelivery.source_id.like('frost:%'))
    if before:query=query.filter(NeoSubZeroArchiveDelivery.id<before)
    rows=query.order_by(NeoSubZeroArchiveDelivery.id.desc()).limit(101).all()
    response=jsonify(schema='frost-outcome-catalog-v1',observations=[dict(id=r.id,source_id=r.source_id,
        sha256=r.content_checksum,archived=r.delivered_checksum==r.content_checksum,
        error=r.last_error,url=f'/neosubzero/frost-vault/observations/{r.id}') for r in rows[:100]],
        next_before=rows[99].id if len(rows)>100 else None)
    response.headers['Cache-Control']='private, no-store'
    return response


@bp.route('/frost-vault/observations/<int:identifier>')
@gateway_node_required('subzero')
def frost_outcome_download(identifier):
    gateway=authorized()
    if not history.memory_allows_work():return 'Evidence transfer deferred for memory safety.',503
    row=NeoSubZeroArchiveDelivery.query.filter_by(id=identifier,gateway_id=gateway.id).filter(
        NeoSubZeroArchiveDelivery.source_id.like('frost:%')).first_or_404()
    if row.delivered_checksum!=row.content_checksum or not row.vault_key:return 'Evidence delivery pending; retry later.',409
    try:
        payload=vault.read_json(row.vault_key,gateway.id,max_bytes=65536)
        if vault.digest(vault.canonical(payload))!=row.content_checksum:raise ValueError('Evidence revision mismatch.')
        response=jsonify(payload)
        response.headers.update({'Cache-Control':'private, no-store','X-Content-Type-Options':'nosniff'})
        return response
    except (ValueError,RuntimeError):return 'Evidence could not be verified; no source was discarded.',503


@bp.route('/frost-vault/prospective-outcomes')
@gateway_node_required('subzero')
def frost_prospective_outcomes():
    """Bounded delivery metadata only; all evaluation stays on the workstation."""
    from datetime import date
    from app.models import SortDateOperation
    gateway=authorized();before=request.args.get('before',type=int)
    query=NeoSubZeroArchiveDelivery.query.join(SortDateOperation,
        SortDateOperation.id==NeoSubZeroArchiveDelivery.operation_id).filter(
        NeoSubZeroArchiveDelivery.gateway_id==gateway.id,SortDateOperation.sort_date>=date(2026,7,1))
    if before:query=query.filter(NeoSubZeroArchiveDelivery.id<before)
    rows=query.order_by(NeoSubZeroArchiveDelivery.id.desc()).limit(101).all()
    response=jsonify(schema='frost-prospective-v1',observations=[dict(id=r.id,source_id=r.source_id,
        sha256=r.content_checksum,archived=r.delivered_checksum==r.content_checksum,
        error=r.last_error,url=f'/neosubzero/frost-vault/prospective-outcomes/{r.id}') for r in rows[:100]],
        next_before=rows[99].id if len(rows)>100 else None)
    response.headers['Cache-Control']='private, no-store'
    return response


@bp.route('/frost-vault/prospective-outcomes/<int:identifier>')
@gateway_node_required('subzero')
def frost_prospective_outcome_download(identifier):
    gateway=authorized()
    if not history.memory_allows_work():return 'Evidence transfer deferred for memory safety.',503
    row=NeoSubZeroArchiveDelivery.query.filter_by(id=identifier,gateway_id=gateway.id).first_or_404()
    if row.delivered_checksum!=row.content_checksum or not row.vault_key:return 'Evidence delivery pending; retry later.',409
    try:
        payload=vault.read_json(row.vault_key,gateway.id,max_bytes=1048576)
        if vault.digest(vault.canonical(payload))!=row.content_checksum or payload.get('id')!=row.source_id:
            raise ValueError('Evidence revision mismatch.')
        response=jsonify(payload)
        response.headers.update({'Cache-Control':'private, no-store','X-Content-Type-Options':'nosniff'})
        return response
    except (ValueError,RuntimeError):return 'Evidence could not be verified; no source was discarded.',503


@bp.route('/frost-vault/backfill/<int:identifier>')
@gateway_node_required('subzero')
def frost_backfill_export(identifier):
    authorized()
    return 'Bulk historical publication is retired. Use frost_local assemble and submit only a compact model artifact.',410


@bp.route('/frost-vault/backfill/publish',methods=['POST'])
@gateway_node_required('subzero')
def frost_backfill_publish():
    authorized()
    return jsonify(ok=False,error='Bulk historical publication is retired. Keep completed local results; submit only a compact model artifact.'),410


@bp.route('/frost-vault/weather/<int:identifier>')
@gateway_node_required('subzero')
def frost_weather_evidence(identifier):
    from app.services import frost_weather
    gateway=authorized()
    if not history.memory_allows_work():return 'Historical evidence transfer deferred for memory safety. Originals and archived results are preserved; use verified local caches.',503
    row=FrostHistoryTask.query.filter_by(id=identifier,gateway_id=gateway.id,kind='weather',status='ready').filter(FrostHistoryTask.version.in_((frost_weather.VERSION,frost_weather.LEGACY_VERSION))).first_or_404()
    try:
        payload=vault.read_json(row.result_key,gateway.id)
        response=send_file(io.BytesIO(vault.canonical(payload)),mimetype='application/octet-stream',as_attachment=True,
            download_name=f'frost-weather-{row.identity}.json')
        response.headers.update({'Cache-Control':'private, no-store','X-Content-Type-Options':'nosniff','Content-Security-Policy':"default-src 'none'; sandbox"})
        return response
    except (ValueError,RuntimeError):return 'Weather evidence could not be verified; original evidence is preserved.',503


@bp.route('/frost-vault/models',methods=['GET','POST'])
@gateway_node_required('subzero')
def frost_models():
    gateway=authorized(processing=request.method=='POST')
    if request.method=='POST':
        try:
            action=request.form.get('action')
            message='Model '+str(action)+' recorded.'
            if action=='import':
                file=request.files.get('model')
                if not file or not file.filename.lower().endswith('.json'): raise ValueError('Choose a locally generated JSON model.')
                models.register(gateway.id,current_user.id,file.stream.read(model.MAX_BYTES+1))
            elif action in ('approve','rollback'):
                models.release(gateway.id,current_user.id,int(request.form.get('model_id','')),
                    int(request.form.get('revision','')),request.form.get('reason','').strip(),rollback=action=='rollback')
            elif action=='retire-publication':
                retired=models.retire_publication(gateway.id,current_user.id)
                message=f'RETIRED {len(retired)} legacy publication jobs. Source documents, archived evidence and local results are preserved.'
            else: raise ValueError('Unknown model action. Training is local-only.')
            return jsonify(ok=True,message=message,models=models.status(gateway.id))
        except (ValueError,RuntimeError,KeyError,TypeError) as exc:
            db.session.rollback()
            code=503 if 'headroom' in str(exc).lower() else 409 if any(term in str(exc).lower() for term in ('changed','gate','snapshot','conflict')) else 400
            return jsonify(ok=False,error=str(exc)),code
    response=jsonify(models=models.status(gateway.id))
    response.headers['Cache-Control']='private, no-store'
    return response


@bp.route('/frost-vault/models/forecast',methods=['POST'])
@gateway_node_required('subzero')
def frost_forecast():
    gateway=authorized(processing=True)
    from app.services.frost_inference import predict
    try:
        result=predict(gateway.id,record=True)
        return jsonify(ok=True,message=result['state'],prediction=result,models=models.status(gateway.id))
    except (ValueError,RuntimeError) as exc:
        db.session.rollback();return jsonify(ok=False,error=str(exc)),503


@bp.route('/frost-vault/history/<int:identifier>')
@gateway_node_required('subzero')
def frost_history_evidence(identifier):
    gateway=authorized()
    if not history.memory_allows_work():return 'Historical evidence transfer deferred for memory safety. Preserve local results and reconstruct missing features on the workstation.',503
    row=FrostHistoryTask.query.filter_by(id=identifier,gateway_id=gateway.id,kind='partition').filter(FrostHistoryTask.version.in_((frost_analysis.VERSION,'frost-history-v2'))).first_or_404()
    if not row.result_key or row.status in ('pending','retry','superseded','local_only'):
        return 'Current historical dataset is not ready; previous evidence is retained.',409
    try:
        payload=vault.read_json(row.result_key,gateway.id)
        response=send_file(io.BytesIO(vault.canonical(payload)),mimetype='application/octet-stream',as_attachment=True,
            download_name=f'frost-research-{row.identity}-{row.version}.json')
        response.headers.update({'Cache-Control':'private, no-store','X-Content-Type-Options':'nosniff','Content-Security-Policy':"default-src 'none'; sandbox"})
        return response
    except (ValueError,RuntimeError):
        return 'Historical evidence could not be verified. Retry later; original sources remain preserved.',503


@bp.route('/frost-vault/documents/<int:identifier>')
@gateway_node_required('subzero')
def frost_document(identifier):
    gateway=authorized()
    row=FrostDocument.query.filter_by(id=identifier,gateway_id=gateway.id).first_or_404()
    try:
        if request.args.get('view')=='extracted':
            if not row.extracted_key: return 'Off-site extraction delivery is pending. Original is preserved.',409
            raw=vault.canonical(vault.read_json(row.extracted_key,gateway.id))
            filename=f'frost-document-{row.id}-extracted.json'
        else:
            raw=documents.original(row);filename=row.original_filename
        response=send_file(io.BytesIO(raw),mimetype='application/octet-stream',as_attachment=True,download_name=filename)
        response.headers.update({'Cache-Control':'private, no-store','X-Content-Type-Options':'nosniff','Content-Security-Policy':"default-src 'none'; sandbox"})
        return response
    except ValueError:
        return 'Source could not be verified or retrieved. Evidence has not been changed; contact an administrator.',503


@bp.route('/frost-vault/evidence/<int:identifier>')
@gateway_node_required('subzero')
def frost_spray_evidence(identifier):
    gateway=authorized()
    row=NeoSubZeroArchiveDelivery.query.filter_by(id=identifier,gateway_id=gateway.id).first_or_404()
    if not row.vault_key: return 'Archive delivery is pending.',409
    try:
        payload=vault.read_json(row.vault_key,gateway.id)
        response=send_file(io.BytesIO(vault.canonical(payload)),mimetype='application/octet-stream',
            as_attachment=True,download_name=f'frost-spray-{row.id}.json')
        response.headers.update({'Cache-Control':'private, no-store','X-Content-Type-Options':'nosniff'})
        return response
    except ValueError: return 'Archived evidence could not be verified. Original reference preserved.',503
