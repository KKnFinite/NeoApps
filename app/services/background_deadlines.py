"""Deadlines for the existing archive heartbeat, not a second queue or worker.

Receipts remain authoritative. Local commit hints only shorten the next scan;
startup and physical Sort discovery recover missed hints without idle scans.
Sleeping timers hold no SQLAlchemy sessions or PostgreSQL LISTEN connections.
"""
from datetime import datetime, timedelta, timezone
from itertools import chain
from functools import partial
from threading import Lock

from flask import current_app, g, has_app_context
from sqlalchemy import event, func, or_, select
from sqlalchemy.orm import Session

from app.extensions import db
from app.services import krfd_observations

SAFETY_SECONDS = 600
BUSY_SECONDS = 30
EXTENSION = 'archive_delivery_deadlines'


def utcnow():
    return datetime.now(timezone.utc).replace(tzinfo=None)


def safety_deadline(at, schedules=None):
    """Scan on the UTC grid inside physical Sorts and at their boundaries.

    Outside a Sort, wait for the next actual opening or a commit notification.
    A missing schedule parks the timer. The timer checks wall time in memory.
    """
    from app.models import Gateway
    from app.services.frost_schedule import Schedule
    if schedules is None:
        gateways = db.session.execute(select(Gateway.id, Gateway.code, Gateway.is_active)
                                      .where(Gateway.is_active.is_(True))).all()
        schedules = [Schedule.load(gateway) for gateway in gateways]
    now = at.replace(tzinfo=timezone.utc)
    grid = at.replace(minute=at.minute//10*10, second=0, microsecond=0) + timedelta(seconds=SAFETY_SECONDS)
    deadline = datetime.max
    for schedule in schedules:
        if not schedule.zone or not schedule.rows:
            continue
        day = now.astimezone(schedule.zone).date()
        # Include yesterday's overnight window and a second week if a DST
        # transition makes the next scheduled opening nonexistent.
        for offset in range(-1, 15):
            for start, end in schedule.windows(day + timedelta(days=offset)):
                if start <= now < end:
                    deadline = min(deadline, grid, end.replace(tzinfo=None))
                elif start > now:
                    deadline = min(deadline, start.replace(tzinfo=None))
    return deadline


def plan(at=None, *, safety=False, hinted=False, expedite=()):
    """Small receipt metadata only; never reconstruct evidence or load payloads."""
    from app.models import (Gateway, NeoScorpionSettings, NeoScorpionSpearObservation as Observation,
        NeoSubZeroArchiveDelivery as Delivery,
        NeoSubZeroArchiveCursor as Cursor, NeoSubZeroArchiveCheckpoint as Checkpoint,
        FrostDocument as Document, FrostHistoryTask as Task, SortDateOperation as Operation,
        NeoSubZeroAuditEntry as Audit, SortDateMission as Mission)
    from app.services import frost_auto as auto, frost_departures as departures, neosubzero_archive as subzero
    from app.services import neoscorpion_spear_expiry as expiry
    at = at or utcnow()
    due, deadlines = {}, []
    next_frost_capture = None
    metar_enabled = krfd_observations.enabled()
    frost_processing = current_app.config["FROST_PROCESSING_ENABLED"]
    frost_enabled = frost_processing and current_app.config.get("FROST_AUTO_COLLECTION", True) is True
    spear_processing = current_app.config["SPEAR_PROCESSING_ENABLED"]
    g.krfd_metar_schedule = None
    g.krfd_schedule_revision = krfd_observations.schedule_revision() if metar_enabled else None
    from app.services import google_ramp_staffing
    gateway_query = select(Gateway.id, Gateway.code, Gateway.is_active)
    ramp_enabled = google_ramp_staffing.runtime_enabled()
    if ramp_enabled:
        gateway_query = gateway_query.add_columns(
            google_ramp_staffing.authorized_expression(Gateway.id).label("ramp_reads"),
            google_ramp_staffing.queued_payroll_expression(Gateway.id, at).label("payroll_queued"),
        )
    gateways = db.session.execute(gateway_query).all()
    schedules = {row.id: auto.Schedule.load(row) for row in gateways}
    g.archive_scan_at = safety_deadline(at, schedules.values())
    deadlines.append(g.archive_scan_at)
    archive_enabled = current_app.config["SUBZERO_ARCHIVE_ENABLED"]
    if archive_enabled:
        latest_audit = db.session.scalar(select(func.max(Audit.id))) or 0
    def add(gateway, kind, deadline):
        if deadline is None:
            return
        if deadline <= at:
            due.setdefault(gateway, set()).add(kind)
        else:
            deadlines.append(deadline)
    def minimum(column, *where):
        return db.session.scalar(select(func.min(column)).where(*where))
    for gateway in gateways:
        gateway_id, code = gateway.id, gateway.code
        if safety and current_app.config.get("NEOSTAFFING_HISTORY_ENABLED") is True and (
            code.upper() == current_app.config.get("DEFAULT_GATEWAY_CODE", "RFD").upper()
        ):
            add(gateway_id, "staffing_history", at)
            if current_app.config.get("NEOSTAFFING_HISTORY_PURGE_ENABLED") is True:
                add(gateway_id, "staffing_history_purge", at)
        if code.upper() == 'RFD':
            if ramp_enabled and gateway.is_active and gateway.ramp_reads:
                for kind, deadline in google_ramp_staffing.deadlines(
                    gateway_id, at, deadlines[0], payroll_queued=gateway.payroll_queued
                ).items():
                    add(gateway_id, kind, deadline)
            from app.services.neostaffing_sheet_sync import next_deadline
            add(gateway_id, 'staffing_sheet', next_deadline(at))
            from app.services.neostaffing_raiden_sync import next_deadline as raiden_next_deadline
            add(gateway_id, 'staffing_raiden', raiden_next_deadline(at))
        spear = (db.session.scalar(select(NeoScorpionSettings.spear_learning_capture_enabled)
            .where(NeoScorpionSettings.gateway_id == gateway_id)) if spear_processing else None)
        if spear is not None and safety and expiry.has_pending(gateway_id, expiry.closed_operations(gateway_id, at)):
            add(gateway_id, 'spear_expire', at)
        if spear:
            from app.services.neoscorpion_learning_vault import learning_vault_status
            if learning_vault_status().configured:
                operations = expiry.open_operations(gateway_id, at)
                if operations:
                    if safety or hinted or expiry.has_pending(gateway_id, operations, unattempted_only=True):
                        add(gateway_id, 'spear', at)
                    else:
                        for operation_id, close in operations.items():
                            due_at = minimum(Observation.reconcile_after, Observation.gateway_id == gateway_id,
                                Observation.operation_id == operation_id, Observation.kind == 'decision',
                                Observation.reconciled_at.is_(None),
                                or_(Observation.attempts == 0, Observation.verified_at.is_not(None)))
                            if due_at is not None and due_at < close:
                                add(gateway_id, 'spear', due_at)
        if archive_enabled:
            add(gateway_id, 'subzero_delivery', minimum(Delivery.retry_at,
                Delivery.gateway_id == gateway_id, *subzero.delivery_filters(), or_(Delivery.delivered_checksum.is_(None),
                    Delivery.delivered_checksum != Delivery.content_checksum)))
            add(gateway_id, 'subzero_discovery', minimum(Checkpoint.retry_at,
                Checkpoint.gateway_id == gateway_id, Checkpoint.last_error.is_not(None)))
            cursor = db.session.get(Cursor, gateway_id)
            unfinished = cursor is not None and (cursor.audit_after < latest_audit
                or gateway_id in expedite and cursor.operation_after < cursor.sweep_until)
            if unfinished or safety or hinted:
                owns = or_(Operation.gateway_id == gateway_id,
                    Operation.gateway_id.is_(None) & (func.upper(Operation.gateway_code) == code.upper()))
                if db.session.scalar(select(Operation.id).where(owns).limit(1)) is not None:
                    add(gateway_id, 'subzero_discovery', at)
        if frost_processing:
            add(gateway_id, 'documents', minimum(Document.retry_at,
                Document.gateway_id == gateway_id, Document.archived_at_utc.is_(None)))
        if code.upper() != 'RFD':
            continue
        if frost_enabled or metar_enabled:
            schedule = schedules[gateway_id]
            if metar_enabled:
                g.krfd_metar_schedule = schedule
        if not frost_processing:
            continue
        batch = db.session.execute(select(Task.lease_token, Task.retry_at).where(
            Task.gateway_id == gateway_id, Task.kind == 'worker', Task.identity == 'memory-budget',
            Task.version == 'frost-worker-v1')).first()
        # A different process may release the shared research lease shortly.
        # Due work retains the old <=60s contention check rather than sleeping
        # until its 15-minute crash lease and delaying an unstarted hourly slot.
        available = min(max(at, batch.retry_at), at+timedelta(seconds=60)) if batch and batch.lease_token else at
        def research(kind, deadline):
            if deadline is not None:
                add(gateway_id, kind, max(deadline, available))
        for kinds, kind in ((('xchange_page',), 'xchange'), (('departure_revision', 'departure_link'), 'departures')):
            research(kind, minimum(Task.retry_at, Task.gateway_id == gateway_id,
                Task.kind.in_(kinds), Task.version == (auto.VERSION if kind == 'xchange' else departures.VERSION),
                Task.status.in_(('pending', 'retry'))))
        if safety or hinted:
            has_missions = db.session.scalar(select(Mission.id).where(
                Mission.gateway_code == 'RFD', Mission.mission_type == 'departure').limit(1)) is not None
            has_outcomes = db.session.scalar(select(Task.id).where(
                Task.gateway_id == gateway_id, Task.kind == 'xchange_outcome').limit(1)) is not None
            if has_missions or has_outcomes:
                research('departures', at)
        else:
            discovery = db.session.execute(select(Task.summary).where(Task.gateway_id == gateway_id,
                Task.kind == 'departure_control', Task.identity == 'discovery', Task.version == departures.VERSION)).scalar()
            if discovery is not None and not discovery.get('discovery_complete'):
                research('departures', at)
        if frost_enabled:
            aware=at.replace(tzinfo=timezone.utc)
            for cycle in schedule.capture_cycles(aware):
                row = db.session.execute(select(Task.status, Task.retry_at).where(Task.gateway_id == gateway_id,
                    Task.kind == 'auto_capture', Task.version == auto.VERSION,
                    Task.identity == auto.identity(cycle.start))).first()
                if row is None:
                    research('auto', at)
                elif row.status in ('pending', 'retry', 'staged', 'archive_retry') and row.retry_at<cycle.deadline.replace(tzinfo=None):
                    research('auto', row.retry_at)
            next_capture=schedule.next_capture(aware)
            if next_capture and (next_frost_capture is None or next_capture < next_frost_capture):
                next_frost_capture = next_capture
            research('auto', next_capture.replace(tzinfo=None) if next_capture else None)
            research('auto', minimum(Task.retry_at, Task.gateway_id == gateway_id,
                Task.kind == 'auto_capture', Task.version == auto.VERSION,
                Task.status.in_(('staged', 'archive_retry'))))
    g.frost_next_capture_at = next_frost_capture
    return due, min(deadlines)


def perform(gateway_id, kinds):
    """Existing bounded drains retain all fencing, formats and verification."""
    from app.services import frost_auto, frost_documents, frost_departures, frost_xchange_links
    from app.services import neoscorpion_spear_decisions as spear, neosubzero_archive as subzero
    from app.services.neoscorpion_spear_expiry import discard_expired
    from app.services.neostaffing_sheet_sync import drain as staffing_sheet_drain
    from app.services.neostaffing_raiden_sync import drain as staffing_raiden_drain
    from app.services.neostaffing_historical_records import discover_and_seal
    from app.services.neostaffing_history_retention import purge_expired_history
    from app.services.google_ramp_staffing import acquire
    if not current_app.config["SPEAR_PROCESSING_ENABLED"]:
        kinds = kinds - {"spear", "spear_expire"}
    frost_processing = current_app.config["FROST_PROCESSING_ENABLED"]
    if not frost_processing:
        kinds = kinds - {"auto", "documents", "xchange", "departures"}
    jobs = [('ramp_staffing', acquire), ('load_unload_payroll', partial(acquire, payroll=True)), ('auto', frost_auto.tick), ('spear', spear.drain),
        ('spear_expire', discard_expired), ('documents', frost_documents.drain), ('staffing_sheet', staffing_sheet_drain),
        ('staffing_raiden', staffing_raiden_drain), ('staffing_history', discover_and_seal),
        ('staffing_history_purge', purge_expired_history)]
    progress = False
    def subzero_job(gateway):
        nonlocal progress
        if 'subzero_discovery' in kinds:
            stats = subzero.reconcile(gateway)
            progress = bool(stats['reconstructed'] or stats['failed'])
        return subzero.drain(gateway, reconcile_first=False)
    if current_app.config["SUBZERO_ARCHIVE_ENABLED"] and kinds & {'subzero_delivery', 'subzero_discovery'}:
        jobs.append(('subzero', subzero_job))
    for name, job in jobs:
        if name not in kinds and name != 'subzero':
            continue
        try:
            job(gateway_id)
        except Exception as error:
            db.session.rollback()
            current_app.logger.warning('Archive task deferred safely: kind=%s error=%s', name, type(error).__name__)
        finally:
            db.session.remove()
    from app.services.frost_resources import reason
    if not frost_processing or reason():
        return progress
    for name, job in (('xchange', frost_xchange_links.drain), ('departures', frost_departures.drain)):
        if name in kinds:
            try:
                job(gateway_id)
            except Exception as error:
                db.session.rollback()
                current_app.logger.warning('Archive task deferred safely: kind=%s error=%s', name, type(error).__name__)
            finally:
                db.session.remove()
    return progress


class ArchiveDeadlines:
    """One existing Timer at a time, coalesced hints, no idle connection."""
    def __init__(self, app, timer_factory, *, startup_only=False, startup_delay=10):
        self.app, self.timer_factory = app, timer_factory
        self.startup_only = startup_only
        self.lock = Lock()
        self.timer = None
        self.generation = 0
        self.deadline = utcnow() + timedelta(seconds=0.1 if startup_only else startup_delay)
        self.safety = self.archive_deadline = self.deadline
        self.weather_schedule = None
        self.weather_revision = None
        self.weather_deadline = None
        self.weather_retry = None
        self.hinted = False
        self.running = False
        self.last_started = None
        self.observed = utcnow()
        self.expedite = set()
        self.arm_failed = False
        self.startup_recovery_done = False
        if app.config.get("NEOERMAC_PILOT_COORDINATED_WRITES"):
            from app.services.neoermac_deadline_handoff import start_for_archive_worker
            try:
                start_for_archive_worker(app)
            except (OSError, ValueError, RuntimeError) as error:
                app.logger.warning("Ermac deadline handoff unavailable: %s", type(error).__name__)
        self.arm()

    def arm(self):
        # Caller owns lock after initialization. Generation fences canceled
        # callbacks that have already entered the timer's dispatch path.
        generation = self.generation + 1
        previous = self.timer
        seconds = max(.1, min(60, (self.deadline - utcnow()).total_seconds()))
        try:
            timer = self.timer_factory(seconds, lambda: self.wake(generation))
            timer.daemon = True
            timer.start()  # Do not cancel a live safety timer if allocation fails.
        except Exception:
            self.arm_failed = True
            raise
        self.arm_failed = False
        self.generation, self.timer = generation, timer
        if previous is not None:
            previous.cancel()

    def notify(self):
        with self.lock:
            self.hinted = True
            if self.running:
                return
            sooner = utcnow() + timedelta(seconds=1)
            if self.last_started:
                sooner = max(sooner, self.last_started + timedelta(seconds=BUSY_SECONDS))
            self.archive_deadline = min(self.archive_deadline, sooner)
            if sooner < self.deadline:
                self.deadline = sooner
                self.rearm()

    def rearm(self):
        try:
            self.arm()
        except Exception as error:
            self.app.logger.error('Archive timer allocation deferred; existing recovery clock will retry: %s',
                type(error).__name__)

    def wake(self, generation):
        if self.startup_only:
            with self.lock:
                if generation != self.generation or self.running:
                    return
                self.running = True
            with self.app.app_context():
                self.recover_node_deadlines(utcnow())
            return

        with self.lock:
            if generation != self.generation or self.running:
                return
            current = utcnow()
            if current < self.observed:
                self.deadline = current  # Recompute UTC deadlines after a backward clock step.
                self.safety = self.archive_deadline = current
                self.weather_retry = None
            self.observed = current
            if utcnow() < self.deadline:
                self.rearm()  # Wall-clock check only; absolutely no database call.
                return
            self.running = True
            self.last_started = utcnow()
            hinted, self.hinted = self.hinted, False
        at = utcnow()
        safety = at >= self.safety
        next_due = self.archive_deadline
        archive_due = hinted or at >= self.archive_deadline
        try:
            from app.services.memory_diagnostics import observe_process_memory
            with self.app.app_context(), observe_process_memory('archive_delivery_cycle'):
                g.background_deadline_work = True
                from app.services.neoscorpion_spear_decisions import _worker_lock
                if not _worker_lock.acquire(blocking=False):
                    if archive_due:
                        next_due = at + timedelta(seconds=BUSY_SECONDS)
                    elif self.weather_deadline is not None:
                        self.weather_deadline = at + timedelta(seconds=BUSY_SECONDS)
                    return
                try:
                    due = {}
                    if archive_due:
                        next_due = at + timedelta(seconds=BUSY_SECONDS)
                        due, next_due = plan(at, safety=safety, hinted=hinted, expedite=self.expedite)
                        self.weather_schedule = g.get("krfd_metar_schedule")
                        self.weather_revision = g.get("krfd_schedule_revision")
                        self.recover_node_deadlines(at)
                        db.session.remove()
                    self.run_weather()
                    if not archive_due:
                        return
                    for gateway, kinds in due.items():
                        if 'subzero_discovery' in kinds:
                            self.expedite.discard(gateway)
                        if perform(gateway, kinds):
                            self.expedite.add(gateway)
                    after = utcnow()
                    if due:
                        remaining, next_due = plan(after, expedite=self.expedite)
                        self.weather_schedule = g.get("krfd_metar_schedule")
                        self.weather_revision = g.get("krfd_schedule_revision")
                        if remaining:
                            next_due = min(next_due, after + timedelta(seconds=BUSY_SECONDS))
                    # A schedule edit can move the opening in either direction.
                    # Keep a boundary crossed during a drain due for one final scan.
                    if safety or self.safety > after:
                        self.safety = g.get("archive_scan_at", next_due)
                    next_due = min(next_due, self.safety)
                    next_frost = g.get('frost_next_capture_at')
                    frost_hour = next_frost.isoformat() if next_frost else 'not scheduled'
                    self.app.logger.info('Archive deadline cycle complete: groups=%s next_utc=%s next_frost_hour_utc=%s',
                        sum(len(kinds) for kinds in due.values()), next_due.isoformat()+'Z',
                        frost_hour if (self.app.config["FROST_PROCESSING_ENABLED"]
                            and self.app.config.get('FROST_AUTO_COLLECTION', True) is True) else 'disabled')
                finally:
                    try:
                        db.session.remove()
                    finally:
                        _worker_lock.release()
        except Exception as error:
            self.app.logger.warning('Archive deadline discovery deferred safely: %s', type(error).__name__)
        finally:
            with self.lock:
                self.running = False
                notified_due = max(utcnow() + timedelta(seconds=1), self.last_started + timedelta(seconds=BUSY_SECONDS))
                self.archive_deadline = min(next_due, notified_due) if self.hinted else next_due
                self.deadline = min(self.archive_deadline, self.weather_deadline or self.archive_deadline)
                self.rearm()

    def recover_node_deadlines(self, at):
        if self.startup_recovery_done:
            return
        self.startup_recovery_done = True
        if self.app.config.get("NEOERMAC_PILOT_COORDINATED_WRITES"):
            # The peer replays local tickets. Missing proof of physical hours
            # cannot authorize a separate database discovery on startup.
            return
        if not (self.app.testing and self.app.config.get("NEOERMAC_PILOT_ARM_DEADLINES")
                and self.app.config.get("NEOERMAC_SNAPSHOT_PILOT_DIR")):
            return
        from app.services.neoermac_snapshot_pilot import recover_deadlines_on_archive_startup
        try:
            recover_deadlines_on_archive_startup(at)
        except Exception as error:
            # Retry only on an already scheduled archive invocation.
            self.startup_recovery_done = False
            db.session.rollback()
            self.app.logger.warning("Node deadline startup recovery deferred: %s", type(error).__name__)

    def run_weather(self):
        if (self.weather_schedule is None or self.weather_revision is None
                or self.weather_revision != krfd_observations.schedule_revision()):
            self.weather_deadline = None
            return
        def now():
            return utcnow().replace(tzinfo=timezone.utc)
        due = krfd_observations.next_deadline(self.weather_schedule, now(), not_before=self.weather_retry)
        if due is not None and due <= now():
            try:
                krfd_observations.refresh(self.weather_schedule, now, revision=self.weather_revision)
            except OSError as error:
                self.app.logger.warning("Shared KRFD METAR storage unavailable: %s", type(error).__name__)
            # Bound rechecks for lock contention and transient filesystem errors.
            self.weather_retry = now() + timedelta(seconds=BUSY_SECONDS)
            due = krfd_observations.next_deadline(self.weather_schedule, now(), not_before=self.weather_retry)
        self.weather_deadline = due.replace(tzinfo=None) if due else None


def notify_archive_worker(app):
    worker = app.extensions.get(EXTENSION)
    if worker is not None:
        worker.notify()
    elif send := app.extensions.get("background_peer_wakeup"):
        send(b"archive")


def repair_failed_timer(app):
    """Use the existing recovery clock only for a known allocation failure.

    No new monitor/thread, database call, or work while a healthy timer waits.
    """
    worker = app.extensions.get(EXTENSION)
    if worker is None or not worker.arm_failed:
        return False
    with worker.lock:
        if worker.running or worker.timer is not None and worker.timer.is_alive():
            return False
        try:
            worker.arm()
            return True
        except Exception as error:
            app.logger.warning('Archive timer allocation remains deferred: %s',type(error).__name__)
            return False


_signals_installed = False


def install_commit_signals():
    global _signals_installed
    if _signals_installed:
        return
    _signals_installed = True
    event.listen(Session, 'after_flush', _changed)
    event.listen(Session, 'after_commit', _committed)
    event.listen(Session, 'after_soft_rollback', _rolled_back)


_SCHEDULE_MODELS = frozenset(('Gateway', 'GatewaySortMatrix', 'SortTimelineSettings', 'SortTimelineSortSetting'))
_SPEAR_MODELS = frozenset(('NeoScorpionSpearObservation', 'NeoScorpionSpearFleetObservation',
    'NeoScorpionSpearAuditEntry', 'NeoScorpionFuelingEvent', 'NeoScorpionFuelWorkState',
    'NeoScorpionFuelAssignment', 'NeoScorpionSettings'))
_SUBZERO_MODELS = frozenset(('NeoSubZeroAuditEntry', 'NeoSubZeroSprayRecord',
    'NeoSubZeroDepartureDeiceEvent', 'NeoSubZeroPretreatState'))


def _needs_archive_wake(names):
    # Sort creation, schedule edits and integration changes can move real
    # staffing or weather deadlines even without any connected browser.
    if names & _SCHEDULE_MODELS or names & {'SortDateOperation', 'MotherBrainGoogleIntegrationSetting'}:
        return True
    spear = current_app.config['SPEAR_PROCESSING_ENABLED']
    frost = current_app.config['FROST_PROCESSING_ENABLED']
    archive = current_app.config['SUBZERO_ARCHIVE_ENABLED']
    if names & {'SortDateMission', 'SortDateParkingAssignment'}:
        return spear or frost or archive
    return bool((spear and names & _SPEAR_MODELS) or (archive and names & _SUBZERO_MODELS)
                or (frost and names & {'FrostDocument', 'FrostHistoryTask'}))


def _changed(session, _context):
    if not has_app_context() or getattr(g, 'background_deadline_work', False):
        return
    changed = chain(session.new, session.deleted,
        (row for row in session.dirty if session.is_modified(row, include_collections=False)))
    names = {type(row).__name__ for row in changed}
    if 'StaffingEmployeeRecovery' in names or names & _SCHEDULE_MODELS:
        session.info['recovery_deadline_hint'] = True
    # Never clear a hint staged by the independent Staffing outbox hooks
    # or a preceding flush in this same transaction.
    if _needs_archive_wake(names):
        session.info['archive_deadline_hint'] = True
    if names & _SCHEDULE_MODELS:
        session.info['krfd_schedule_hint'] = True


def _committed(session):
    if session.in_nested_transaction() or not has_app_context():
        return
    if session.info.pop('recovery_deadline_hint', False):
        from app.services.neostaffing_employee_recovery_worker import notify_recovery_worker
        try:
            notify_recovery_worker(current_app._get_current_object())
        except Exception as error:
            current_app.logger.warning('Committed recovery wake deferred to safety scan: %s',type(error).__name__)
    if session.info.pop("krfd_schedule_hint", False) and krfd_observations.enabled():
        try:
            krfd_observations.invalidate_schedule()
        except OSError as error:
            current_app.logger.warning("Shared KRFD schedule invalidation unavailable: %s", type(error).__name__)
    if session.info.pop('archive_deadline_hint', False):
        try:
            notify_archive_worker(current_app._get_current_object())
        except Exception as error:
            current_app.logger.warning('Committed archive wake deferred to safety scan: %s',type(error).__name__)


def _rolled_back(session, previous):
    if previous.parent is None:
        session.info.pop('recovery_deadline_hint', None)
        session.info.pop('archive_deadline_hint', None)
        session.info.pop("krfd_schedule_hint", None)


def arm_bounded_deadline(app, key, deadline, closes_at, callback, *, replace=False):
    """One-shot transition with the archive deadline mechanism's wall-clock fence."""
    from threading import Timer

    deadlines = app.extensions.setdefault("bounded_transition_deadlines", {"lock": Lock(), "entries": {}})
    entries = deadlines["entries"]
    with deadlines["lock"]:
        previous = entries.get(key)
        if deadline is None or deadline >= closes_at or utcnow() >= closes_at:
            if previous:
                previous[2].cancel()
                entries.pop(key, None)
            return False
        if previous and previous[:2] == (deadline, closes_at) and not replace:
            return True

        def run():
            with deadlines["lock"]:
                if entries.get(key, (None, None, None))[2] is not timer:
                    return
                entries.pop(key)
            if utcnow() >= closes_at:
                return
            if utcnow() < deadline:
                arm_bounded_deadline(app, key, deadline, closes_at, callback)
                return
            try:
                callback()
            except Exception as error:
                app.logger.warning("Bounded node transition deferred: %s", type(error).__name__)

        timer = Timer(max(0.05, (deadline - utcnow()).total_seconds()), run)
        timer.daemon = True
        # The new thread cannot pass the lock above until ownership is recorded.
        # If start raises, keep the old owner and never acknowledge a dead timer.
        timer.start()
        entries[key] = (deadline, closes_at, timer)
        if previous:
            previous[2].cancel()
        return True
