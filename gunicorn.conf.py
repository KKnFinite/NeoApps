"""Use the existing web worker for archive scheduling, never Gunicorn's parent."""

# Route templates preserve per-endpoint metrics without logging request targets,
# query strings, referrers or dynamic URL segments. Unmatched routes log '-'.
access_log_format = '%(t)s "%(m)s %({neoapps.route}e)s %(H)s" %(s)s %(b)s %(L)s'


def on_starting(server):
    # Collect once, before any worker exists. Frozen startup objects stay shared
    # when worker GC reclaims request/SDK cycles. Do NOT freeze on every fork:
    # that would retain retired worker objects in the master after restarts.
    # New objects still use ordinary GC. Non-preloaded hosts are unchanged.
    if server.cfg.preload_app:
        import gc
        gc.collect()
        gc.freeze()
        from app.services.memory_diagnostics import record_process_memory_checkpoint
        record_process_memory_checkpoint('gunicorn_preloaded_parent',app=server.app.wsgi())
    server.log.info('NeoApps worker startup preload=%s workers=%s',server.cfg.preload_app,server.cfg.workers)


def post_worker_init(worker):
    from app.services.neostaffing_employee_recovery_worker import start_recovery_worker
    from app.services.neoscorpion_spear_decisions import initialize_delivery_heartbeat
    app = worker.wsgi

    def initialize(startup_delay=10):
        start_recovery_worker(app, startup_delay=startup_delay)
        app.logger.info('NeoApps employee recovery expiry initialized in web worker pid=%s', worker.pid)
        initialize_delivery_heartbeat(app, startup_delay=startup_delay)
        app.logger.info('NeoApps archive heartbeat initialized in web worker pid=%s', worker.pid)

    if app.config.get("NEOAPPS_SINGLE_HOST_BACKGROUND") or app.config.get("NEOERMAC_COORDINATED_PILOT"):
        from app.services.neoermac_deadline_handoff import start_for_archive_worker
        from app.services.single_host_background import start
        # Both workers accept optional Ermac deadlines. Only the elected worker
        # runs normal archive and employee-recovery discovery.
        try:
            start_for_archive_worker(app)
        except (OSError, ValueError, RuntimeError) as error:
            app.logger.warning("Ermac deadline peer unavailable: %s", type(error).__name__)
        start(app, initialize)
    else:
        initialize()
    from app.services.memory_diagnostics import record_process_memory_checkpoint
    record_process_memory_checkpoint('web_worker_initialized',app=worker.wsgi)
