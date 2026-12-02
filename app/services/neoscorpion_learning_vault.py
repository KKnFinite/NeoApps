"""Provider-neutral SPEAR Vault boundary with a private Cloudflare R2 backend."""

from dataclasses import dataclass
from datetime import datetime
import gzip
import hashlib
import hmac
import json
import logging
import os
import re
import zlib
from contextvars import ContextVar
from functools import wraps


MAX_REVIEW_BYTES = 1_000_000
# v1 contains aggregate rows, not observations or mission records. A synthetic
# 4,096-scope review is below 1 MB (see boundary tests). 4 MB allows substantial
# headroom without allowing compressed R2 objects to inflate without a limit.
# There is no finite row-count maximum in the canonical current-sort contract.
MAX_DECOMPRESSED_REVIEW_BYTES = 4_000_000
VAULT_CONNECT_TIMEOUT_SECONDS = 5
VAULT_READ_TIMEOUT_SECONDS = 10
CALIBRATION_PREFIX = "calibration-review/"
LEARNING_PREFIX = "learning-record/"
ARCHIVE_FIELDS = frozenset({"learning_capture_enabled", "saved_at", "saved_by_user_id", "gateway", "sort", "checksum"})
REVIEW_FIELDS = frozenset({"schema_version", "spear_algorithm_version", "capture_mode", "operation_id", "training_eligible", "calibrations"})
_vault_scope = ContextVar('spear_vault_transport', default=None)


def _vault_operation(function):
    @wraps(function)
    def bounded(*args, **kwargs):
        if _vault_scope.get() is not None:
            return function(*args, **kwargs)
        state = {'client': None, 'config': None}
        token = _vault_scope.set(state)
        try:
            return function(*args, **kwargs)
        finally:
            _vault_scope.reset(token)
            close = getattr(state['client'], 'close', None)
            if callable(close):
                try:
                    try:
                        from app.services.archive_transfer_diagnostics import emit
                        emit(state['client'], 'spear_archive')
                    finally:
                        close()
                except Exception:
                    logging.getLogger(__name__).warning('SPEAR Vault transport cleanup failed.')
    return bounded


def _vault_client(config):
    state = _vault_scope.get()
    if state is None:
        raise RuntimeError('SPEAR transport requires an owned operation.')
    if state['client'] is None:
        try:
            state['client'], state['config'] = _r2_client(config), config
        except Exception:
            raise LearningVaultUnavailable(_safe_provider_error(None)) from None
    if state['config'] != config:
        raise ValueError('SPEAR transport configuration changed during delivery.')
    return state['client']


def _provider_status(error):
    return getattr(error, 'response', {}).get('ResponseMetadata', {}).get('HTTPStatusCode')


def _read_stored_json(client, config, key):
    response = client.get_object(Bucket=config['bucket'], Key=key)
    stream = response['Body']
    try:
        if int(response.get('ContentLength', 0)) > MAX_REVIEW_BYTES:
            raise ValueError('Stored evidence exceeds the archive limit.')
        raw = stream.read(MAX_REVIEW_BYTES + 1)
    finally:
        stream.close()
    if len(raw) > MAX_REVIEW_BYTES:
        raise ValueError('Stored evidence exceeds the archive limit.')
    payload = json.loads(_inflate_bounded(raw, 'Stored evidence').decode('utf-8'),
                         object_pairs_hook=_unique_object, parse_constant=_reject_json_constant)
    if not isinstance(payload, dict):
        raise ValueError('Stored evidence is malformed.')
    return payload, response.get('Metadata', {})


def _verified_write(config, key, payload, checksum, metadata, *, envelope=False, validator=None, sort_close=None):
    """Conditional immutable PUT followed by independent bounded GET verification.

    A lost PUT response remains unverified. Existing legacy metadata may be absent;
    the actual stored content must still satisfy the complete checksum contract.
    """
    serialized = _canonical_json(payload)
    if len(serialized) > MAX_DECOMPRESSED_REVIEW_BYTES:
        raise LearningVaultUnavailable('Evidence exceeds the archive size limit.')
    compressed = gzip.compress(serialized)
    if len(compressed) > MAX_REVIEW_BYTES:
        raise LearningVaultUnavailable('Evidence exceeds the archive size limit.')
    client = _vault_client(config)

    def check_window():
        if sort_close is not None:
            from app.services.neoscorpion_spear_expiry import utcnow
            if utcnow() >= sort_close:
                raise LearningVaultUnavailable('SPEAR Sort closed before transfer completed.')

    def verify(saved, headers):
        if validator:
            validator(saved, key, headers)
        else:
            content = dict(saved)
            if envelope:
                if content.pop('checksum', None) != checksum:
                    raise ValueError('Stored evidence checksum differs.')
                stamp = content.pop('saved_at', None)
                if not isinstance(stamp, str) or not re.fullmatch(r'\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z', stamp):
                    raise ValueError('Stored evidence timestamp is invalid.')
                datetime.fromisoformat(stamp.replace('Z', '+00:00'))
            if not hmac.compare_digest(hashlib.sha256(_canonical_json(content)).hexdigest(), checksum):
                raise ValueError('Stored evidence identity or checksum differs.')
        for name in ('checksum', 'schema-version', 'record-type', 'training-eligible'):
            if name in headers and headers[name] != metadata.get(name):
                raise ValueError('Stored evidence metadata differs.')

    try:
        try:
            check_window()
            saved, headers = _read_stored_json(client, config, key)
        except Exception as error:
            if _provider_status(error) != 404:
                raise
        else:
            verify(saved, headers)
            return dict(key=key, checksum=checksum, already_saved=True, verified=True)
        created = True
        try:
            check_window()
            client.put_object(Bucket=config['bucket'], Key=key, Body=compressed,
                ContentType='application/json', ContentEncoding='gzip', Metadata=metadata, IfNoneMatch='*')
        except Exception as error:
            if _provider_status(error) not in (409, 412):
                raise
            created = False
        check_window()
        saved, headers = _read_stored_json(client, config, key)
        verify(saved, headers)
        return dict(key=key, checksum=checksum, already_saved=not created, verified=True)
    except Exception:
        raise LearningVaultUnavailable('Archive content is unverified; retry or administrator review is required. No existing evidence was overwritten.') from None


class LearningVaultNotConfigured(ValueError):
    """Raised before a capture could be written without durable storage."""


class LearningVaultUnavailable(ValueError):
    """Safe, credential-free provider failure for an operator-facing action."""


@dataclass(frozen=True)
class LearningVaultStatus:
    configured: bool
    label: str
    detail: str
    bucket: str | None = None


def learning_vault_status(_config=None):
    config = _vault_config(_config)
    if not _is_valid_r2_config(config):
        return LearningVaultStatus(False, "SPEAR VAULT · NOT CONFIGURED", "Configure a durable SPEAR Vault before enabling capture.")
    return LearningVaultStatus(True, "SPEAR VAULT · CONNECTED", "Private R2 SPEAR Vault configured.", config["bucket"])


def require_learning_vault(_config=None):
    status = learning_vault_status(_config)
    if not status.configured:
        raise LearningVaultNotConfigured("SPEAR Learning Capture requires a configured durable Learning Vault.")
    return status


@_vault_operation
def export_learning_record(record, _config=None, *, sort_close=None):
    """Persist a completed-operation record only after independent read-back."""
    config = _require_r2_config(_config)
    _validate_learning_record(record)
    checksum = hashlib.sha256(_canonical_json(record)).hexdigest()
    payload = dict(record, checksum=checksum,
                   saved_at=datetime.utcnow().isoformat(timespec="seconds") + "Z")
    return _verified_write(config, _learning_key(record, checksum), payload, checksum, {
        "schema-version": record["schema_version"], "record-type": record["record_type"],
        "checksum": checksum, "training-eligible": "true" if record["training_eligible"] else "false",
    }, envelope=True, sort_close=sort_close)


@_vault_operation
def export_decision_record(record, _config=None, *, sort_close=None):
    from app.services.neoscorpion_spear_decisions import validate_record
    validate_record(record)
    config = _require_r2_config(_config)
    checksum = hashlib.sha256(_canonical_json(record)).hexdigest()
    key = (f"decision-observation/v1/{record['gateway_id']}/{record['operation_id']}/"
           f"{record['id']}/{checksum}.json.gz")
    return _verified_write(config, key, record, checksum, {
        'schema-version': record['schema_version'], 'record-type': record['record_type'],
        'checksum': checksum, 'training-eligible': 'false',
    }, sort_close=sort_close)


@_vault_operation
def export_subzero_record(record, *, learning=False, _config=None):
    """SubZero evidence uses the same private Vault client and immutable revisions."""
    expected = 'neofrost-treatment-context/v1' if learning else 'subzero-spray/v1'
    if record.get('schema_version') != expected:
        raise ValueError('Invalid SubZero archive schema.')
    source = record.get('treatment') if learning else record
    if (not isinstance(source, dict) or source.get('record_type') not in {'actual_fluid_application','spray_evidence_correction'}
            or not re.fullmatch(r'(departure|pretreat):[1-9][0-9]*:pass:[12]', str(source.get('id', '')))
            or not source.get('tail') or (source.get('record_type')=='actual_fluid_application' and not source.get('start_utc'))
            or (source.get('record_type')=='spray_evidence_correction' and
                (not source.get('audit_provenance') or not _valid_subzero_retraction(source)))):
        raise ValueError('Only actual, tail-owned spray applications may be archived.')
    if learning and (record.get('frost_observed') is not None or record.get('training_eligible') is not False):
        raise ValueError('Treatment context must remain unlabeled.')
    body = _canonical_json(record)
    if len(body) > MAX_DECOMPRESSED_REVIEW_BYTES:
        raise LearningVaultUnavailable('SubZero evidence exceeds the archive size limit; administrator review required.')
    checksum = hashlib.sha256(body).hexdigest()
    identity = source['id'].replace(':', '/')
    from app.services.frost_vault import namespace
    prefix = namespace(source['gateway_id'], 'treatment-context' if learning else 'spray-history').rstrip('/')
    key = f"{prefix}/{int(source['operation_id'])}/{identity}/{checksum}.json.gz"
    config = _require_r2_config(_config)
    return _verified_write(config, key, record, checksum, {
        'schema-version': expected, 'record-type': record['record_type'],
        'checksum': checksum, 'training-eligible': 'false',
    })


def _valid_subzero_retraction(source):
    if source.get('state') == 'start_retracted':
        return True
    event = source.get('current_source') or {}
    return (source.get('state') == 'event_superseded' and source.get('activity') == 'departure'
            and bool(event.get('reset_at_utc')) and any(
                audit.get('action') == 'departure_reset' and audit.get('event_id') == event.get('id')
                and audit.get('actor_user_id') and audit.get('reason') for audit in source['audit_provenance']))


@_vault_operation
def export_subzero_pair(record):
    """One owned transport for two independent immutable evidence contracts."""
    from app.services.neosubzero_reporting import learning_context
    return (export_subzero_record(record),
            export_subzero_record(learning_context(record), learning=True))



@_vault_operation
def list_learning_records(*, limit=50, _config=None):
    config = _require_r2_config(_config)
    try:
        response = _vault_client(config).list_objects_v2(
            Bucket=config["bucket"],
            Prefix=LEARNING_PREFIX,
            MaxKeys=max(1, min(int(limit), 50)),
        )
    except Exception as exc:
        raise LearningVaultUnavailable(_safe_provider_error(exc)) from None
    records = []
    for item in response.get("Contents", ()):
        key = item.get("Key", "")
        if _valid_learning_key(key):
            records.append({
                "key": key,
                "saved_at": item.get("LastModified"),
                "size": item.get("Size", 0),
                "checksum": key.rsplit("/", 1)[-1].split("-", 1)[0][:12],
            })
    return tuple(
        sorted(records, key=lambda item: str(item["saved_at"]), reverse=True)[:50]
    )


@_vault_operation
def read_learning_record(key, _config=None):
    if not _valid_learning_key(key):
        raise ValueError("Invalid SPEAR learning record.")
    config = _require_r2_config(_config)
    try:
        response = _vault_client(config).get_object(Bucket=config["bucket"], Key=key)
        stream = response["Body"]
        try:
            body = stream.read(MAX_REVIEW_BYTES + 1)
        finally:
            stream.close()
    except Exception as exc:
        raise LearningVaultUnavailable(_safe_provider_error(exc)) from None
    if len(body) > MAX_REVIEW_BYTES:
        raise ValueError("Stored SPEAR learning record is too large.")
    raw = _inflate_bounded(body, "Stored SPEAR learning record")
    try:
        payload = json.loads(
            raw.decode("utf-8"),
            object_pairs_hook=_unique_object,
            parse_constant=_reject_json_constant,
        )
        checksum = payload.pop("checksum")
        saved_at = payload.pop("saved_at")
        _validate_learning_record(payload)
        require_saved_at = bool(
            re.fullmatch(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z", str(saved_at or ""))
        )
        if not require_saved_at:
            raise ValueError
        datetime.fromisoformat(saved_at.replace("Z", "+00:00"))
        expected = hashlib.sha256(_canonical_json(payload)).hexdigest()
        if not hmac.compare_digest(expected, checksum):
            raise ValueError
        if key != _learning_key(payload, checksum):
            raise ValueError
        metadata = response.get("Metadata", {})
        if metadata:
            if metadata.get("checksum", checksum) != checksum:
                raise ValueError
            if metadata.get("training-eligible") not in (
                None,
                "true" if payload["training_eligible"] else "false",
            ):
                raise ValueError
        payload["checksum"] = checksum
        payload["saved_at"] = saved_at
        return payload
    except (ValueError, TypeError, KeyError, RecursionError, OverflowError):
        raise ValueError("Stored SPEAR learning record is malformed.") from None


@_vault_operation
def test_learning_vault_connection(_config=None):
    config = _require_r2_config(_config)
    key = f"_system/healthchecks/neoapps-{datetime.utcnow():%Y%m%dT%H%M%S%fZ}.json"
    client = None
    deleting = False
    try:
        client = _vault_client(config)
        client.put_object(Bucket=config["bucket"], Key=key, Body=b'{"ok":true}', ContentType="application/json")
        client.head_object(Bucket=config["bucket"], Key=key)
        deleting = True
        client.delete_object(Bucket=config["bucket"], Key=key)
    except Exception as exc:
        if client is not None and not deleting:
            _best_effort_delete(client, config["bucket"], key)
        raise LearningVaultUnavailable(_safe_provider_error(exc)) from None
    return True


@_vault_operation
def archive_calibration_review(review, *, gateway, operation, user, learning_capture_enabled, _config=None):
    """Archive one human-selected review; no Neon payload mirror is retained."""
    config = _require_r2_config(_config)
    canonical_review = _canonical_json(review)
    checksum = hashlib.sha256(canonical_review).hexdigest()
    key = _calibration_key(operation, gateway, checksum)
    payload = dict(review)
    payload.update({
        "capture_mode": "manual_calibration_review",
        "learning_capture_enabled": bool(learning_capture_enabled),
        "training_eligible": False,
        "saved_at": datetime.utcnow().isoformat(timespec="seconds") + "Z",
        "saved_by_user_id": getattr(user, "id", None),
        "gateway": {"id": getattr(gateway, "id", None), "code": _safe_component(getattr(gateway, "code", "gateway"))},
        "sort": {"operation_id": getattr(operation, "id", None), "sort_date": str(getattr(operation, "sort_date", ""))},
        "checksum": checksum,
    })
    _validate_review(payload, key)
    return _verified_write(config, key, payload, checksum, {
        'schema-version': str(payload.get('schema_version', 'v1')), 'checksum': checksum,
        'training-eligible': 'false',
    }, validator=_validate_review)


@_vault_operation
def list_calibration_reviews(*, limit=50, _config=None):
    config = _require_r2_config(_config)
    try:
        response = _vault_client(config).list_objects_v2(Bucket=config["bucket"], Prefix=CALIBRATION_PREFIX, MaxKeys=max(1, min(int(limit), 50)))
    except Exception as exc:
        raise LearningVaultUnavailable(_safe_provider_error(exc)) from None
    records = []
    for item in response.get("Contents", ()):
        key = item.get("Key", "")
        if _valid_calibration_key(key):
            records.append({"key": key, "saved_at": item.get("LastModified"), "size": item.get("Size", 0), "checksum": key.rsplit("/", 1)[-1].split("-", 1)[0][:12]})
    return tuple(sorted(records, key=lambda item: str(item["saved_at"]), reverse=True)[:50])


@_vault_operation
def read_calibration_review(key, _config=None):
    if not _valid_calibration_key(key):
        raise ValueError("Invalid SPEAR Vault review.")
    config = _require_r2_config(_config)
    try:
        response = _vault_client(config).get_object(Bucket=config["bucket"], Key=key)
        stream = response["Body"]
        try:
            body = stream.read(MAX_REVIEW_BYTES + 1)
        finally:
            stream.close()
    except Exception as exc:
        raise LearningVaultUnavailable(_safe_provider_error(exc)) from None
    if len(body) > MAX_REVIEW_BYTES:
        raise ValueError("Stored SPEAR Vault review is too large.")
    try:
        inflater = zlib.decompressobj(16 + zlib.MAX_WBITS)
        raw = inflater.decompress(body, MAX_DECOMPRESSED_REVIEW_BYTES + 1)
        if len(raw) > MAX_DECOMPRESSED_REVIEW_BYTES:
            raise ValueError("Stored SPEAR Vault review is too large.")
        # eof includes gzip CRC/length verification. Never flush unboundedly;
        # reject truncation, additional members and any trailing bytes.
        if not inflater.eof or inflater.unused_data or inflater.unconsumed_tail:
            raise ValueError("Stored SPEAR Vault review is malformed.")
    except zlib.error:
        raise ValueError("Stored SPEAR Vault review is malformed.") from None
    try:
        payload = json.loads(raw.decode("utf-8"), object_pairs_hook=_unique_object,
                             parse_constant=_reject_json_constant)
        _validate_review(payload, key, response.get("Metadata", {}))
    except (ValueError, TypeError, KeyError, RecursionError, OverflowError):
        raise ValueError("Stored SPEAR Vault review is malformed.") from None
    return payload


def _unique_object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("Duplicate JSON key")
        result[key] = value
    return result


def _reject_json_constant(_value):
    raise ValueError("Non-finite JSON number")


def _validate_review(payload, key, metadata=None):
    from app.services.neoscorpion_spear_calibration import METRICS

    def require(condition):
        if not condition:
            raise ValueError("Stored SPEAR Vault review is malformed.")

    def identity(value):
        return type(value) is int and value > 0

    require(isinstance(payload, dict))
    require(set(payload) <= REVIEW_FIELDS | ARCHIVE_FIELDS)
    require(payload.get("schema_version") == "v1")
    require(payload.get("capture_mode") == "manual_calibration_review")
    require(payload.get("training_eligible") is False)
    require(type(payload.get("learning_capture_enabled")) is bool)
    require(payload.get("saved_by_user_id") is None or identity(payload["saved_by_user_id"]))
    require(isinstance(payload.get("saved_at"), str))
    require(bool(re.fullmatch(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z", payload["saved_at"])))
    datetime.fromisoformat(payload["saved_at"].replace("Z", "+00:00"))
    gateway, sort = payload.get("gateway"), payload.get("sort")
    require(isinstance(gateway, dict) and set(gateway) == {"id", "code"})
    require(identity(gateway["id"]) and isinstance(gateway["code"], str))
    require(bool(re.fullmatch(r"[A-Za-z0-9_-]{1,64}", gateway["code"])))
    require(isinstance(sort, dict) and set(sort) == {"operation_id", "sort_date"})
    require(identity(sort["operation_id"]) and isinstance(sort["sort_date"], str))
    date = datetime.strptime(sort["sort_date"], "%Y-%m-%d")
    prefix = f"{CALIBRATION_PREFIX}{date:%Y/%m/%d}/gateway-{gateway['id']}/sort-{sort['operation_id']}/"
    require(key.startswith(prefix))
    # Historical minimal v1 reviews omit BOTH algorithm and operation ID. Do
    # not synthesize fields before hashing: their absence was part of that hash.
    if "operation_id" in payload or "spear_algorithm_version" in payload:
        require(identity(payload.get("operation_id")) and payload["operation_id"] == sort["operation_id"])
        require(payload.get("spear_algorithm_version") in {"spear-v1", "spear-v3-physical", "spear-v4-resource-aware"})
    require(isinstance(payload.get("calibrations"), list))
    for item in payload["calibrations"]:
        require(isinstance(item, dict) and set(item) == {"metric", "scope", "configured", "observed", "effective", "samples", "excluded_samples", "confidence"})
        require(item["metric"] in METRICS)
        require(isinstance(item["scope"], str) and 0 < len(item["scope"]) <= 256)
        for field in ("configured", "observed", "effective"):
            value = item[field]
            require(value is None or (isinstance(value, str) and bool(re.fullmatch(r"-?\d{1,16}\.\d", value))))
        for field in ("samples", "excluded_samples"):
            require(type(item[field]) is int and item[field] >= 0)
        require(item["confidence"] in ("COLLECTING", "LOW", "MEDIUM", "HIGH"))
    original = {k: v for k, v in payload.items() if k not in ARCHIVE_FIELDS}
    original["capture_mode"] = "live_calibration_review"
    checksum = hashlib.sha256(_canonical_json(original)).hexdigest()
    require(isinstance(payload.get("checksum"), str))
    require(hmac.compare_digest(checksum, payload["checksum"]))
    require(key == prefix + checksum + "-calibration-review-v1.json.gz")
    require(metadata is None or isinstance(metadata, dict))
    if metadata:
        require(metadata.get("checksum", checksum) == checksum)
        require(metadata.get("schema-version", "v1") == "v1")
        require(metadata.get("training-eligible", "false") == "false")


def _validate_learning_record(record):
    def require(condition):
        if not condition:
            raise ValueError("Invalid SPEAR learning record.")

    def positive_id(value):
        return type(value) is int and value > 0

    def optional_id(value):
        return value is None or positive_id(value)

    def timestamp(value):
        if value is None:
            return True
        if not isinstance(value, str) or len(value) > 40:
            return False
        try:
            datetime.fromisoformat(value.replace("Z", "+00:00"))
            return True
        except ValueError:
            return False

    require(isinstance(record, dict))
    version = record.get("schema_version")
    require(set(record) == {
        "schema_version", "record_type", "captured_at_utc",
        "training_eligible", "exclusion_reasons", "gateway", "sort",
        "assignment", "mission", "arrival", "parking", "work_states",
        "fuel_events", "audit_actions",
    } | ({"operational_timelines"} if version in {"spear-learning/v2","spear-learning/v3"} else set()))
    require(version in {"spear-learning/v1", "spear-learning/v2","spear-learning/v3"})
    if version in {"spear-learning/v2","spear-learning/v3"}:
        require(isinstance(record["operational_timelines"], list))
        fact_keys = {"version", "aircraft_type", "fueler_id", "truck_id", "cycle", "fueler_assigned_at", "truck_assigned_at",
                     "assignment_actor_id", "advance_window", "setup_minutes", "setup_allowance", "lead_minutes", "setup_reason",
                     "pump_rate", "forecasts", "exclusions", "on_source", "on_at", "actuals_received_at", "inventory_epoch",
                     "completion_ready_at", "completed_at", "preparation_completed_at",
                     "physical_work_id", "physical_sequence", "physical_tail", "planned_departure_at", "required_fuel_lbs",
                     "participation", "prof_participation", "learning_origin"}
        if version == 'spear-learning/v3':
            fact_keys |= {'resource_timing','preparation_evidence','fueler_data_ready','fueler_work_end_at'}
        for item in record["operational_timelines"]:
            require(isinstance(item, dict) and set(item) == {"event_id", "facts", "fueler_prof", "truck_prof", "exclusions"})
            require(positive_id(item["event_id"]))
            require(isinstance(item["facts"], dict) and set(item["facts"]) <= fact_keys)
            facts = item["facts"]
            # Canonical rolling-learning snapshots already carry this field.
            # Accept only its defined values; legacy missing/null provenance is
            # preserved verbatim, never upgraded into verified attribution.
            require(facts.get('learning_origin') in (None, 'production', 'test'))
            for name in ('participation','prof_participation'):
                if name not in facts: continue  # Legacy receipts remain valid, never retroactively verified.
                evidence = facts[name]
                allowed = {'version','verified','fueler_ids','truck_ids','handoff_fueler_id'}
                if name == 'prof_participation':
                    allowed |= {'assignment_id','cycle_number','work_ids','exclusions'}
                require(isinstance(evidence,dict) and set(evidence) <= allowed)
                require(evidence.get('version') == 1 and type(evidence.get('verified')) is bool)
                require(optional_id(evidence.get('handoff_fueler_id')))
                for field in ('fueler_ids','truck_ids') + (('work_ids',) if name == 'prof_participation' else ()):
                    values=evidence.get(field)
                    require(isinstance(values,list) and len(values)<=20000 and all(positive_id(v) for v in values)
                            and len(values)==len(set(values)))
                if name == 'prof_participation':
                    require(isinstance(record['assignment'],dict) and isinstance(record['fuel_events'],list))
                    require(positive_id(evidence.get('assignment_id')) and evidence['assignment_id'] == record['assignment']['id']
                            and positive_id(evidence.get('cycle_number')))
                    saved=next((e for e in record['fuel_events'] if isinstance(e,dict) and e.get('id')==item['event_id']),None)
                    require(isinstance(saved,dict) and evidence['cycle_number']==saved.get('cycle_number'))
                    if evidence['verified']:
                        require(saved.get('work_state_id') in evidence['work_ids']
                                and saved.get('fueler_user_id') in evidence['fueler_ids']
                                and saved.get('truck_id') in evidence['truck_ids'])
                    from app.services.neoscorpion_participation import reasons
                    exclusions=reasons(evidence)
                    require(evidence.get('exclusions') == exclusions)
                    if exclusions:
                        require(item['fueler_prof'] is None and item['truck_prof'] is None and not record['training_eligible'])
            if facts.get('version') == 4:
                require(version == 'spear-learning/v3')
                resources=facts.get('resource_timing')
                require(isinstance(resources,dict))
                allowed_resources={'work_id','observed_at','on_at','truck_previous_work_id','truck_previous_release_at',
                    'truck_assigned_at','truck_eligible_start_at','previous_ramp','destination_ramp','parking',
                    'parking_observed_at','parking_assignment_at','travel_per_ramp_move','expected_travel_minutes',
                    'fueler_previous_work_id','fueler_previous_off_at','fueler_previous_release_at','fueler_release_source',
                    'fueler_available_preparation_at','preparation_ready_at','preparation_qualified','truck_readiness_at',
                    'lead_minutes','setup_allowance','setup_reason','truck_reasons','fueler_reasons','waiting_note',
                    'aircraft_access_at','aircraft_access_source','aircraft_staging_at','staging_source','incoming_early_staging_minutes',
                    'final_observed_at','at_on_fueler_release_at','excluded_wait_intervals','excluded_wait_minutes',
                    'intervening_top_off_event_id','sump_release_audit_id',
                    'availability_evidence','availability_base_start_at','availability_continuity'}
                require(set(resources) <= allowed_resources and positive_id(resources.get('work_id')))
                for key,value in resources.items():
                    if key.endswith('_at'):require(timestamp(value))
                    elif key.endswith('_id'):require(optional_id(value))
                    elif key in {'truck_reasons','fueler_reasons'}:
                        require(isinstance(value,list) and all(isinstance(v,str) and len(v)<=256 for v in value))
                    elif key == 'excluded_wait_intervals':
                        require(isinstance(value,list) and len(value)<=2)
                        for interval in value:
                            require(isinstance(interval,dict) and set(interval)=={'start','end','minutes','reason','previous_work_id'})
                            require(timestamp(interval['start']) and timestamp(interval['end']) and positive_id(interval['previous_work_id']))
                            require(isinstance(interval['minutes'],str) and bool(re.fullmatch(r'\d+(\.\d+)?',interval['minutes'])))
                            require(isinstance(interval['reason'],str) and len(interval['reason'])<=256)
                    elif key == 'availability_evidence':
                        require(isinstance(value,list) and len(value)<=10002)
                        for observation in value:
                            require(isinstance(observation,dict) and set(observation)<= {'at','available','status','actor_id','source','is_active','is_out_of_service','scope'})
                            require(timestamp(observation.get('at')) and type(observation.get('available')) is bool and optional_id(observation.get('actor_id')))
                            require(observation.get('scope') in {'nightly','master'})
                            require(isinstance(observation.get('source'),str) and len(observation['source'])<=80)
                    else:
                        require(value is None or type(value) in {int,bool} or isinstance(value,str) and len(value)<=256)
                for key in ('preparation_evidence','fueler_data_ready'):
                    if key in facts:
                        evidence=facts[key]
                        require(isinstance(evidence,dict) and set(evidence)<= {'fueler_id','tail','assigned_at','at','source'})
                        require(optional_id(evidence.get('fueler_id')) and timestamp(evidence.get('assigned_at')) and timestamp(evidence.get('at')))
                        require(isinstance(evidence.get('tail'),str) and bool(re.fullmatch(r'[A-Z0-9-]{1,32}',evidence['tail'])))
                require(timestamp(facts.get('fueler_work_end_at')))
            for field in ("fueler_assigned_at", "truck_assigned_at", "on_at", "actuals_received_at", "completion_ready_at", "completed_at", "preparation_completed_at"):
                require(timestamp(facts.get(field)))
            require(isinstance(facts.get("forecasts", []), list))
            for prediction in facts.get("forecasts", []):
                require(isinstance(prediction, dict) and set(prediction) == {"goal", "likely", "source", "samples", "gallons", "observed_at"})
                require(all(timestamp(prediction[key]) for key in ("goal", "likely", "observed_at")))
            require(isinstance(item["exclusions"], list) and all(isinstance(reason, str) for reason in item["exclusions"]))
    require(record["record_type"] == "completed_fuel_outcome")
    require(timestamp(record["captured_at_utc"]))
    require(type(record["training_eligible"]) is bool)
    require(
        isinstance(record["exclusion_reasons"], list)
        and all(
            isinstance(value, str) and 0 < len(value) <= 96
            for value in record["exclusion_reasons"]
        )
    )

    gateway = record["gateway"]
    require(
        isinstance(gateway, dict)
        and set(gateway) == {"id", "code"}
        and positive_id(gateway["id"])
        and isinstance(gateway["code"], str)
        and bool(re.fullmatch(r"[A-Za-z0-9_-]{1,64}", gateway["code"]))
    )
    sort = record["sort"]
    require(
        isinstance(sort, dict)
        and set(sort) == {"operation_id", "sort_date", "sort_name"}
        and positive_id(sort["operation_id"])
        and isinstance(sort["sort_date"], str)
        and isinstance(sort["sort_name"], str)
    )
    datetime.strptime(sort["sort_date"], "%Y-%m-%d")

    assignment = record["assignment"]
    require(isinstance(assignment, dict))
    require(
        set(assignment) == {
            "id", "cycle_type", "cycle_number", "assigned_fueler_user_id",
            "assigned_truck_id", "transfer_fuel_gallons",
            "ready_for_fuel_at_utc", "fuel_on_board_at_utc",
            "completed_at_utc", "review_status", "operational_status",
        }
    )
    require(positive_id(assignment["id"]))
    require(assignment["cycle_type"] in ("fuel", "uplift", "defuel"))
    require(type(assignment["cycle_number"]) is int and assignment["cycle_number"] >= 1)
    require(optional_id(assignment["assigned_fueler_user_id"]))
    require(optional_id(assignment["assigned_truck_id"]))
    require(
        assignment["transfer_fuel_gallons"] is None
        or (
            type(assignment["transfer_fuel_gallons"]) is int
            and assignment["transfer_fuel_gallons"] >= 0
        )
    )
    for field in ("ready_for_fuel_at_utc", "fuel_on_board_at_utc", "completed_at_utc"):
        require(timestamp(assignment[field]))

    mission = record["mission"]
    require(isinstance(mission, dict))
    require(
        set(mission) == {
            "id", "flight_number", "origin", "destination", "tail_number",
            "confirmed_tail_number", "planned_departure_utc",
            "required_fuel_lbs", "fuel_status", "departure_status",
            "api_aircraft_model",
        }
    )
    require(positive_id(mission["id"]))
    require(
        mission["required_fuel_lbs"] is None
        or (type(mission["required_fuel_lbs"]) is int and mission["required_fuel_lbs"] >= 0)
    )
    require(timestamp(mission["planned_departure_utc"]))

    arrival = record["arrival"]
    require(arrival is None or isinstance(arrival, dict))
    if arrival is not None:
        require(
            set(arrival) == {
                "mission_id", "flight_number", "status", "eta_utc",
                "actual_block_in_utc", "api_assumed_arrived_utc",
            }
        )
        require(positive_id(arrival["mission_id"]))
        for field in ("eta_utc", "actual_block_in_utc", "api_assumed_arrived_utc"):
            require(timestamp(arrival[field]))

    parking = record["parking"]
    require(parking is None or isinstance(parking, dict))
    if parking is not None:
        require(set(parking) == {"ramp", "position", "lane"})

    require(isinstance(record["work_states"], list))
    for work in record["work_states"]:
        require(
            isinstance(work, dict)
            and set(work) == {
                "id", "tail_number", "on_at_utc", "off_at_utc",
                "ended_early_at_utc", "apu_running", "apu_allowance_lbs",
                "apu_source_tank_code", "tanks",
            }
        )
        require(positive_id(work["id"]))
        for field in ("on_at_utc", "off_at_utc", "ended_early_at_utc"):
            require(timestamp(work[field]))
        require(work["apu_running"] is None or type(work["apu_running"]) is bool)
        require(
            work["apu_allowance_lbs"] is None
            or (type(work["apu_allowance_lbs"]) is int and work["apu_allowance_lbs"] >= 0)
        )
        require(isinstance(work["tanks"], list))
        for tank in work["tanks"]:
            require(
                isinstance(tank, dict)
                and set(tank) == {"code", "remaining_lbs", "actual_lbs"}
            )

    require(isinstance(record["fuel_events"], list))
    for event in record["fuel_events"]:
        require(
            isinstance(event, dict)
            and set(event) == {
                "id", "work_state_id", "event_type", "cycle_number",
                "sequence_number", "tail_number", "truck_id", "fueler_user_id",
                "started_at_utc", "ended_at_utc", "transfer_fuel_gallons",
                "required_fuel_lbs", "neo_fuel_lbs", "apu_running",
                "apu_allowance_lbs", "apu_source_tank_code", "tanks",
            }
        )
        require(positive_id(event["id"]) and positive_id(event["work_state_id"]))
        require(event["event_type"] in ("fuel", "uplift", "defuel"))
        require(type(event["cycle_number"]) is int and event["cycle_number"] >= 1)
        require(type(event["sequence_number"]) is int and event["sequence_number"] >= 1)
        require(positive_id(event["truck_id"]))
        require(optional_id(event["fueler_user_id"]))
        require(timestamp(event["started_at_utc"]) and timestamp(event["ended_at_utc"]))
        require(isinstance(event["tanks"], list))

    require(
        isinstance(record["audit_actions"], list)
        and all(isinstance(value, str) and len(value) <= 64 for value in record["audit_actions"])
    )


def _learning_key(record, checksum):
    sort = record["sort"]
    date = datetime.strptime(sort["sort_date"], "%Y-%m-%d")
    assignment_id = record["assignment"]["id"]
    return (
        f"{LEARNING_PREFIX}{date:%Y/%m/%d}/"
        f"gateway-{_safe_component(record['gateway']['id'])}/"
        f"sort-{_safe_component(sort['operation_id'])}/"
        f"assignment-{_safe_component(assignment_id)}/"
        f"{checksum}-completed-fuel-outcome-{record['schema_version'].rsplit('/',1)[-1]}.json.gz"
    )


def _valid_learning_key(key):
    return bool(re.fullmatch(
        r"learning-record/\d{4}/\d{2}/\d{2}/gateway-[A-Za-z0-9_-]+/"
        r"sort-[A-Za-z0-9_-]+/assignment-[A-Za-z0-9_-]+/"
        r"[0-9a-f]{64}-completed-fuel-outcome-v[123]\.json\.gz",
        str(key or ""),
    ))


def _inflate_bounded(body, label):
    try:
        inflater = zlib.decompressobj(16 + zlib.MAX_WBITS)
        raw = inflater.decompress(body, MAX_DECOMPRESSED_REVIEW_BYTES + 1)
        if len(raw) > MAX_DECOMPRESSED_REVIEW_BYTES:
            raise ValueError(f"{label} is too large.")
        if not inflater.eof or inflater.unused_data or inflater.unconsumed_tail:
            raise ValueError(f"{label} is malformed.")
        return raw
    except zlib.error:
        raise ValueError(f"{label} is malformed.") from None


def _vault_config(source=None):
    source = os.environ if source is None else source
    return {"provider": str(source.get("SPEAR_VAULT_PROVIDER", "")).strip().lower(), "bucket": str(source.get("SPEAR_VAULT_BUCKET", "")).strip(), "region": str(source.get("SPEAR_VAULT_REGION", "")).strip(), "endpoint": str(source.get("SPEAR_VAULT_ENDPOINT", "")).strip(), "access_key": str(source.get("SPEAR_VAULT_ACCESS_KEY_ID", "")).strip(), "secret_key": str(source.get("SPEAR_VAULT_SECRET_ACCESS_KEY", "")).strip()}


def _is_valid_r2_config(config):
    return config["provider"] == "r2" and all(config[key] for key in ("bucket", "region", "endpoint", "access_key", "secret_key"))


def _require_r2_config(source=None):
    config = _vault_config(source)
    if not _is_valid_r2_config(config):
        raise LearningVaultNotConfigured("SPEAR Vault is not configured.")
    return config


def _r2_client(config):
    import boto3
    from botocore.config import Config
    # A bounded owner closes this client. Do not also pin its parsed service
    # models in boto3's process-global DEFAULT_SESSION after that owner exits.
    # Explicit credentials, transport limits and signing remain identical.
    client = boto3.session.Session().client("s3", endpoint_url=config["endpoint"], region_name=config["region"], aws_access_key_id=config["access_key"], aws_secret_access_key=config["secret_key"], config=Config(
        signature_version="s3v4",
        connect_timeout=VAULT_CONNECT_TIMEOUT_SECONDS,
        read_timeout=VAULT_READ_TIMEOUT_SECONDS,
        retries={"mode": "standard", "total_max_attempts": 1},
    ))
    try:
        from app.services.archive_transfer_diagnostics import attach
        attach(client)
    except Exception:
        pass  # Diagnostics cannot prevent creation of the canonical transport.
    return client


def _calibration_key(operation, gateway, checksum):
    sort_date = getattr(operation, "sort_date", None)
    stamp = sort_date.strftime("%Y/%m/%d") if hasattr(sort_date, "strftime") else "unknown/unknown/unknown"
    return f"{CALIBRATION_PREFIX}{stamp}/gateway-{_safe_component(getattr(gateway, 'id', 'unknown'))}/sort-{_safe_component(getattr(operation, 'id', 'unknown'))}/{checksum}-calibration-review-v1.json.gz"


def _valid_calibration_key(key):
    return bool(re.fullmatch(r"calibration-review/\d{4}/\d{2}/\d{2}/gateway-[A-Za-z0-9_-]+/sort-[A-Za-z0-9_-]+/[0-9a-f]{64}-calibration-review-v1\.json\.gz", str(key or "")))


def _safe_component(value):
    return re.sub(r"[^A-Za-z0-9_-]", "-", str(value or "unknown"))[:64] or "unknown"


def _canonical_json(payload):
    return json.dumps(payload, sort_keys=True, separators=(",", ":"), default=str, allow_nan=False).encode("utf-8")


def _best_effort_delete(client, bucket, key):
    try:
        client.delete_object(Bucket=bucket, Key=key)
    except Exception:
        pass


def _safe_provider_error(_error):
    return "SPEAR Vault connection failed. Check the R2 bucket, credentials, and Render configuration."
