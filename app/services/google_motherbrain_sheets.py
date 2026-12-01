"""Google Sheets adapter for the locked MotherBrain workbook."""

from __future__ import annotations

from datetime import date, datetime, timedelta, timezone
import json
import math
import os
import re

from flask import current_app, has_app_context

try:
    import gspread
except ImportError:  # Production installs the declared dependency.
    gspread = None

from app.services.alp_import import _alp_utc_datetime, is_alp_header_row
from app.services.mission_identity import flight_identity
from app.services.google_motherbrain_import import (
    GOOGLE_MOTHERBRAIN_GATEWAY_CODE,
    GOOGLE_MOTHERBRAIN_SCHEMA_VERSION,
    GOOGLE_MOTHERBRAIN_SORT_NAME,
    GOOGLE_MOTHERBRAIN_TIMEZONE,
)


GOOGLE_MOTHERBRAIN_LOCKED_SPREADSHEET_ID = (
    "10Il5VRW-O3-T9RhrVPvvDphUh03vD-heMbqJwxxmyDg"
)
GOOGLE_MOTHERBRAIN_LOCKED_SPREADSHEET_TITLE = "RFD-N-sim: Mother Brain"
GOOGLE_MOTHERBRAIN_READONLY_SCOPES = (
    "https://www.googleapis.com/auth/spreadsheets.readonly",
)
GOOGLE_MOTHERBRAIN_WRITE_SCOPES = (
    "https://www.googleapis.com/auth/spreadsheets",
)
GOOGLE_SHEETS_EPOCH = datetime(1899, 12, 30)
GOOGLE_MOTHERBRAIN_RESET_PARKING_FORMULA_RANGE = "Parking Plan!BG3:BG100"

GOOGLE_MOTHERBRAIN_RANGE_SPECS = (
    ("sort_date", "Inbound!H2", 1, 1, 2),
    ("inbound_manual", "Inbound!A4:G13", 10, 7, 4),
    ("inbound_alp", "Inbound!A15:G100", 86, 7, 15),
    ("inbound_official_order", "Inbound!P4:P100", 97, 1, 4),
    ("outbound_manual", "Outbound!A4:G13", 10, 7, 4),
    ("outbound_alp", "Outbound!A15:G100", 86, 7, 15),
    ("outbound_official_order", "Outbound!P4:P100", 97, 1, 4),
    ("outbound_tail_swaps", "Outbound!W4:Z100", 97, 4, 4),
    ("parking_assignments", "Parking Plan!BG3:BH100", 98, 2, 3),
)
GOOGLE_MOTHERBRAIN_LIVE_RANGE_SPECS = (
    ("inbound", "Inbound!P4:W100", 97, ("P", "Q", "R", "S", "T", "U", "V", "W"), 4),
    (
        "outbound",
        "Outbound!P4:Z100",
        97,
        ("P", "Q", "R", "S", "T", "U", "V", "W", "X", "Y", "Z"),
        4,
    ),
)
GOOGLE_MOTHERBRAIN_LIVE_CANCELLATION_RANGES = ("Inbound!H2", "Inbound!A4:B100", "Inbound!F4:G100")


GOOGLE_MOTHERBRAIN_REQUIRED_TABS = frozenset(
    {"Inbound", "Outbound", "Parking Plan"}
)


class GoogleMotherBrainReaderError(RuntimeError):
    """A safe, user-facing Google reader failure."""

    def __init__(self, code, message, *, stage="validation", provider_status=None):
        self.code = code
        self.message = message
        self.stage = stage
        self.provider_status = provider_status
        super().__init__(message)


def google_motherbrain_reader_status(config=None):
    """Return local configuration status without making a Google API request."""
    config = config or current_app.config
    raw_credentials, credential_source = _credential_json(config)
    credentials_configured = bool(raw_credentials)
    credentials_valid = False
    service_account_email = None
    if credentials_configured:
        try:
            info = _parse_service_account_json(raw_credentials)
        except GoogleMotherBrainReaderError:
            info = None
        if info is not None:
            credentials_valid = True
            service_account_email = str(info.get("client_email") or "").strip() or None

    spreadsheet_id = str(
        config.get("GOOGLE_MOTHERBRAIN_SPREADSHEET_ID") or ""
    ).strip()
    return {
        "enabled": _as_bool(config.get("GOOGLE_MOTHERBRAIN_READER_ENABLED", False)),
        "credentials_configured": credentials_configured,
        "credentials_valid": credentials_valid,
        "credential_source": credential_source,
        "spreadsheet_id_configured": bool(spreadsheet_id),
        "spreadsheet_id_valid": (
            spreadsheet_id == GOOGLE_MOTHERBRAIN_LOCKED_SPREADSHEET_ID
        ),
        "service_account_email": service_account_email,
    }


def read_google_motherbrain_envelope(config=None, client_factory=None, now=None):
    """Read the locked workbook and build the existing schema-version-1 envelope."""
    config = config or current_app.config
    credentials, spreadsheet_id = _configured_reader_inputs(config)
    client = client_factory(credentials) if client_factory else _create_gspread_client(credentials, config)
    spreadsheet = _google_call(
        "open_spreadsheet",
        lambda: client.open_by_key(spreadsheet_id),
    )
    metadata = _google_call(
        "read_metadata",
        lambda: spreadsheet.fetch_sheet_metadata(
            params={"includeGridData": False}
        ),
    )
    title, timezone_name = _validate_workbook_metadata(metadata)

    ranges = [spec[1] for spec in GOOGLE_MOTHERBRAIN_RANGE_SPECS]
    raw_response = _google_call(
        "read_raw_ranges",
        lambda: spreadsheet.values_batch_get(
            ranges,
            params={
                "valueRenderOption": "UNFORMATTED_VALUE",
                "dateTimeRenderOption": "SERIAL_NUMBER",
                "majorDimension": "ROWS",
            },
        ),
    )
    formatted_response = _google_call(
        "read_formatted_ranges",
        lambda: spreadsheet.values_batch_get(
            ranges,
            params={
                "valueRenderOption": "FORMATTED_VALUE",
                "dateTimeRenderOption": "FORMATTED_STRING",
                "majorDimension": "ROWS",
            },
        ),
    )
    raw_ranges = _range_values(raw_response)
    formatted_ranges = _range_values(formatted_response)

    raw_by_key = {}
    formatted_by_key = {}
    for index, (key, _a1, row_count, column_count, _start_row) in enumerate(
        GOOGLE_MOTHERBRAIN_RANGE_SPECS
    ):
        raw_by_key[key] = _padded_rows(
            raw_ranges[index], row_count, column_count
        )
        formatted_by_key[key] = _padded_rows(
            formatted_ranges[index], row_count, column_count
        )

    sort_date = _required_google_date(
        raw_by_key["sort_date"][0][0],
        formatted_by_key["sort_date"][0][0],
        "Inbound H2 sort date",
    )
    snapshot = {
        "inbound": {
            "manual_rows": _flight_rows(
                raw_by_key["inbound_manual"],
                formatted_by_key["inbound_manual"],
                start_row=4,
                airport_key="origin",
                row_type="manual",
            ),
            "alp_rows": _flight_rows(
                raw_by_key["inbound_alp"],
                formatted_by_key["inbound_alp"],
                start_row=15,
                airport_key="origin",
                row_type="alp",
            ),
            "official_order": _official_order(
                formatted_by_key["inbound_official_order"]
            ),
        },
        "outbound": {
            "manual_rows": _flight_rows(
                raw_by_key["outbound_manual"],
                formatted_by_key["outbound_manual"],
                start_row=4,
                airport_key="destination",
                row_type="manual",
            ),
            "alp_rows": _flight_rows(
                raw_by_key["outbound_alp"],
                formatted_by_key["outbound_alp"],
                start_row=15,
                airport_key="destination",
                row_type="alp",
            ),
            "official_order": _official_order(
                formatted_by_key["outbound_official_order"]
            ),
            "tail_swaps": _tail_swaps(
                formatted_by_key["outbound_tail_swaps"], start_row=4
            ),
        },
        "parking": {
            "assignments": _parking_assignments(
                formatted_by_key["parking_assignments"]
            ),
        },
    }
    submitted_at = now or datetime.now(timezone.utc)
    if submitted_at.tzinfo is None:
        submitted_at = submitted_at.replace(tzinfo=timezone.utc)
    return {
        "schema_version": GOOGLE_MOTHERBRAIN_SCHEMA_VERSION,
        "spreadsheet_id": spreadsheet_id,
        "spreadsheet_title": title,
        "gateway_code": GOOGLE_MOTHERBRAIN_GATEWAY_CODE,
        "sort_name": GOOGLE_MOTHERBRAIN_SORT_NAME,
        "sort_date": sort_date,
        "timezone": timezone_name,
        "submitted_at": submitted_at.astimezone(timezone.utc)
        .replace(microsecond=0)
        .isoformat()
        .replace("+00:00", "Z"),
        "snapshot": snapshot,
    }


def read_google_motherbrain_live_rows(config=None, client_factory=None, *, expected_sort_date=None):
    """Read only the live mission ranges required by the server poll executor."""
    config = config or current_app.config
    credentials, spreadsheet_id = _configured_reader_inputs(config)
    client = client_factory(credentials) if client_factory else _create_gspread_client(credentials, config)
    if client_factory is None:
        from app.services.google_diagnostic_transport import observe_google_transfer
        observe_google_transfer(client, 'motherbrain_missions')
    ranges = [spec[1] for spec in GOOGLE_MOTHERBRAIN_LIVE_RANGE_SPECS]
    ranges.extend(GOOGLE_MOTHERBRAIN_LIVE_CANCELLATION_RANGES)
    params = {"valueRenderOption": "FORMATTED_VALUE", "dateTimeRenderOption": "FORMATTED_STRING",
              "majorDimension": "ROWS"}
    try:
        if hasattr(client, "http_client"):
            # Spreadsheet.open_by_key fetches metadata. This read uses only the
            # configured spreadsheet ID and ranges, both enforced by batchGet.
            response = _google_call("read_live_ranges", lambda: client.http_client.values_batch_get(
                spreadsheet_id, ranges, params=params))
        else:
            # Compatibility with existing injected spreadsheet-level adapters.
            spreadsheet = _google_call("open_spreadsheet", lambda: client.open_by_key(spreadsheet_id))
            response = _google_call("read_live_ranges", lambda: spreadsheet.values_batch_get(ranges, params=params))
    finally:
        if client_factory is None:
            from app.services.google_diagnostic_transport import close_google_clients
            close_google_clients([client])
    range_values = _range_values(response, ranges)
    live_rows = {}
    for index, (key, _a1, row_count, columns, start_row) in enumerate(
        GOOGLE_MOTHERBRAIN_LIVE_RANGE_SPECS
    ):
        padded = _padded_rows(range_values[index], row_count, len(columns))
        source_sheet = "Inbound" if key == "inbound" else "Outbound"
        live_rows[f"{key}_rows"] = _live_rows(
            padded,
            source_sheet=source_sheet,
            columns=columns,
            start_row=start_row,
        )
    date_cells, identities, statuses = range_values[-3:]
    sort_date = _live_source_date(_padded_rows(date_cells, 1, 1)[0][0])
    if expected_sort_date is not None and sort_date != expected_sort_date:
        raise GoogleMotherBrainReaderError(
            "invalid_date", "The Google workbook date does not match the selected operational Sort.",
        )
    live_rows["inbound_source_sort_date"] = sort_date
    live_rows["inbound_source_cancellations"] = _live_inbound_source_cancellations(
        sort_date, identities, statuses, live_rows["inbound_rows"],
    )
    return live_rows


def _live_source_date(value):
    text = str(value or "").strip()
    for pattern in ("%Y-%m-%d", "%m-%d-%Y", "%m/%d/%Y", "%d-%b-%Y", "%d-%b-%y"):
        try:
            return datetime.strptime(text, pattern).date()
        except ValueError:
            continue
    return None


def _live_inbound_source_cancellations(sort_date, identities, statuses, official_rows):
    if sort_date is None:
        return []
    # P:W omits some CNL flights. Supplement only identities absent from
    # that official projection, which remains authoritative on reopening.
    official = {flight_identity(row["P"]) for row in official_rows}
    candidates = {}
    for row_no, ((raw_date, flight), (status, raw_time)) in enumerate(zip(
        _padded_rows(identities, 97, 2), _padded_rows(statuses, 97, 2),
    ), start=4):
        flight = str(flight or "").strip().upper()
        if not re.fullmatch(r"(?:UPS|5X)?[0-9]+", flight):
            continue
        try:
            scheduled_utc = _alp_utc_datetime(raw_date, raw_time)
        except ValueError:
            continue
        if scheduled_utc.date() not in (sort_date, sort_date + timedelta(days=1)):
            continue
        key = flight_identity(flight)
        if key not in official:
            candidates.setdefault(key, []).append((row_no, flight, str(status or "").strip().upper(), scheduled_utc))
    return [
        {"source_sheet": "Inbound source", "sheet_row": row_no, "P": flight, "W": status,
         "source_scheduled_utc": scheduled_utc}
        for rows in candidates.values() if len(rows) == 1
        for row_no, flight, status, scheduled_utc in rows if status in {"CNL", "CANCELLED", "CANCELED", "CANX"}
    ]


def read_google_motherbrain_reset_parking_formulas(config=None, client_factory=None):
    """Read only the helper formulas used to build a future reset plan."""
    config = config or current_app.config
    credentials, spreadsheet_id = _configured_reader_inputs(config)
    client = client_factory(credentials) if client_factory else _create_gspread_client(credentials, config)
    spreadsheet = _google_call(
        "open_spreadsheet",
        lambda: client.open_by_key(spreadsheet_id),
    )
    metadata = _google_call(
        "read_metadata",
        lambda: spreadsheet.fetch_sheet_metadata(
            params={"includeGridData": False}
        ),
    )
    _validate_workbook_metadata(metadata)
    response = _google_call(
        "read_reset_parking_formulas",
        lambda: spreadsheet.values_batch_get(
            [GOOGLE_MOTHERBRAIN_RESET_PARKING_FORMULA_RANGE],
            params={
                "valueRenderOption": "FORMULA",
                "dateTimeRenderOption": "FORMATTED_STRING",
                "majorDimension": "ROWS",
            },
        ),
    )
    values = _range_values(
        response,
        (("parking_reset_formulas", GOOGLE_MOTHERBRAIN_RESET_PARKING_FORMULA_RANGE, 98, 1, 3),),
    )
    return _padded_rows(values[0], 98, 1)


def _clear_google_motherbrain_reset_ranges(
    clear_ranges,
    config=None,
    client_factory=None,
):
    """Explicitly clear an already validated reset plan in the locked workbook.

    No caller invokes this during startup, polling, or normal requests. It is
    retained as the future execution primitive for an approved reset workflow.
    """
    normalized_ranges = tuple(
        str(value or "").strip() for value in clear_ranges if str(value or "").strip()
    )
    if not normalized_ranges:
        return normalized_ranges

    config = config or current_app.config
    credentials, spreadsheet_id = _configured_reader_inputs(config)
    client = client_factory(credentials) if client_factory else _create_gspread_writer(credentials, config)
    spreadsheet = _google_call(
        "open_spreadsheet",
        lambda: client.open_by_key(spreadsheet_id),
    )
    metadata = _google_call(
        "read_metadata",
        lambda: spreadsheet.fetch_sheet_metadata(
            params={"includeGridData": False}
        ),
    )
    _validate_workbook_metadata(metadata)
    _google_call(
        "clear_reset_ranges",
        lambda: spreadsheet.values_batch_clear(list(normalized_ranges)),
    )
    return normalized_ranges


def _create_gspread_client(credentials, config=None, *, http_client=None):
    return _create_gspread(credentials, GOOGLE_MOTHERBRAIN_READONLY_SCOPES, config, http_client=http_client)


def _create_gspread_writer(credentials, config=None, *, http_client=None):
    return _create_gspread(credentials, GOOGLE_MOTHERBRAIN_WRITE_SCOPES, config,
                           **({'http_client': http_client} if http_client is not None else {}))


def _sheets_request_timeout(config=None):
    config = config if config is not None else (current_app.config if has_app_context() else {})
    try:
        value = float(config.get("GOOGLE_SHEETS_REQUEST_TIMEOUT_SECONDS", 5))
    except (TypeError, ValueError):
        return 5.0
    return value if math.isfinite(value) and value > 0 else 5.0


def _create_gspread(credentials, scopes, config, *, http_client=None):
    if gspread is None:
        kind = "writer" if scopes == GOOGLE_MOTHERBRAIN_WRITE_SCOPES else "reader"
        raise GoogleMotherBrainReaderError(
            f"{kind}_unavailable",
            f"The Google Sheets {kind} is unavailable.",
        )
    client = None
    try:
        client = gspread.service_account_from_dict(
            credentials,
            scopes=scopes,
            **({'http_client': http_client} if http_client is not None else {}),
        )
        # gspread's standard HTTPClient forwards this to session.request for
        # every API call (including open_by_key metadata). No retry client.
        client.set_timeout(_sheets_request_timeout(config))
        return client
    except Exception as exc:
        if client is not None:
            from app.services.google_diagnostic_transport import close_google_clients
            close_google_clients([client])
        raise GoogleMotherBrainReaderError(
            "invalid_credentials",
            "Google service-account credentials are invalid.",
        ) from exc


def _credential_json(config):
    dedicated = config.get("GOOGLE_MOTHERBRAIN_SERVICE_ACCOUNT_JSON")
    if dedicated is None:
        dedicated = os.environ.get("GOOGLE_MOTHERBRAIN_SERVICE_ACCOUNT_JSON")
    if isinstance(dedicated, str) and dedicated.strip():
        return dedicated.strip(), "dedicated"

    fallback = config.get("GOOGLE_SERVICE_ACCOUNT_JSON")
    if fallback is None:
        fallback = os.environ.get("GOOGLE_SERVICE_ACCOUNT_JSON")
    if isinstance(fallback, str) and fallback.strip():
        return fallback.strip(), "fallback"
    return None, None


def _configured_reader_inputs(config):
    status = google_motherbrain_reader_status(config)
    if not status["enabled"]:
        raise GoogleMotherBrainReaderError(
            "reader_disabled",
            "Google reader is disabled.",
        )
    if not status["credentials_configured"]:
        raise GoogleMotherBrainReaderError(
            "missing_credentials",
            "Google service-account credentials are not configured.",
        )
    if not status["credentials_valid"]:
        raise GoogleMotherBrainReaderError(
            "invalid_credentials",
            "Google service-account credentials are invalid.",
        )
    if not status["spreadsheet_id_configured"]:
        raise GoogleMotherBrainReaderError(
            "missing_spreadsheet_id",
            "The Google MotherBrain spreadsheet ID is not configured.",
        )
    if not status["spreadsheet_id_valid"]:
        raise GoogleMotherBrainReaderError(
            "invalid_spreadsheet_id",
            "The configured spreadsheet ID does not match the locked MotherBrain workbook.",
        )

    raw_credentials, _credential_source = _credential_json(config)
    return (
        _parse_service_account_json(raw_credentials),
        str(config["GOOGLE_MOTHERBRAIN_SPREADSHEET_ID"]).strip(),
    )


def _parse_service_account_json(raw_credentials):
    try:
        parsed = json.loads(raw_credentials)
    except (TypeError, json.JSONDecodeError):
        raise GoogleMotherBrainReaderError(
            "invalid_credentials",
            "Google service-account credentials are invalid.",
        ) from None
    if not isinstance(parsed, dict):
        raise GoogleMotherBrainReaderError(
            "invalid_credentials",
            "Google service-account credentials are invalid.",
        )
    required = ("client_email", "private_key", "token_uri")
    if any(
        not isinstance(parsed.get(key), str) or not parsed[key].strip()
        for key in required
    ):
        raise GoogleMotherBrainReaderError(
            "invalid_credentials",
            "Google service-account credentials are invalid.",
        )
    parsed = dict(parsed)
    parsed["private_key"] = parsed["private_key"].replace("\\n", "\n")
    return parsed


def _validate_workbook_metadata(metadata):
    properties = metadata.get("properties") if isinstance(metadata, dict) else None
    if not isinstance(properties, dict):
        raise GoogleMotherBrainReaderError(
            "invalid_workbook",
            "Google did not return valid workbook metadata.",
        )
    title = str(properties.get("title") or "").strip()
    if title != GOOGLE_MOTHERBRAIN_LOCKED_SPREADSHEET_TITLE:
        raise GoogleMotherBrainReaderError(
            "wrong_spreadsheet_title",
            "The Google workbook title does not match the locked MotherBrain workbook.",
        )
    timezone_name = str(properties.get("timeZone") or "").strip()
    if timezone_name != GOOGLE_MOTHERBRAIN_TIMEZONE:
        raise GoogleMotherBrainReaderError(
            "wrong_spreadsheet_timezone",
            "The Google workbook timezone must be America/Chicago.",
        )
    sheets = metadata.get("sheets")
    tab_names = {
        str((sheet.get("properties") or {}).get("title") or "").strip()
        for sheet in sheets or []
        if isinstance(sheet, dict)
    }
    missing_tabs = sorted(GOOGLE_MOTHERBRAIN_REQUIRED_TABS - tab_names)
    if missing_tabs:
        raise GoogleMotherBrainReaderError(
            "missing_sheet_tab",
            f"The Google workbook is missing the required {missing_tabs[0]} tab.",
        )
    return title, timezone_name


def _range_values(response, range_specs=GOOGLE_MOTHERBRAIN_RANGE_SPECS):
    value_ranges = response.get("valueRanges") if isinstance(response, dict) else None
    if not isinstance(value_ranges, list) or len(value_ranges) != len(range_specs):
        raise GoogleMotherBrainReaderError(
            "missing_sheet_range",
            "Google did not return every required MotherBrain range.",
        )
    values = []
    for value_range in value_ranges:
        if not isinstance(value_range, dict):
            raise GoogleMotherBrainReaderError(
                "missing_sheet_range",
                "Google did not return every required MotherBrain range.",
            )
        rows = value_range.get("values", [])
        if not isinstance(rows, list):
            raise GoogleMotherBrainReaderError(
                "missing_sheet_range",
                "Google returned an invalid MotherBrain range.",
            )
        values.append(rows)
    return values


def _live_rows(padded_rows, *, source_sheet, columns, start_row):
    rows = []
    for offset, cells in enumerate(padded_rows):
        values = [str(value or "").strip() for value in cells]
        if not any(values):
            continue
        row = {
            "source_sheet": source_sheet,
            "sheet_row": start_row + offset,
        }
        for column, value in zip(columns, values):
            row[column] = value
        rows.append(row)
    return rows


def _padded_rows(rows, row_count, column_count):
    padded = []
    for row_index in range(row_count):
        source = (
            rows[row_index]
            if row_index < len(rows) and isinstance(rows[row_index], list)
            else []
        )
        padded.append(
            [
                source[column] if column < len(source) else ""
                for column in range(column_count)
            ]
        )
    return padded


def _flight_rows(raw_rows, formatted_rows, start_row, airport_key, row_type):
    results = []
    for offset, displayed_row in enumerate(formatted_rows):
        displayed = [_trim(value) for value in displayed_row]
        if row_type == "alp" and is_alp_header_row(displayed):
            continue
        flight_number = displayed[1]
        tail_number = displayed[3]
        status = displayed[5]
        cancelled = status.upper() in {"CNL", "CANCELLED"}
        include = (
            bool(tail_number or (cancelled and flight_number))
            if row_type == "manual"
            else any(displayed[1:7])
        )
        if not include:
            continue
        row = {
            "sheet_row": start_row + offset,
            "date": _optional_google_date(
                raw_rows[offset][0],
                displayed_row[0],
                f"Google row {start_row + offset} date",
            ),
            "flight_number": flight_number,
            airport_key: displayed[2],
            "tail_number": tail_number,
            "parking": displayed[4],
            "status": status,
            "time": displayed[6],
        }
        results.append(row)
    return results


def _official_order(rows):
    return [value for value in (_trim(row[0]) for row in rows) if value]


def _tail_swaps(rows, start_row):
    results = []
    for offset, row in enumerate(rows):
        values = [_trim(value) for value in row]
        if not values[2] and not values[3]:
            continue
        results.append(
            {
                "sheet_row": start_row + offset,
                "flight_number": values[0],
                "destination": values[1],
                "new_tail": values[2],
                "scorpion_unlock": values[3],
            }
        )
    return results


def _parking_assignments(rows):
    results = []
    for row in rows:
        tail_number = _trim(row[0])
        if tail_number:
            results.append(
                {
                    "tail_number": tail_number,
                    "position": _trim(row[1]),
                }
            )
    return results


def _required_google_date(raw_value, displayed_value, field_name):
    formatted = _optional_google_date(raw_value, displayed_value, field_name)
    if not formatted:
        raise GoogleMotherBrainReaderError(
            "invalid_date",
            f"{field_name} is required.",
        )
    return formatted


def _optional_google_date(raw_value, displayed_value, field_name):
    if isinstance(raw_value, datetime):
        return raw_value.date().isoformat()
    if isinstance(raw_value, date):
        return raw_value.isoformat()
    if isinstance(raw_value, (int, float)) and not isinstance(raw_value, bool):
        try:
            return (
                GOOGLE_SHEETS_EPOCH + timedelta(days=float(raw_value))
            ).date().isoformat()
        except (OverflowError, TypeError, ValueError):
            pass
    raw_text = _trim(raw_value)
    displayed_text = _trim(displayed_value)
    if not raw_text and not displayed_text:
        return ""
    for candidate in (raw_text, displayed_text):
        if re.fullmatch(r"\d{4}-\d{2}-\d{2}", candidate):
            try:
                return date.fromisoformat(candidate).isoformat()
            except ValueError:
                break
    raise GoogleMotherBrainReaderError(
        "invalid_date",
        f"{field_name} is invalid.",
    )


def _google_call(action, callback):
    try:
        return callback()
    except GoogleMotherBrainReaderError:
        raise
    except Exception as exc:
        response = getattr(exc, "response", None)
        status_code = getattr(response, "status_code", None)
        exception_name = type(exc).__name__.lower()
        if (status_code in {401, 403} or exception_name in {"spreadsheetnotfound", "permissionerror"}
                or (action == "read_live_ranges" and status_code == 404)):
            message = (
                "The locked Google workbook was not found or is not shared "
                "with the configured service account as Viewer."
            )
            code = "spreadsheet_access_denied"
        elif isinstance(exc, TimeoutError) or "timeout" in exception_name:
            message = "Google Sheets did not respond before the request timed out."
            code = "google_timeout"
        elif status_code == 429:
            message = "Google Sheets rate limit reached; the next scheduled poll will retry."
            code = "google_rate_limited"
        elif isinstance(status_code, int) and 500 <= status_code <= 599:
            message = "Google Sheets is temporarily unavailable."
            code = "google_server_failure"
        elif "connection" in exception_name or "transport" in exception_name:
            message = "The Google connection could not be completed."
            code = "google_connection_failure"
        elif "refresherror" in exception_name:
            message = "Google service-account authentication failed."
            code = "google_authentication_failed"
        else:
            message = "Google Sheets could not be read. Please try again."
            code = "google_api_failure"
        # gspread wraps APIError in PermissionError/SpreadsheetNotFound.
        # Preserve the status from that cause, never its body or exception text.
        cause_response = getattr(getattr(exc, '__cause__', None), 'response', None)
        status_code = status_code or getattr(cause_response, 'status_code', None)
        raise GoogleMotherBrainReaderError(
            code, message, stage=action,
            provider_status=status_code if isinstance(status_code, int) else None,
        ) from exc


def safe_poll_failure(error):
    """Bounded diagnostics containing only our enums; no provider text/data."""
    codes = {'spreadsheet_access_denied', 'google_timeout', 'google_rate_limited',
        'google_server_failure', 'google_connection_failure', 'google_authentication_failed',
        'google_api_failure', 'invalid_credentials', 'missing_credentials', 'reader_disabled',
        'missing_spreadsheet_id', 'invalid_spreadsheet_id', 'invalid_ranges', 'invalid_date',
        'invalid_workbook', 'wrong_spreadsheet_title', 'wrong_spreadsheet_timezone',
        'missing_sheet_tab', 'missing_sheet_range', 'reader_unavailable'}
    stages = {'open_spreadsheet', 'read_live_ranges', 'read_raw_ranges', 'read_formatted_ranges',
        'read_metadata', 'validation'}
    code = getattr(error, 'code', None)
    stage = getattr(error, 'stage', None)
    status = getattr(error, 'provider_status', None)
    return dict(code=code if code in codes else 'poll_failure',
        stage=stage if stage in stages else 'application',
        provider_status=status if type(status) is int and 100 <= status <= 599 else None)


def _trim(value):
    return str(value if value is not None else "").strip()


def _as_bool(value):
    if isinstance(value, bool):
        return value
    return str(value or "").strip().lower() in {"1", "true", "yes", "on"}
