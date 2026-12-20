import base64
import hashlib
from functools import lru_cache
import json
import os
import secrets
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import urlparse
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from flask import (
    Flask,
    abort,
    flash,
    g,
    jsonify,
    redirect,
    render_template,
    request,
    send_from_directory,
    session,
    url_for,
)
from flask_login import current_user, logout_user

from app.auth.permissions import (
    can_enter_data,
    can_make_decisions,
    can_manage_system,
    can_manage_users,
)
from app.config import Config, configure_runtime_database_options, configure_secret_key, env_flag
from app.extensions import db, login_manager
from app.services.access_control import (
    is_restricted_driver,
    prime_user_node_roles_for_request,
    user_can_access_node,
    user_has_gateway_access,
)
from app.services.permission_rules import permission_access, user_can
from app.services.auth_session_security import (
    clear_authenticated_session_security_state,
    session_version_matches_user,
    password_session_allowed,
    temporary_password_is_expired,
)
from app.services.auth_rate_limits import initialize_auth_rate_limit_storage
from app.services.browser_titles import browser_tab_title
from app.services.csrf import (
    clear_csrf_session_state,
    csrf_failure_response,
    csrf_field,
    csrf_token,
    inject_csrf_tokens,
    validate_csrf_request,
)
from app.services.password_policy import user_requires_password_change
from app.services.shell_metadata import resolve_shell_metadata
from app.services.time_display import format_local_hhmm
from app.services.memory_diagnostics import record_process_memory_checkpoint
from app.services.live_refresh_guard import enforce_live_refresh_request_cadence


def create_app(config_class=Config, auto_bootstrap=False):
    """Construct PostgreSQL web workers without opening database connections.

    Production schema/seed work belongs exclusively to explicit bootstrap.
    Non-testing local SQLite retains its schema synchronization convenience.
    """
    app = Flask(__name__, instance_relative_config=True)
    app.config.from_object(Config)
    if config_class is not Config:
        app.config.from_object(config_class)
    # Issue #244: pause production intelligence without changing saved settings.
    for key in ("SPEAR_PROCESSING_ENABLED", "FROST_PROCESSING_ENABLED"):
        app.config.setdefault(key, env_flag(key, not _is_production_environment(app)))
    # SubZero is pre-operational. Reopening requires explicit review of test receipts.
    app.config["SUBZERO_ARCHIVE_ENABLED"] = bool(app.testing and not _is_production_environment(app))
    configure_secret_key(app.config)
    configure_runtime_database_options(app.config)

    Path(app.instance_path).mkdir(parents=True, exist_ok=True)

    from app.services import staffing_identity  # Register transaction-local identity reconciliation.
    db.init_app(app)
    if _is_production_environment(app):
        from app.services.database_transfer import instrument_database_transfer
        with app.app_context():
            instrument_database_transfer(db.engine)
    login_manager.init_app(app)

    sync_existing_local_schema(app)

    if auto_bootstrap:
        maybe_auto_bootstrap_database(app)
    initialize_auth_rate_limit_storage(app)
    register_liveness(app)
    from app.services.frost_resources import initialize as initialize_frost_priority
    initialize_frost_priority(app)
    if app.config.get("NEOERMAC_COORDINATED_PILOT"):
        from app.services.neoermac_snapshot_pilot import configure_coordinated_pilot
        configure_coordinated_pilot(app)
    if app.testing or app.config.get("NEOERMAC_COORDINATED_PILOT"):
        from app.services.neoermac_snapshot_pilot import stop_closed_browser_request
        app.before_request(stop_closed_browser_request)
    app.before_request(enforce_live_refresh_request_cadence)
    register_pwa_assets(app)
    from app.services.image_assets import register_image_assets
    register_image_assets(app)
    register_blueprints(app)
    # Register transaction-local compact evidence after canonical field-authority
    # listeners. This performs no network I/O, schema work or startup scan.
    from app.services import frost_departures
    from app.services.neostaffing_sheet_sync import install as install_staffing_sheet_sync
    install_staffing_sheet_sync(app)
    from app.services.neostaffing_raiden_sync import install as install_raiden_staffing_sync
    install_raiden_staffing_sync(app)
    register_template_helpers(app)
    register_request_guards(app)
    register_security_headers(app)
    record_process_memory_checkpoint("app_startup", app=app)

    return app


def register_liveness(app):
    @app.get("/healthz")
    def healthz():
        response = app.response_class("ok", mimetype="text/plain")
        response.headers["Cache-Control"] = "no-store"
        return response

    @app.before_request
    def serve_liveness_before_request_guards():
        # Only this GET/HEAD endpoint bypasses the later auth, CSRF and live
        # refresh guards. Normal after-request security headers still apply.
        if request.endpoint == "healthz" and request.method in {"GET", "HEAD"}:
            return healthz()


def sync_existing_local_schema(app):
    if app.config.get("TESTING"):
        return False

    database_uri = str(app.config.get("SQLALCHEMY_DATABASE_URI", ""))
    if not database_uri.startswith("sqlite:"):
        return False

    from app.services.schema_sync import sync_local_sqlite_schema
    from app.services.database_startup_retry import run_startup_database_action

    with app.app_context():
        def sync_schema():
            sync_local_sqlite_schema(app)
            db.session.commit()

        run_startup_database_action(
            app,
            sync_schema,
            action_name="local schema synchronization",
        )
    return True


def maybe_auto_bootstrap_database(app):
    if not app.config.get("AUTO_BOOTSTRAP_DATABASE"):
        return False

    if not os.getenv("DATABASE_URL"):
        app.logger.info("Bootstrap skipped")
        return False

    app.logger.info("Auto bootstrap enabled")
    from app.services.database_bootstrap import bootstrap_database

    bootstrap_database(app)
    app.logger.info("Bootstrap completed")
    return True


def register_template_helpers(app):
    role_labels = {
        "watcher": "Watcher",
        "operator": "Operator",
        "simulator": "Simulator",
        "master": "Master",
        "grandmaster": "Grandmaster",
    }

    def format_role_label(value):
        if not value:
            return ""
        normalized = str(value).strip().lower()
        return role_labels.get(normalized, str(value).strip().replace("_", " ").title())

    app.jinja_env.globals["csrf_token"] = csrf_token
    app.jinja_env.globals["csrf_field"] = csrf_field
    from app.services.live_screen_refresh import live_poll_scope
    app.jinja_env.globals["live_poll_scope"] = live_poll_scope
    from app.services.gateway_matrix import screen_poll_windows
    app.jinja_env.globals["screen_poll_windows"] = screen_poll_windows

    def format_status_label(value):
        if not value:
            return "-"
        return str(value).strip().replace("_", " ").title()

    def format_wave_label(value):
        normalized = str(value or "").strip().lower()
        if not normalized:
            return ""
        if normalized in ("1", "1st", "first", "first wave", "1st wave"):
            return "1"
        if normalized in ("2", "2nd", "second", "second wave", "2nd wave"):
            return "2"
        return ""

    def format_local_datetime(value, timezone_name=None):
        if not value:
            return ""

        timezone_name = timezone_name or app.config.get(
            "DEFAULT_GATEWAY_TIMEZONE",
            "America/Chicago",
        )
        utc_value = value.replace(tzinfo=timezone.utc) if value.tzinfo is None else value
        try:
            local_timezone = ZoneInfo(timezone_name)
        except ZoneInfoNotFoundError:
            if timezone_name == "America/Chicago":
                return _fallback_chicago_datetime(
                    utc_value.replace(tzinfo=None)
                ).strftime("%Y-%m-%d %H:%M")
            return value.strftime("%Y-%m-%d %H:%M")

        return utc_value.astimezone(local_timezone).strftime("%Y-%m-%d %H:%M")

    def format_local_time(value, timezone_name=None):
        return format_local_hhmm(value, timezone_name)

    def format_motherbrain_alert_severity(value):
        from app.services.motherbrain_alerts import alert_severity_label

        return alert_severity_label(value)

    def current_pwa_manifest_key():
        path = request.path.rstrip("/") or "/"
        if path == "/neoraiden" or path.startswith("/neoraiden/"):
            return "neoraiden"
        if path == "/rfd" or path.startswith("/rfd/"):
            return "neogateway"
        if path == "/motherbrain" or path.startswith("/motherbrain/"):
            return "neomotherbrain"
        if path == "/neostaffing" or path.startswith("/neostaffing/"):
            return "neostaffing"
        if path == "/neobid" or path.startswith("/neobid/"):
            return "neobid"
        if path == "/neoermac" or path.startswith("/neoermac/"):
            return "neoermac"
        if path == "/neosektor" or path.startswith("/neosektor/"):
            return "neosektor"
        if path == "/neoscorpion" or path.startswith("/neoscorpion/"):
            return "neoscorpion"
        if path == "/neoreptile" or path.startswith("/neoreptile/"):
            return "reptile"
        if (
            path == "/neosubzero"
            or path.startswith("/neosubzero/")
            or path == "/neosub-zero"
            or path.startswith("/neosub-zero/")
            or path == "/neo-sub-zero"
            or path.startswith("/neo-sub-zero/")
        ):
            return "subzero"
        if path == "/neorain" or path.startswith("/neorain/"):
            return "rain"
        return "neoapps"

    def change_character_targets():
        from app.services.request_cache import request_cached
        return request_cached("navigation.characters", (), load_character_targets)

    def load_character_targets():
        if not current_user.is_authenticated:
            return []

        gateway_code = app.config["DEFAULT_GATEWAY_CODE"]
        targets = []
        node_specs = (
            {
                "key": "motherbrain",
                "node_code": "motherbrain",
                "node_word": "MotherBrain",
                "endpoint": "neomotherbrain.motherbrain",
                "minimum_role": "simulator",
                "path_prefixes": ("/motherbrain", "/admin/users", "/admin/permissions"),
                "icon_src": "images/logos/newlogo_motherbrain_small.png",
            },
            {
                "key": "ermac",
                "node_code": "ermac",
                "node_word": "Ermac",
                "endpoint": "neoermac.index",
                "minimum_role": "watcher",
                "path_prefixes": ("/neoermac",),
                "icon_src": "images/logos/newlogo_ermac_small.png",
            },
            {
                "key": "sektor",
                "node_code": "sektor",
                "node_word": "Sektor",
                "endpoint": "neosektor.index",
                "minimum_role": "watcher",
                "path_prefixes": ("/neosektor",),
                "icon_src": "images/logos/newlogo_sektor_small.png",
            },
            {
                "key": "scorpion",
                "node_code": "scorpion",
                "node_word": "Scorpion",
                "endpoint": "neoscorpion.index",
                "minimum_role": "watcher",
                "path_prefixes": ("/neoscorpion",),
                "icon_src": "images/optimized/newlogo_scorpion_menu.png",
            },
            {
                "key": "reptile",
                "node_code": "reptile",
                "node_word": "Reptile",
                "endpoint": "neoreptile.index",
                "minimum_role": "operator",
                "path_prefixes": ("/neoreptile",),
                "icon_src": "images/logos/newlogo_reptile_small.png",
            },
            {
                "key": "subzero",
                "node_code": "subzero",
                "node_word": "Sub-Zero",
                "endpoint": "neosubzero.index",
                "minimum_role": "watcher",
                "path_prefixes": ("/neosubzero", "/neosub-zero", "/neo-sub-zero"),
                "icon_src": "images/logos/newlogo_subzero_small.png",
            },
            {
                "key": "rain",
                "node_code": "rain",
                "node_word": "Rain",
                "endpoint": "neorain.index",
                "minimum_role": "watcher",
                "path_prefixes": ("/neorain",),
                "icon_src": "images/logos/newlogo_rain_small.png",
            },
        )
        prime_user_node_roles_for_request(
            current_user,
            gateway_code,
            (spec["node_code"] for spec in node_specs),
        )
        for spec in node_specs:
            if spec["endpoint"] not in app.view_functions:
                continue
            if not user_can_access_node(
                current_user,
                gateway_code,
                spec["node_code"],
                minimum_role=spec["minimum_role"],
            ):
                continue
            is_current = any(
                request.path.startswith(prefix) for prefix in spec["path_prefixes"]
            )
            if is_current:
                continue
            targets.append(
                {
                    "key": spec["key"],
                    "node_word": spec["node_word"],
                    "suffix": "",
                    "href": url_for(spec["endpoint"]),
                    "is_current": False,
                    "icon_src": spec.get(
                        "icon_src",
                        f"images/icons/{spec['key']}/icon_192.png",
                    ),
                }
            )

        if request.blueprint != "neoraiden":
            from app.neonodes.neoraiden.services import authorized_gateways
            if authorized_gateways(current_user):
                targets.append(dict(key="raiden", node_word="Raiden", suffix="",
                    href=url_for("neoraiden.index"), is_current=False,
                    icon_src="images/logos/newlogo_raiden_small.png"))
        return targets

    app.jinja_env.filters["local_datetime"] = format_local_datetime
    from app.services.accounts_workspace import authorized_applications
    from app.services.operational_navigation import screen_application, visit_token
    from app.services.tv_destinations import tv_destinations
    app.jinja_env.globals["operational_visit_token"] = visit_token
    app.jinja_env.globals["tv_destinations"] = tv_destinations
    app.jinja_env.filters["local_time"] = format_local_time
    app.jinja_env.filters["motherbrain_alert_severity"] = format_motherbrain_alert_severity
    app.jinja_env.filters["role_label"] = format_role_label
    app.jinja_env.filters["status_label"] = format_status_label
    app.jinja_env.filters["wave_label"] = format_wave_label

    @app.context_processor
    def permission_helpers():
        shell_metadata = resolve_shell_metadata(
            request,
            is_authenticated=current_user.is_authenticated,
            user_last_name=getattr(current_user, "last_name", None),
            user_display_name=getattr(current_user, "display_name", None),
            default_gateway_code=app.config["DEFAULT_GATEWAY_CODE"],
        )
        google_live_poll_heartbeat_client_version = None
        google_live_poll_sort_end_ms = None
        if app.config.get("NEOERMAC_SNAPSHOT_PILOT_DIR") and request.blueprint == "neoermac":
            from app.services.neoermac_snapshot_pilot import SCREENS, coordinated
            if coordinated() and request.endpoint in SCREENS:
                shell_metadata["uses_google_live_poll_heartbeat"] = bool(g.get("ermac_physical_scope"))
        if shell_metadata["uses_google_live_poll_heartbeat"]:
            from app.services.access_control import get_current_gateway
            from app.services.google_motherbrain_live_poll_execution import (
                GOOGLE_LIVE_POLL_HEARTBEAT_CLIENT_VERSION,
                google_motherbrain_live_poll_preflight,
            )

            preflight = google_motherbrain_live_poll_preflight(
                get_current_gateway()
            )
            shell_metadata["uses_google_live_poll_heartbeat"] = (
                preflight["status"] == "eligible"
            )
            google_live_poll_sort_end_ms = preflight.get("sort_end_ms")
            google_live_poll_heartbeat_client_version = (
                GOOGLE_LIVE_POLL_HEARTBEAT_CLIENT_VERSION
            )
        return {
            "can_enter_data": can_enter_data,
            "can_make_decisions": can_make_decisions,
            "can_manage_users": can_manage_users,
            "can_manage_system": can_manage_system,
            "user_has_gateway_access": user_has_gateway_access,
            "user_can_access_node": user_can_access_node,
            "user_can": user_can,
            "permission_access": permission_access,
            "change_character_targets": change_character_targets,
            "is_restricted_driver": is_restricted_driver,
            "navigation_applications": lambda user: authorized_applications(user, read_only=True),
            "app_for_operational_screen": screen_application,
            "current_pwa_manifest_key": current_pwa_manifest_key,
            "browser_tab_title": browser_tab_title(request),
            "google_live_poll_heartbeat_client_version": (
                google_live_poll_heartbeat_client_version
            ),
            "google_live_poll_sort_end_ms": google_live_poll_sort_end_ms,
            **shell_metadata,
        }

    @app.context_processor
    def my_alerts():
        if not current_user.is_authenticated:
            return {
                "my_alert_tray": None,
                "motherbrain_shell_operation": None,
            }

        from app.services.my_alerts import my_alert_context

        include_motherbrain = request.path.startswith(
            "/motherbrain"
        ) or request.path.startswith("/portal/manage")
        gateway = None
        operation = None
        if include_motherbrain:
            from app.services.access_control import get_current_gateway
            from app.services.motherbrain_alerts import (
                motherbrain_alert_operation_for_request,
            )

            gateway = get_current_gateway()
            operation = motherbrain_alert_operation_for_request(gateway, request)

        return {
            "my_alert_tray": my_alert_context(
                can_view_permission=user_can,
                gateway=gateway,
                operation=operation,
                include_motherbrain=include_motherbrain,
                current_user_id=current_user.id,
            ),
            "motherbrain_shell_operation": operation,
        }

    @app.context_processor
    def gateway_branding():
        return {
            "default_gateway": {
                "code": app.config["DEFAULT_GATEWAY_CODE"],
                "name": app.config["DEFAULT_GATEWAY_NAME"],
                "logo": app.config["DEFAULT_GATEWAY_LOGO"],
            }
        }


PUBLIC_ASSET_ENDPOINTS = frozenset({
    "static",
    "pwa_manifest",
    "pwa_manifest_by_key",
    "service_worker",
    "apple_touch_icon",
    "apple_touch_icon_precomposed",
    "favicon_32",
    "favicon_16",
    "favicon_ico",
})


def _is_public_asset_request():
    # Explicit public handlers only: private resources (including the share QR)
    # retain authentication, and unsafe requests retain the normal guards.
    return request.method in {"GET", "HEAD"} and request.endpoint in PUBLIC_ASSET_ENDPOINTS


def register_request_guards(app):
    from app.services.neoscorpion_vendors import vendor_request_boundary

    @app.before_request
    def retire_legacy_flight_api_auto_poll_client():
        """Reject obsolete browser drivers before authentication or Neon access."""
        if (
            request.method != "POST"
            or request.endpoint != "neomotherbrain.flight_api_auto_poll_check"
        ):
            return None

        from app.services.flight_api import (
            FLIGHT_API_AUTO_POLL_CLIENT_HEADER,
            FLIGHT_API_AUTO_POLL_CLIENT_VERSION,
        )

        if request.headers.get(FLIGHT_API_AUTO_POLL_CLIENT_HEADER) == (
            FLIGHT_API_AUTO_POLL_CLIENT_VERSION
        ):
            return None
        return (
            jsonify(
                {
                    "ok": False,
                    "eligible": False,
                    "skipped": True,
                    "reason": "stale client",
                    "poll_action": "stop",
                    "terminal": True,
                    "continue_polling": False,
                }
            ),
            410,
        )

    @app.before_request
    def retire_legacy_google_live_poll_heartbeat():
        """Keep pre-deploy heartbeat tabs from touching authentication or Neon."""
        if (
            request.method != "POST"
            or request.endpoint != "neomotherbrain.execute_google_live_poll"
            or not request.headers.get("X-CSRF-Token")
        ):
            return None

        from app.services.google_motherbrain_live_poll_execution import (
            GOOGLE_LIVE_POLL_HEARTBEAT_CLIENT_HEADER,
            GOOGLE_LIVE_POLL_HEARTBEAT_CLIENT_VERSION,
        )

        if request.headers.get(GOOGLE_LIVE_POLL_HEARTBEAT_CLIENT_HEADER) == (
            GOOGLE_LIVE_POLL_HEARTBEAT_CLIENT_VERSION
        ):
            return None
        return (
            jsonify(
                {
                    "status": "stale_client",
                    "continue_heartbeat": False,
                }
            ),
            410,
        )

    # Terminal obsolete clients do not reach authentication or vendor storage.
    # Supported requests still pass the default-deny boundary before all views.
    app.before_request(vendor_request_boundary)

    @app.before_request
    def force_required_password_change():
        if _is_public_asset_request():
            return None
        # A revoked browser may still carry a signed cookie from an in-flight response.
        if not current_user.is_authenticated and "_user_id" not in session:
            return None

        vendor = getattr(g, "scorpion_vendor_account", None)
        if (not current_user.is_authenticated or not password_session_allowed(current_user)
                or not session_version_matches_user(session, current_user)
                or temporary_password_is_expired(current_user)
                or (vendor and not vendor.enabled)):
            logout_user()
            clear_authenticated_session_security_state(session)
            clear_csrf_session_state()
            flash("Your session has expired. Please sign in again.", "info")
            return redirect(url_for("auth.login"))

        if not user_requires_password_change(current_user):
            return None

        allowed_endpoints = {"auth.change_password", "auth.logout", "auth.renew_csrf",
                             "scorpion_vendor.change_password", "scorpion_vendor.logout"}
        if request.endpoint in allowed_endpoints:
            return None

        return redirect(url_for("auth.change_password"))

    @app.before_request
    def protect_unsafe_requests_with_csrf():
        if validate_csrf_request():
            return None
        return csrf_failure_response()

    from app.auth.admin_reauth import require_recent_admin
    app.before_request(require_recent_admin)

    @app.before_request
    def ensure_gateway_operation_lifecycle():
        if _is_public_asset_request() or request.method not in {"GET", "HEAD"}:
            return None
        if (
            not _is_operational_gateway_path(request.path)
            or not current_user.is_authenticated
        ):
            return None

        from app.services.operational_request_policy import (
            is_lightweight_live_state_request,
            lightweight_live_state_scope_spec,
        )

        if is_lightweight_live_state_request(
            request.endpoint,
            request.method,
            request.args,
        ):
            g.is_lightweight_live_state_request = True
            scope_spec = lightweight_live_state_scope_spec(
                request.endpoint,
                request.view_args,
            )
            if scope_spec:
                from app.services.access_control import (
                    prime_lightweight_live_request_scope,
                )

                scope = prime_lightweight_live_request_scope(
                    current_user,
                    **scope_spec,
                )
                if scope is not None and scope.gateway is None:
                    return jsonify(
                        {
                            "ok": False,
                            "error": "Gateway is unavailable.",
                        }
                    ), 404
            return None

        # Ordinary operational GET/HEAD requests are read-only. Operation
        # creation and operational maintenance belong to explicit write paths.
        return None

    @app.after_request
    def add_csrf_tokens_to_rendered_forms(response):
        return inject_csrf_tokens(response)


def _is_operational_gateway_path(path):
    path = str(path or "").rstrip("/") or "/"
    prefixes = (
        "/rfd",
        "/motherbrain",
        "/neoermac",
        "/neosektor",
        "/neoscorpion",
        "/neoreptile",
        "/nodes",
    )
    return any(path == prefix or path.startswith(f"{prefix}/") for prefix in prefixes)


def register_security_headers(app):
    _validate_security_headers_configuration(app)
    # Only explicit application template call sites can grant script trust.
    app.jinja_env.globals["csp_nonce"] = _csp_nonce

    @app.after_request
    def add_security_headers(response):
        if request.url_rule is not None:
            request.environ["neoapps.route"] = request.url_rule.rule
        response.headers.setdefault("X-Content-Type-Options", "nosniff")
        response.headers.setdefault("X-Frame-Options", "SAMEORIGIN")
        response.headers.setdefault("Referrer-Policy", "strict-origin-when-cross-origin")
        if "token" in (request.view_args or {}):
            response.headers["Referrer-Policy"] = "no-referrer"
            response.cache_control.no_store = True
        response.headers.setdefault(
            "Permissions-Policy",
            "camera=(), microphone=(), geolocation=()",
        )

        if _should_apply_csp(app):
            nonce = _csp_nonce()
            response.headers.setdefault(
                "Content-Security-Policy",
                _content_security_policy(nonce),
            )

        if getattr(g, 'view_as_screen', False):
            # This additional policy intersects the usual CSP. Preview scripts
            # can fetch only preview routes. A scheme-less host source uses the
            # document's scheme even when TLS terminates at a reverse proxy.
            response.headers.add('Content-Security-Policy',
                f"form-action 'none'; frame-ancestors 'none'; connect-src {request.host}/accounts/view-as/")
            response.headers['Referrer-Policy'] = 'same-origin'

        if _should_apply_hsts(app):
            response.headers.setdefault(
                "Strict-Transport-Security",
                (
                    "max-age="
                    f"{app.config['SECURITY_HEADERS_HSTS_MAX_AGE']}; "
                    "includeSubDomains"
                ),
            )
        return response


HSTS_MINIMUM_MAX_AGE_SECONDS = 31_536_000


def _is_production_environment(app):
    return str(app.config.get("NEOAPPS_ENV") or "").strip().lower() in {
        "production",
        "prod",
    }


def _app_base_url_uses_https(app):
    return urlparse(str(app.config.get("APP_BASE_URL") or "")).scheme == "https"


def _should_apply_csp(app):
    if not app.config.get("SECURITY_HEADERS_CSP_ENABLED", True):
        return False
    return _is_production_environment(app) or bool(
        app.config.get("SECURITY_HEADERS_CSP_ALLOW_NON_PRODUCTION", False)
    )


def _should_apply_hsts(app):
    if not app.config.get("SECURITY_HEADERS_HSTS_ENABLED", True):
        return False
    if not _app_base_url_uses_https(app):
        return False
    return _is_production_environment(app) or bool(
        app.config.get("SECURITY_HEADERS_HSTS_ALLOW_NON_PRODUCTION", False)
    )


def _validate_security_headers_configuration(app):
    if not _is_production_environment(app):
        return

    if app.config.get("SECURITY_HEADERS_HSTS_ENABLED", True):
        if not _app_base_url_uses_https(app):
            raise RuntimeError(
                "APP_BASE_URL configuration error: production HSTS requires an "
                "https:// APP_BASE_URL."
            )
        if int(app.config["SECURITY_HEADERS_HSTS_MAX_AGE"]) < HSTS_MINIMUM_MAX_AGE_SECONDS:
            raise RuntimeError(
                "SECURITY_HEADERS_HSTS_MAX_AGE must be at least 31536000 in production."
            )


def _csp_nonce():
    # Request-local even when a test/CLI caller holds an outer app context.
    nonce = request.environ.get("neoapps.csp_nonce")
    if not nonce:
        nonce = base64.b64encode(secrets.token_bytes(32)).decode("ascii")
        request.environ["neoapps.csp_nonce"] = nonce
    return nonce


def _content_security_policy(nonce):
    return "; ".join(
        (
            "default-src 'self'",
            f"script-src 'self' 'nonce-{nonce}'",
            "script-src-attr 'none'",
            "style-src 'self'",
            "style-src-attr 'none'",
            (
                "img-src 'self' data: https://commons.wikimedia.org "
                "https://upload.wikimedia.org https://mortalkombat.fandom.com "
                "https://static.wikia.nocookie.net https://vignette.wikia.nocookie.net"
            ),
            "font-src 'self' data:",
            "connect-src 'self'",
            "manifest-src 'self'",
            "worker-src 'self'",
            "object-src 'none'",
            "base-uri 'self'",
            "frame-ancestors 'self'",
            "form-action 'self'",
        )
    )


def register_pwa_assets(app):
    manifest_definitions = _pwa_manifest_definitions()

    @lru_cache(maxsize=512)
    def asset_digest(filename):
        # Static files belong to one immutable release per worker. Read only
        # referenced public bundles, once, without any startup or client fetch.
        from werkzeug.security import safe_join
        path = safe_join(app.static_folder, filename)
        if path and Path(path).is_file():
            return hashlib.sha256(Path(path).read_bytes()).hexdigest()[:16]

    @app.url_defaults
    def version_static_bundle(endpoint, values):
        if endpoint == "static" and values.get("v") == app.config.get("STATIC_ASSET_VERSION"):
            filename = values.get("filename")
            if isinstance(filename, str) and filename.endswith((".css", ".js")):
                digest = asset_digest(filename)
                if digest:
                    values["content"] = digest

    @app.after_request
    def cache_current_versioned_static_assets(response):
        if (
            request.endpoint == "static"
            and response.status_code == 200
            and not (request.view_args or {}).get("filename", "").startswith("images/")
            and request.args.get("v")
            == str(app.config.get("STATIC_ASSET_VERSION") or "")
        ):
            response.headers["Cache-Control"] = (
                "public, max-age=31536000, immutable"
            )
        return response

    def send_pwa_image(filename):
        response = send_from_directory(
            app.static_folder,
            f"images/{filename}",
            mimetype="image/png",
            max_age=0,
        )
        response.headers["Cache-Control"] = "no-cache"
        return response

    def manifest_response(manifest_key):
        manifest = manifest_definitions.get(manifest_key)
        if not manifest:
            abort(404)

        response = app.response_class(
            json.dumps(manifest, indent=2),
            mimetype="application/manifest+json",
        )
        response.headers["Cache-Control"] = "no-cache"
        return response

    @app.route("/manifest.webmanifest")
    def pwa_manifest():
        return manifest_response("neoapps")

    @app.route("/manifest/<manifest_key>.webmanifest")
    def pwa_manifest_by_key(manifest_key):
        return manifest_response(str(manifest_key or "").strip().lower())

    @app.route("/service-worker.js")
    def service_worker():
        response = send_from_directory(
            app.static_folder,
            "service-worker.js",
            mimetype="application/javascript",
            max_age=0,
        )
        response.direct_passthrough = False
        response.set_data(
            response.get_data(as_text=True).replace(
                "__STATIC_ASSET_VERSION__",
                json.dumps(str(app.config["STATIC_ASSET_VERSION"])),
            )
        )
        response.headers["Cache-Control"] = "no-cache"
        response.headers["Service-Worker-Allowed"] = "/"
        return response

    @app.route("/apple-touch-icon.png")
    def apple_touch_icon():
        return send_pwa_image("icons/neoapps/pwa/apple-touch-icon.png")

    @app.route("/apple-touch-icon-precomposed.png")
    def apple_touch_icon_precomposed():
        return send_pwa_image("icons/neoapps/pwa/apple-touch-icon.png")

    @app.route("/favicon-32x32.png")
    def favicon_32():
        return send_pwa_image("icons/neoapps/favicon/favicon-32.png")

    @app.route("/favicon-16x16.png")
    def favicon_16():
        return send_pwa_image("icons/neoapps/favicon/favicon-16.png")

    @app.route("/favicon.ico")
    def favicon_ico():
        return send_pwa_image("icons/neoapps/favicon/favicon-32.png")


def _pwa_manifest_definitions():
    specs = {
        "neoapps": {
            "name": "NeoApps",
            "short_name": "NeoApps",
            "description": "NeoApps access dashboard.",
            "start_url": "/portal",
            "theme_color": "#d9362e",
            "icons": [
                _pwa_icon_src("/static/images/icons/neoapps/pwa/neoapps-icon-192.png", "192x192", "any"),
                _pwa_icon_src("/static/images/icons/neoapps/pwa/neoapps-icon-512.png", "512x512", "any"),
                _pwa_icon_src("/static/images/icons/neoapps/pwa/neoapps-maskable-192.png", "192x192", "maskable"),
                _pwa_icon_src("/static/images/icons/neoapps/pwa/neoapps-maskable-512.png", "512x512", "maskable"),
            ],
        },
        "neogateway": {
            "name": "NeoGateway",
            "short_name": "NeoGateway",
            "description": "NeoGateway operations hub.",
            "start_url": "/rfd",
            "theme_color": "#d95a1f",
            "icons": [
                _pwa_icon_src("/static/images/icons/neogateway/pwa/neogateway-icon-192.png", "192x192", "any"),
                _pwa_icon_src("/static/images/icons/neogateway/pwa/neogateway-icon-512.png", "512x512", "any"),
                _pwa_icon_src("/static/images/icons/neogateway/pwa/neogateway-maskable-512.png", "512x512", "any maskable"),
            ],
        },
        "neoraiden": {
            "name": "NeoRaiden",
            "short_name": "NeoRaiden",
            "description": "NeoRaiden God Mode — read-only operational overview.",
            "start_url": "/neoraiden",
            "theme_color": "#092038",
            "icons": [
                _pwa_icon_src("/static/images/icons/neoraiden/pwa/neoraiden-icon-192.png", "192x192", "any"),
                _pwa_icon_src("/static/images/icons/neoraiden/pwa/neoraiden-icon-512.png", "512x512", "any"),
                _pwa_icon_src("/static/images/icons/neoraiden/pwa/neoraiden-maskable-512.png", "512x512", "any maskable"),
            ],
        },
        "neostaffing": {
            "name": "NeoStaffing",
            "short_name": "NeoStaffing",
            "description": "NeoStaffing workforce planning.",
            "start_url": "/neostaffing",
            "theme_color": "#27d0c2",
            "icons": [
                _pwa_icon_src("/static/images/icons/neostaffing/pwa/neostaffing-icon-192.png", "192x192", "any"),
                _pwa_icon_src("/static/images/icons/neostaffing/pwa/neostaffing-icon-512.png", "512x512", "any"),
                _pwa_icon_src("/static/images/icons/neostaffing/pwa/neostaffing-maskable-512.png", "512x512", "any maskable"),
            ],
        },
        "neobid": {
            "name": "NeoBid",
            "short_name": "NeoBid",
            "description": "NeoBid bid tools placeholder.",
            "start_url": "/neobid",
            "theme_color": "#4db7ff",
            "icon_folder": "neobid",
        },
        "neomotherbrain": {
            "name": "NeoMotherBrain",
            "short_name": "MotherBrain",
            "description": "NeoMotherBrain operations core.",
            "start_url": "/motherbrain",
            "theme_color": "#cf6a6e",
            "icons": [
                _pwa_icon_src("/static/images/icons/neomotherbrain/pwa/neomotherbrain-icon-192.png", "192x192", "any"),
                _pwa_icon_src("/static/images/icons/neomotherbrain/pwa/neomotherbrain-icon-512.png", "512x512", "any"),
                _pwa_icon_src("/static/images/icons/neomotherbrain/pwa/neomotherbrain-maskable-512.png", "512x512", "any maskable"),
            ],
        },
        "neosektor": {
            "name": "NeoSektor",
            "short_name": "NeoSektor",
            "description": "NeoSektor ballmat operations.",
            "start_url": "/neosektor",
            "theme_color": "#b5121b",
            "icons": [
                _pwa_icon_src("/static/images/icons/neosektor/pwa/android-chrome-192x192.png", "192x192", "any"),
                _pwa_icon_src("/static/images/icons/neosektor/pwa/android-chrome-512x512.png", "512x512", "any"),
                _pwa_icon_src("/static/images/icons/neosektor/pwa/maskable-icon-192x192.png", "192x192", "maskable"),
                _pwa_icon_src("/static/images/icons/neosektor/pwa/maskable-icon-512x512.png", "512x512", "maskable"),
            ],
        },
        "neoermac": {
            "name": "NeoErmac",
            "short_name": "NeoErmac",
            "description": "NeoErmac outbound operations.",
            "start_url": "/neoermac",
            "theme_color": "#8f1826",
            "icons": [
                _pwa_icon_src("/static/images/icons/neoermac/pwa/neoermac-icon-192.png", "192x192", "any"),
                _pwa_icon_src("/static/images/icons/neoermac/pwa/neoermac-icon-512.png", "512x512", "any"),
                _pwa_icon_src("/static/images/icons/neoermac/pwa/neoermac-maskable-512.png", "512x512", "any maskable"),
            ],
        },
        "neoscorpion": {
            "name": "NeoScorpion",
            "short_name": "NeoScorpion",
            "description": "NeoScorpion fueling operations.",
            "start_url": "/neoscorpion",
            "theme_color": "#f4c21f",
            "icons": [
                _pwa_icon_src("/static/images/icons/neoscorpion/pwa/icon-192x192.png", "192x192", "any"),
                _pwa_icon_src("/static/images/icons/neoscorpion/pwa/icon-512x512.png", "512x512", "any"),
                _pwa_icon_src("/static/images/icons/neoscorpion/pwa/maskable-icon-192x192.png", "192x192", "maskable"),
                _pwa_icon_src("/static/images/icons/neoscorpion/pwa/maskable-icon-512x512.png", "512x512", "maskable"),
            ],
        },
        "reptile": {
            "name": "NeoReptile",
            "short_name": "NeoReptile",
            "description": "Ramp crew assignments.",
            "start_url": "/neoreptile",
            "theme_color": "#70e13b",
            "icon_folder": "reptile",
        },
        "subzero": {
            "name": "NeoSub-Zero",
            "short_name": "Sub-Zero",
            "description": "NeoSub-Zero aircraft pretreat operations.",
            "start_url": "/neosubzero",
            "theme_color": "#4db7ff",
            "icon_folder": "subzero",
        },
        "rain": {
            "name": "NeoRain",
            "short_name": "NeoRain",
            "description": "NeoRain load planning workspace.",
            "start_url": "/neorain",
            "theme_color": "#7f4dff",
            "icon_folder": "rain",
        },
    }

    definitions = {key: _build_pwa_manifest(key, spec) for key, spec in specs.items()}
    legacy_aliases = {
        "neoportal": "neoapps",
        "motherbrain": "neomotherbrain",
        "sektor": "neosektor",
        "ermac": "neoermac",
        "scorpion": "neoscorpion",
    }
    for alias, canonical_key in legacy_aliases.items():
        definitions[alias] = _build_pwa_manifest(alias, specs[canonical_key])

    return definitions


def _build_pwa_manifest(manifest_key, spec):
    icons = spec.get("icons")
    if icons is None:
        icon_folder = spec["icon_folder"]
        icons = [
            _pwa_icon(icon_folder, "icon_192.png", "192x192", "any"),
            _pwa_icon(icon_folder, "icon_512.png", "512x512", "any"),
        ]
        if spec.get("maskable"):
            icons.extend(
                [
                    _pwa_icon(icon_folder, "icon_maskable_192.png", "192x192", "maskable"),
                    _pwa_icon(icon_folder, "icon_maskable_512.png", "512x512", "maskable"),
                ]
            )

    return {
        "id": f"/manifest/{manifest_key}.webmanifest",
        "name": spec["name"],
        "short_name": spec["short_name"],
        "description": spec["description"],
        "start_url": spec["start_url"],
        "scope": "/",
        "display": "standalone",
        "background_color": "#050506",
        "theme_color": spec["theme_color"],
        "icons": icons,
    }


def _pwa_icon(icon_folder, filename, sizes, purpose):
    return _pwa_icon_src(f"/static/images/icons/{icon_folder}/{filename}", sizes, purpose)


def _pwa_icon_src(src, sizes, purpose):
    return {
        "src": src,
        "sizes": sizes,
        "type": "image/png",
        "purpose": purpose,
    }


def register_blueprints(app):
    from app.auth import bp as auth_bp
    from app.integrations.google_motherbrain import bp as google_motherbrain_bp
    from app.neomotherbrain import bp as neomotherbrain_bp
    from app.neonodes import bp as neonodes_bp
    from app.neonodes.neoermac import bp as neoermac_bp
    from app.neonodes.neoraiden import bp as neoraiden_bp
    from app.neonodes.neorain import bp as neorain_bp
    from app.neonodes.neosubzero import operational_blueprint as subzero_blueprint
    from app.neonodes.neosektor import bp as neosektor_bp
    from app.neonodes.neoscorpion import bp as neoscorpion_bp
    from app.neostaffing import bp as neostaffing_bp
    from app.neonodes.neoscorpion.vendor_routes import bp as scorpion_vendor_bp

    from app.neoaccounts import bp as neoaccounts_bp
    app.register_blueprint(auth_bp)
    app.register_blueprint(neoaccounts_bp)
    app.register_blueprint(google_motherbrain_bp)
    app.register_blueprint(neomotherbrain_bp)
    app.register_blueprint(neonodes_bp, url_prefix="/nodes")
    app.register_blueprint(neoermac_bp, url_prefix="/neoermac")
    app.register_blueprint(neoraiden_bp, url_prefix="/neoraiden")
    from app.neonodes.neoreptile import bp as reptile_bp
    app.register_blueprint(reptile_bp, url_prefix="/neoreptile")
    app.register_blueprint(neorain_bp, url_prefix="/neorain")
    app.register_blueprint(subzero_blueprint(), url_prefix="/neosubzero")
    app.register_blueprint(neosektor_bp, url_prefix="/neosektor")
    app.register_blueprint(neoscorpion_bp, url_prefix="/neoscorpion")
    app.register_blueprint(neostaffing_bp, url_prefix="/neostaffing")
    app.register_blueprint(scorpion_vendor_bp, url_prefix="/neoscorpion/driver")


def _fallback_chicago_datetime(utc_datetime):
    standard_local = utc_datetime - timedelta(hours=6)
    if _is_us_central_daylight_time(standard_local):
        return utc_datetime - timedelta(hours=5)
    return standard_local


def _is_us_central_daylight_time(local_datetime):
    year = local_datetime.year
    dst_start = _nth_weekday_of_month(year, 3, 6, 2).replace(hour=2)
    dst_end = _nth_weekday_of_month(year, 11, 6, 1).replace(hour=2)
    return dst_start <= local_datetime < dst_end


def _nth_weekday_of_month(year, month, weekday, nth):
    current = datetime(year, month, 1)
    while current.weekday() != weekday:
        current += timedelta(days=1)
    return current + timedelta(days=7 * (nth - 1))
