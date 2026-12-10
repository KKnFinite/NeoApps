from sqlalchemy import inspect, text
from sqlalchemy.engine import Connection

from app.extensions import db
from app.services.neorain_delay_info_schema import sync_neorain_delay_info_schema


LOCAL_SQLITE_GATEWAY_COLUMNS = {
    "sort_date_operations": "gateway_id",
    "master_flight_schedules": "gateway_id",
    "crews": "gateway_id",
}

LOCAL_SQLITE_OPTIONAL_COLUMNS = {
    "neorain_fuel_review_acknowledgements": {"evidence": "JSON"},
    "fuel_driver_identities": {"account_type": "VARCHAR(24)"},
    "neoscorpion_sort_fuelers": {
        "on_break": "BOOLEAN NOT NULL DEFAULT FALSE",
        "on_deice": "BOOLEAN NOT NULL DEFAULT FALSE",
    },
    "neorain_operational_settings": {"default_planned_fph": "INTEGER NOT NULL DEFAULT 75000"},
    "neoscorpion_pending_uplifts": {"plan_kind": "VARCHAR(16) NOT NULL DEFAULT 'uplift'", "handoff_snapshot": "JSON"},
    "neoscorpion_dispatch_preferences": {
        "board_truck_cards_collapsed": "BOOLEAN NOT NULL DEFAULT FALSE",
        "statistics_collapsed": "BOOLEAN NOT NULL DEFAULT FALSE",
        "truck_cards_collapsed": "BOOLEAN NOT NULL DEFAULT 0",
        "spear_data_collapsed": "BOOLEAN NOT NULL DEFAULT 0",
    },
    'neoscorpion_fuel_trucks': {'availability_history': 'JSON'},
    'neoscorpion_truck_drivers': {'manual_name': "VARCHAR(120) NOT NULL DEFAULT ''"},
    "neoscorpion_sort_trucks": {
        "top_off_sent_at_utc": "DATETIME",
        "inventory_verified": "BOOLEAN NOT NULL DEFAULT 1",
        "inventory_epoch": "INTEGER NOT NULL DEFAULT 0",
        "inventory_pending_epoch": "INTEGER",
        "availability_history": "JSON",
    },
    "neosektor_sort_states": {
        "back_pickup_mask": "INTEGER NOT NULL DEFAULT 0",
        "stop_sign": "BOOLEAN NOT NULL DEFAULT FALSE",
        "stop_sign_version": "INTEGER NOT NULL DEFAULT 0",
        "cut_discharge": "BOOLEAN NOT NULL DEFAULT FALSE",
        "discharge_auto_fired": "BOOLEAN NOT NULL DEFAULT FALSE",
    },
    "neosektor_ballmat_counts": {
        "mode_version": "INTEGER NOT NULL DEFAULT 0",
        "pending_mode": "INTEGER",
        "mode_request_version": "INTEGER NOT NULL DEFAULT 0",
        "spotter_mode": "INTEGER NOT NULL DEFAULT 1",
        "right_first": "INTEGER NOT NULL DEFAULT 0",
        "right_second": "INTEGER NOT NULL DEFAULT 0",
        "right_open": "INTEGER NOT NULL DEFAULT 0",
    },
    "users": {
        "email": "VARCHAR(255)",
        "first_name": "VARCHAR(80)",
        "last_name": "VARCHAR(80)",
        "full_name": "VARCHAR(160)",
        "employee_id": "VARCHAR(80)",
        "supervisor_name": "VARCHAR(160)",
        "work_area": "VARCHAR(160)",
        "is_management": "BOOLEAN DEFAULT 0",
        "management_level": "VARCHAR(40)",
        "access_reason": "TEXT",
        "email_verified_at": "DATETIME",
        "password_reset_required": "BOOLEAN DEFAULT 0",
        "password_policy_update_required": "BOOLEAN DEFAULT 0",
        "auth_session_version": "INTEGER NOT NULL DEFAULT 1",
        "password_changed_at": "DATETIME",
        "temporary_password_expires_at": "DATETIME",
        "last_password_reset_by_user_id": "INTEGER",
        "last_password_reset_at": "DATETIME",
        "last_password_reset_reason": "TEXT",
    },
    "gateway_memberships": {
        "approved_by_user_id": "INTEGER",
        "approved_at": "DATETIME",
        "approval_notes": "TEXT",
        "denied_by_user_id": "INTEGER",
        "denied_at": "DATETIME",
        "denial_notes": "TEXT",
        "approval_email_sent_at": "DATETIME",
    },
    "sort_date_missions": {
        "master_retirement": "JSON",
        "master_template": "JSON",
        "arrival_status": "VARCHAR(32)",
        "wave": "VARCHAR(16)",
        "actual_pure_pull_time_local": "TIME",
        "mix_pull_time_local": "TIME",
        "actual_mix_pull_time_local": "TIME",
        "api_status": "VARCHAR(32)",
        "api_status_raw": "VARCHAR(120)",
        "api_runway_time_utc": "DATETIME",
        "api_assumed_arrived_time_utc": "DATETIME",
        "api_aircraft_model": "VARCHAR(120)",
        "api_last_seen_at_utc": "DATETIME",
        "api_added_current_sort_only": "BOOLEAN DEFAULT 0",
        "elmac_completed_at_utc": "DATETIME",
        "elmac_completed_source": "VARCHAR(32) NOT NULL DEFAULT 'unknown'",
        "ramp_load_completed_source": "VARCHAR(32) NOT NULL DEFAULT 'unknown'",
        "crew_load_completed_source": "VARCHAR(32) NOT NULL DEFAULT 'unknown'",
        "late_metrics_included_override": "BOOLEAN",
        "load_planner_person_id": "INTEGER",
        "planner_assignment_version": "INTEGER NOT NULL DEFAULT 0",
    },
    "sort_date_operations": {
        "mission_removals": "JSON",
        "ramp_staffing_observation": "JSON",
        "first_wave_window_minutes": "INTEGER",
        "second_wave_window_minutes": "INTEGER",
        "flight_api_last_attempted_poll_at_utc": "DATETIME",
        "flight_api_last_successful_poll_at_utc": "DATETIME",
        "flight_api_last_failed_poll_at_utc": "DATETIME",
        "flight_api_last_poll_status": "VARCHAR(32) DEFAULT ''",
        "flight_api_last_poll_summary": "VARCHAR(255) DEFAULT ''",
        "flight_api_next_auto_poll_eligible_at_utc": "DATETIME",
        "flight_api_auto_poll_in_progress_at_utc": "DATETIME",
        "flight_api_auto_poll_lock_token": "VARCHAR(64) DEFAULT ''",
        "flight_api_last_poll_snapshot_json": "TEXT",
    },
    "neosektor_wave_states": {
        "all_up_started_at": "DATETIME",
    },
    "neosektor_operational_settings": {
        "bay_priority_order": "VARCHAR(32) NOT NULL DEFAULT '5,4,3,2,1'",
        "google_sheets_compat_enabled": "BOOLEAN NOT NULL DEFAULT 0",
        "last_google_read_at_utc": "DATETIME",
        "integration_mode": "VARCHAR(40) NOT NULL DEFAULT 'google_primary'",
        "google_mirror_writes_enabled": "BOOLEAN NOT NULL DEFAULT 0",
        "google_mirror_sync_needed": "BOOLEAN NOT NULL DEFAULT 0",
        "google_mirror_last_error": "VARCHAR(255)",
        "google_mirror_failed_at_utc": "DATETIME",
    },
    "motherbrain_google_integration_settings": {
        "ramp_staffing_reads_enabled": "BOOLEAN NOT NULL DEFAULT 0",
        "rain_mirror_writes_enabled": "BOOLEAN NOT NULL DEFAULT 0",
        "rain_integration_mode": (
            "VARCHAR(40) NOT NULL DEFAULT 'google_primary'"
        ),
        "rain_fuel_data_source": "VARCHAR(16) NOT NULL DEFAULT 'google'",
    },
    "master_flight_schedules": {
        "deleted_at": "TIMESTAMP",
        "aircraft_type": "VARCHAR(16)",
        "wave": "VARCHAR(16)",
        "mix_pull_time_local": "TIME",
        "load_planner_person_id": "INTEGER",
        "planner_assignment_version": "INTEGER NOT NULL DEFAULT 0",
    },
    "neoermac_door_pulls": {
        "sort_date_operation_id": "INTEGER",
        "sort_date_mission_id": "INTEGER",
        "actual_pure_pull_time_local": "TIME",
        "no_pure_pull": "BOOLEAN NOT NULL DEFAULT 0",
        "actual_mix_pull_time_local": "TIME",
        "no_mix_pull": "BOOLEAN NOT NULL DEFAULT 0",
        "created_at": "DATETIME",
        "updated_at": "DATETIME",
    },
    "neoermac_building_lineups": {
        "flight_assignments": "JSON",
        "east_destination_1_slot_2": "VARCHAR(8)",
        "east_destination_2_slot_2": "VARCHAR(8)",
        "west_destination_1_slot_2": "VARCHAR(8)",
        "west_destination_2_slot_2": "VARCHAR(8)",
    },
    "sort_timeline_settings": {
        "units_per_poll": "INTEGER DEFAULT 2",
        "taxi_to_ramp_minutes": "INTEGER DEFAULT 10",
        "minimum_auto_poll_interval_minutes": "INTEGER DEFAULT 10",
    },
    "sort_timeline_sort_settings": {
        "planning_start_local": "TIME",
        "google_polling_start_local": "TIME",
        "google_polling_end_local": "TIME",
    },
    "sort_timeline_usage_counters": {
        "units_consumed": "INTEGER DEFAULT 0",
    },
    "staffing_work_assignments": {
        "active": "BOOLEAN DEFAULT 1",
        "effective_date": "DATE",
    },
    "staffing_people": {
        "employee_status": "VARCHAR(24)",
        "shift_flow_version": "INTEGER NOT NULL DEFAULT 0",
    },
    "staffing_leadership_assignments": {
        "active": "BOOLEAN DEFAULT 1",
    },
    "staffing_daily_attendance": {
        "sort_date_operation_id": "INTEGER",
        "department_unit_id": "INTEGER",
        "operation_unit_id": "INTEGER",
    },
    "sort_date_tail_states": {
        "operational_status": "VARCHAR(16) DEFAULT 'normal'",
        "is_out_of_service": "BOOLEAN DEFAULT 0",
    },
    "motherbrain_alerts": {
        "alert_key": "VARCHAR(160) DEFAULT ''",
        "sort_date_operation_id": "INTEGER",
    },
    "motherbrain_parking_settings": {
        "preferred_max_per_ramp": "INTEGER",
        "inbound_same_ramp_spacing_minutes": "INTEGER DEFAULT 5",
        "prevent_767_adjacent_to_a300": "BOOLEAN NOT NULL DEFAULT 1",
        "force_767_to_position_4_8": "BOOLEAN NOT NULL DEFAULT 1",
        "prevent_a300_in_position_5": "BOOLEAN NOT NULL DEFAULT 1",
    },
    "neoermac_uld_requests": {
        "sort_date_operation_id": "INTEGER",
        "requested_by_user_id": "INTEGER",
    },
    "neosektor_uld_on_the_way_events": {
        "sort_date_operation_id": "INTEGER",
        "requested_by_user_id": "INTEGER",
    },
    "neorain_google_fuel_values": {"center_version": "INTEGER NOT NULL DEFAULT 0"},
    "neoscorpion_fuel_work_states": {
        "rain_fob_evidence_version": "INTEGER NOT NULL DEFAULT 0",
        "target_frozen": "BOOLEAN NOT NULL DEFAULT FALSE",
        "continuation_review_reason": "TEXT",
        "fueler_submitted_at_utc": "DATETIME",
        "fueler_submitted_by_user_id": "INTEGER",
        "fueler_submission_evidence": "VARCHAR(64)",
        "fueler_submission_version": "INTEGER NOT NULL DEFAULT 0",
        "notes": "TEXT",
        "visit_number": "INTEGER",
        "actuals_received_at_utc": "DATETIME",
        "preparation_received_at_utc": "DATETIME",
        "completion_ready_at_utc": "DATETIME",
        "off_inventory_epoch": "INTEGER",
        "performance_context": "JSON",
        "physical_sequence_number": "INTEGER",
        "physical_cycle_number": "INTEGER",
        "physical_cycle_type": "VARCHAR(16)",
        "physical_truck_id": "INTEGER REFERENCES neoscorpion_fuel_trucks(id)",
        "physical_fueler_user_id": "INTEGER REFERENCES users(id)",
        "physical_required_fuel_lbs": "INTEGER",
        "physical_transfer_gallons": "INTEGER",
        "physical_finalized_at_utc": "TIMESTAMP",
        "physical_finalized_by_user_id": "INTEGER REFERENCES users(id)",
        "physical_transfer_review": "BOOLEAN NOT NULL DEFAULT FALSE",
        "confirmed_on_at_utc": "DATETIME",
        "manual_on_at_utc": "DATETIME",
        "manual_on_by_user_id": "INTEGER",
        "manual_on_truck_id": "INTEGER",
        "manual_on_cycle_number": "INTEGER",
        "apu_running": "BOOLEAN",
        "apu_confirmed_at_utc": "DATETIME",
        "apu_allowance_lbs": "INTEGER",
        "automatic_apu_allowance_lbs": "INTEGER",
        "apu_override_enabled": "BOOLEAN NOT NULL DEFAULT 0",
        "apu_override_allowance_lbs": "INTEGER",
        "applied_apu_rate_thousand_lbs_per_hour": "NUMERIC(8, 4)",
        "apu_source_tank_code": "VARCHAR(32)",
        "off_at_utc": "DATETIME",
        "off_by_user_id": "INTEGER",
        "truck_segment_started_at_utc": "DATETIME",
        "ended_early_at_utc": "DATETIME",
        "ended_early_by_user_id": "INTEGER",
        "ended_early_reason": "TEXT",
    },
    "neoscorpion_top_off_events": {
        "spear_predicted_return_at_utc": "TIMESTAMP",
        "spear_roundtrip_policy": "JSON",
    },
    "neoscorpion_settings": {
        'truck_fuel_discrepancy_threshold_gallons': 'INTEGER NOT NULL DEFAULT 1000',
        "neo_fuel_excess_alert_gallons": "INTEGER NOT NULL DEFAULT 500",
        "planning_inbound_fuel_fallback_lbs": "INTEGER",
        "red_assignment_alert_threshold_minutes": "INTEGER NOT NULL DEFAULT 30",
        "ready_assignment_pulse_enabled": "BOOLEAN NOT NULL DEFAULT TRUE",
        "mission_row_height_percent": "INTEGER NOT NULL DEFAULT 100",
        "mission_row_height_shared_percent": "INTEGER",
        "assignment_setup_minutes": "NUMERIC(8, 2)",
        "advance_setup_window_minutes": "INTEGER",
        "assignment_finishing_minutes": "NUMERIC(8, 2)",
        "assignment_eta_safety_buffer_minutes": "NUMERIC(8, 2)",
        "spear_recommendations_enabled": "BOOLEAN NOT NULL DEFAULT 1",
        "spear_automation_enabled": "BOOLEAN NOT NULL DEFAULT 0",
        "spear_learning_capture_enabled": "BOOLEAN NOT NULL DEFAULT 0",
        "spear_live_calibration_mode": "VARCHAR(8) NOT NULL DEFAULT 'observe' CHECK (spear_live_calibration_mode IN ('observe', 'apply'))",
        "spear_minimum_truck_reserve_gallons": "INTEGER NOT NULL DEFAULT 500",
        "spear_do_not_top_off_above_percent": "INTEGER NOT NULL DEFAULT 70",
        "spear_truck_minutes_per_ramp_move": "NUMERIC(8, 2) NOT NULL DEFAULT 2",
        "spear_fueler_begins_at": "VARCHAR(16) NOT NULL DEFAULT 'Remote'",
        "spear_truck_begins_at": "VARCHAR(16) NOT NULL DEFAULT 'Remote'",
        "spear_truck_after_top_off": "VARCHAR(16) NOT NULL DEFAULT 'Remote'",
        "spear_incoming_early_staging_minutes": "INTEGER NOT NULL DEFAULT 15",
        "spear_recalculation_interval_minutes": "INTEGER NOT NULL DEFAULT 2",
        "spear_automation_stability_delay_seconds": "INTEGER NOT NULL DEFAULT 5",
        "spear_whole_sort_mode": "VARCHAR(8) NOT NULL DEFAULT 'shadow' CHECK (spear_whole_sort_mode IN ('shadow','active'))",
        "spear_top_off_roundtrip_minutes": "INTEGER NOT NULL DEFAULT 40 CHECK (spear_top_off_roundtrip_minutes > 0)",
        "spear_use_learned_top_off": "BOOLEAN NOT NULL DEFAULT FALSE",
        "spear_priority_order_json": "TEXT",
    },
    "neosubzero_departure_deice_events": {
        "reason_for_application": "VARCHAR(120)",
        "ucc_queue_order": "INTEGER",
        "ucc_queue_history": "TEXT",
    },
    "neosubzero_pretreat_states": {
        "pass2_plan": "VARCHAR(16)",
        "reason_for_application": "VARCHAR(120)",
    },
    "neosubzero_user_preferences": {
        "frost_risk_explanations_enabled": "BOOLEAN NOT NULL DEFAULT 1",
        "operations_mode": "VARCHAR(16)",
        "operations_layout": "VARCHAR(16)",
        "operations_ramp": "VARCHAR(24)",
        "operations_sort_id": "INTEGER",
    },
    "neoscorpion_aircraft_fuel_settings": {
        "assignment_pump_rate_gallons_per_minute": "NUMERIC(10, 2)",
        "max_lateral_imbalance_lbs": "INTEGER",
    },
    "neoscorpion_fuel_assignments": {
        "active_work_state_id": "INTEGER REFERENCES neoscorpion_fuel_work_states(id)",
        "fueler_assigned_at_utc": "DATETIME",
        "truck_assigned_at_utc": "DATETIME",
        "resource_assignment_by_user_id": "INTEGER",
        "ready_for_fuel_at_utc": "DATETIME",
        "ready_for_fuel_by_user_id": "INTEGER",
        "fuel_on_board_at_utc": "DATETIME",
        "fuel_on_board_by_user_id": "INTEGER",
        "completed_at_utc": "DATETIME",
        "completed_by_user_id": "INTEGER",
        "confirmed_tail_number": "VARCHAR(32)",
        "operational_status": "VARCHAR(32) NOT NULL DEFAULT 'active'",
        "hold_reason": "TEXT",
        "hold_at_utc": "DATETIME",
        "hold_by_user_id": "INTEGER",
        "current_cycle_type": "VARCHAR(16) NOT NULL DEFAULT 'fuel'",
        "current_cycle_number": "INTEGER NOT NULL DEFAULT 1",
        "fueler_update_version": "INTEGER NOT NULL DEFAULT 0",
        "fueler_update_message": "TEXT",
        "fueler_update_at_utc": "DATETIME",
        "fueler_update_acknowledged_version": "INTEGER NOT NULL DEFAULT 0",
    },
    "neoscorpion_fueling_events": {
        "performance_snapshot": "JSON",
        "event_type": "VARCHAR(16) NOT NULL DEFAULT 'fuel'",
        "cycle_number": "INTEGER NOT NULL DEFAULT 1",
        "fueler_user_id": "INTEGER",
        "required_fuel_lbs": "INTEGER",
        "apu_running": "BOOLEAN",
        "apu_allowance_lbs": "INTEGER",
        "apu_source_tank_code": "VARCHAR(32)",
        "neo_fuel_lbs": "INTEGER",
        "center_fuel_lbs": "INTEGER",
        "load_planner_extension": "VARCHAR(64)",
        "load_planner_radio_channel": "VARCHAR(64)",
    },
}

POSTGRES_OPTIONAL_COLUMNS = {
    "neorain_fuel_review_acknowledgements": {"evidence": "JSON"},
    "fuel_driver_identities": {"account_type": "VARCHAR(24)"},
    "neoscorpion_sort_fuelers": {
        "on_break": "BOOLEAN NOT NULL DEFAULT FALSE",
        "on_deice": "BOOLEAN NOT NULL DEFAULT FALSE",
    },
    "neorain_operational_settings": {"default_planned_fph": "INTEGER NOT NULL DEFAULT 75000"},
    "neoscorpion_pending_uplifts": {"plan_kind": "VARCHAR(16) NOT NULL DEFAULT 'uplift'", "handoff_snapshot": "JSON"},
    "neoscorpion_dispatch_preferences": {
        "board_truck_cards_collapsed": "BOOLEAN NOT NULL DEFAULT FALSE",
        "statistics_collapsed": "BOOLEAN NOT NULL DEFAULT FALSE",
        "truck_cards_collapsed": "BOOLEAN NOT NULL DEFAULT FALSE",
        "spear_data_collapsed": "BOOLEAN NOT NULL DEFAULT FALSE",
    },
    'neoscorpion_fuel_trucks': {'availability_history': 'JSON'},
    'neoscorpion_truck_drivers': {'manual_name': "VARCHAR(120) NOT NULL DEFAULT ''"},
    "neoscorpion_sort_trucks": {
        "top_off_sent_at_utc": "TIMESTAMP",
        "inventory_verified": "BOOLEAN NOT NULL DEFAULT TRUE",
        "inventory_epoch": "INTEGER NOT NULL DEFAULT 0",
        "inventory_pending_epoch": "INTEGER",
        "availability_history": "JSON",
    },
    "neosektor_sort_states": {
        "back_pickup_mask": "INTEGER NOT NULL DEFAULT 0",
        "stop_sign": "BOOLEAN NOT NULL DEFAULT FALSE",
        "stop_sign_version": "INTEGER NOT NULL DEFAULT 0",
        "cut_discharge": "BOOLEAN NOT NULL DEFAULT FALSE",
        "discharge_auto_fired": "BOOLEAN NOT NULL DEFAULT FALSE",
    },
    "neosektor_ballmat_counts": {
        "mode_version": "INTEGER NOT NULL DEFAULT 0",
        "pending_mode": "INTEGER",
        "mode_request_version": "INTEGER NOT NULL DEFAULT 0",
        "spotter_mode": "INTEGER NOT NULL DEFAULT 1",
        "right_first": "INTEGER NOT NULL DEFAULT 0",
        "right_second": "INTEGER NOT NULL DEFAULT 0",
        "right_open": "INTEGER NOT NULL DEFAULT 0",
    },
    "users": {
        "first_name": "VARCHAR(80)",
        "last_name": "VARCHAR(80)",
        "is_management": "BOOLEAN DEFAULT FALSE",
        "management_level": "VARCHAR(40)",
        "password_policy_update_required": "BOOLEAN DEFAULT FALSE",
        "auth_session_version": "INTEGER NOT NULL DEFAULT 1",
        "temporary_password_expires_at": "TIMESTAMP WITH TIME ZONE",
    },
    "sort_date_missions": {
        "master_retirement": "JSON",
        "master_template": "JSON",
        "arrival_status": "VARCHAR(32)",
        "wave": "VARCHAR(16)",
        "actual_pure_pull_time_local": "TIME",
        "mix_pull_time_local": "TIME",
        "actual_mix_pull_time_local": "TIME",
        "api_status": "VARCHAR(32)",
        "api_status_raw": "VARCHAR(120)",
        "api_runway_time_utc": "TIMESTAMP",
        "api_assumed_arrived_time_utc": "TIMESTAMP",
        "api_aircraft_model": "VARCHAR(120)",
        "api_last_seen_at_utc": "TIMESTAMP",
        "api_added_current_sort_only": "BOOLEAN DEFAULT FALSE",
        "elmac_completed_at_utc": "TIMESTAMP",
        "elmac_completed_source": "VARCHAR(32) NOT NULL DEFAULT 'unknown'",
        "ramp_load_completed_source": "VARCHAR(32) NOT NULL DEFAULT 'unknown'",
        "crew_load_completed_source": "VARCHAR(32) NOT NULL DEFAULT 'unknown'",
        "load_planner_person_id": "INTEGER",
        "planner_assignment_version": "INTEGER NOT NULL DEFAULT 0",
    },
    "sort_date_operations": {
        "mission_removals": "JSONB",
        "ramp_staffing_observation": "JSONB",
        "first_wave_window_minutes": "INTEGER",
        "second_wave_window_minutes": "INTEGER",
        "flight_api_last_attempted_poll_at_utc": "TIMESTAMP",
        "flight_api_last_successful_poll_at_utc": "TIMESTAMP",
        "flight_api_last_failed_poll_at_utc": "TIMESTAMP",
        "flight_api_last_poll_status": "VARCHAR(32) DEFAULT ''",
        "flight_api_last_poll_summary": "VARCHAR(255) DEFAULT ''",
        "flight_api_next_auto_poll_eligible_at_utc": "TIMESTAMP",
        "flight_api_auto_poll_in_progress_at_utc": "TIMESTAMP",
        "flight_api_auto_poll_lock_token": "VARCHAR(64) DEFAULT ''",
        "flight_api_last_poll_snapshot_json": "TEXT",
        "load_planner_extension": "VARCHAR(64)",
        "load_planner_radio_channel": "VARCHAR(64)",
    },
    "neosektor_wave_states": {
        "all_up_started_at": "TIMESTAMP",
    },
    "neosektor_operational_settings": {
        "bay_priority_order": "VARCHAR(32) NOT NULL DEFAULT '5,4,3,2,1'",
        "google_sheets_compat_enabled": "BOOLEAN NOT NULL DEFAULT FALSE",
        "last_google_read_at_utc": "TIMESTAMP",
        "integration_mode": "VARCHAR(40) NOT NULL DEFAULT 'google_primary'",
        "google_mirror_writes_enabled": "BOOLEAN NOT NULL DEFAULT FALSE",
        "google_mirror_sync_needed": "BOOLEAN NOT NULL DEFAULT FALSE",
        "google_mirror_last_error": "VARCHAR(255)",
        "google_mirror_failed_at_utc": "TIMESTAMP",
    },
    "motherbrain_google_integration_settings": {
        "ramp_staffing_reads_enabled": "BOOLEAN NOT NULL DEFAULT FALSE",
        "rain_mirror_writes_enabled": "BOOLEAN NOT NULL DEFAULT FALSE",
        "rain_integration_mode": (
            "VARCHAR(40) NOT NULL DEFAULT 'google_primary'"
        ),
        "rain_fuel_data_source": "VARCHAR(16) NOT NULL DEFAULT 'google'",
    },
    "master_flight_schedules": {
        "deleted_at": "TIMESTAMP",
        "aircraft_type": "VARCHAR(16)",
        "wave": "VARCHAR(16)",
        "mix_pull_time_local": "TIME",
        "load_planner_person_id": "INTEGER",
        "planner_assignment_version": "INTEGER NOT NULL DEFAULT 0",
    },
    "neoermac_door_pulls": {
        "sort_date_operation_id": "INTEGER",
        "sort_date_mission_id": "INTEGER",
        "actual_pure_pull_time_local": "TIME",
        "no_pure_pull": "BOOLEAN NOT NULL DEFAULT FALSE",
        "actual_mix_pull_time_local": "TIME",
        "no_mix_pull": "BOOLEAN NOT NULL DEFAULT FALSE",
        "created_at": "TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP",
        "updated_at": "TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP",
    },
    "neoermac_building_lineups": {
        "flight_assignments": "JSON",
        "east_destination_1_slot_2": "VARCHAR(8)",
        "east_destination_2_slot_2": "VARCHAR(8)",
        "west_destination_1_slot_2": "VARCHAR(8)",
        "west_destination_2_slot_2": "VARCHAR(8)",
    },
    "sort_timeline_settings": {
        "units_per_poll": "INTEGER DEFAULT 2",
        "taxi_to_ramp_minutes": "INTEGER DEFAULT 10",
        "minimum_auto_poll_interval_minutes": "INTEGER DEFAULT 10",
    },
    "sort_timeline_sort_settings": {
        "planning_start_local": "TIME",
        "google_polling_start_local": "TIME",
        "google_polling_end_local": "TIME",
    },
    "sort_timeline_usage_counters": {
        "units_consumed": "INTEGER DEFAULT 0",
    },
    "staffing_work_assignments": {
        "active": "BOOLEAN DEFAULT TRUE",
        "effective_date": "DATE",
    },
    "staffing_people": {
        "employee_status": "VARCHAR(24)",
        "shift_flow_version": "INTEGER NOT NULL DEFAULT 0",
    },
    "staffing_leadership_assignments": {
        "active": "BOOLEAN DEFAULT TRUE",
    },
    "staffing_daily_attendance": {
        "sort_date_operation_id": "INTEGER",
        "department_unit_id": "INTEGER",
        "operation_unit_id": "INTEGER",
    },
    "sort_date_tail_states": {
        "operational_status": "VARCHAR(16) DEFAULT 'normal'",
        "is_out_of_service": "BOOLEAN DEFAULT FALSE",
    },
    "motherbrain_alerts": {
        "alert_key": "VARCHAR(160) DEFAULT ''",
        "sort_date_operation_id": "INTEGER",
    },
    "motherbrain_parking_settings": {
        "preferred_max_per_ramp": "INTEGER",
        "inbound_same_ramp_spacing_minutes": "INTEGER DEFAULT 5",
        "prevent_767_adjacent_to_a300": "BOOLEAN NOT NULL DEFAULT TRUE",
        "force_767_to_position_4_8": "BOOLEAN NOT NULL DEFAULT TRUE",
        "prevent_a300_in_position_5": "BOOLEAN NOT NULL DEFAULT TRUE",
    },
    "neoermac_uld_requests": {
        "sort_date_operation_id": "INTEGER",
        "requested_by_user_id": "INTEGER",
    },
    "neosektor_uld_on_the_way_events": {
        "sort_date_operation_id": "INTEGER",
        "requested_by_user_id": "INTEGER",
    },
    "neorain_google_fuel_values": {"center_version": "INTEGER NOT NULL DEFAULT 0"},
    "neoscorpion_fuel_work_states": {
        "rain_fob_evidence_version": "INTEGER NOT NULL DEFAULT 0",
        "target_frozen": "BOOLEAN NOT NULL DEFAULT FALSE",
        "continuation_review_reason": "TEXT",
        "fueler_submitted_at_utc": "TIMESTAMP",
        "fueler_submitted_by_user_id": "INTEGER",
        "fueler_submission_evidence": "VARCHAR(64)",
        "fueler_submission_version": "INTEGER NOT NULL DEFAULT 0",
        "notes": "TEXT",
        "visit_number": "INTEGER",
        "actuals_received_at_utc": "TIMESTAMP",
        "preparation_received_at_utc": "TIMESTAMP",
        "completion_ready_at_utc": "TIMESTAMP",
        "off_inventory_epoch": "INTEGER",
        "performance_context": "JSON",
        "physical_sequence_number": "INTEGER",
        "physical_cycle_number": "INTEGER",
        "physical_cycle_type": "VARCHAR(16)",
        "physical_truck_id": "INTEGER REFERENCES neoscorpion_fuel_trucks(id)",
        "physical_fueler_user_id": "INTEGER REFERENCES users(id)",
        "physical_required_fuel_lbs": "INTEGER",
        "physical_transfer_gallons": "INTEGER",
        "physical_finalized_at_utc": "TIMESTAMP",
        "physical_finalized_by_user_id": "INTEGER REFERENCES users(id)",
        "physical_transfer_review": "BOOLEAN NOT NULL DEFAULT FALSE",
        "apu_running": "BOOLEAN",
        "apu_confirmed_at_utc": "TIMESTAMP",
        "manual_on_at_utc": "TIMESTAMP",
        "manual_on_by_user_id": "INTEGER",
        "manual_on_truck_id": "INTEGER",
        "manual_on_cycle_number": "INTEGER",
        "confirmed_on_at_utc": "TIMESTAMP",
        "apu_allowance_lbs": "INTEGER",
        "automatic_apu_allowance_lbs": "INTEGER",
        "apu_override_enabled": "BOOLEAN NOT NULL DEFAULT FALSE",
        "apu_override_allowance_lbs": "INTEGER",
        "applied_apu_rate_thousand_lbs_per_hour": "NUMERIC(8, 4)",
        "apu_source_tank_code": "VARCHAR(32)",
        "off_at_utc": "TIMESTAMP",
        "off_by_user_id": "INTEGER",
        "truck_segment_started_at_utc": "TIMESTAMP",
        "ended_early_at_utc": "TIMESTAMP",
        "ended_early_by_user_id": "INTEGER",
        "ended_early_reason": "TEXT",
    },
    "neoscorpion_top_off_events": {
        "spear_predicted_return_at_utc": "TIMESTAMP",
        "spear_roundtrip_policy": "JSON",
    },
    "neoscorpion_settings": {
        'truck_fuel_discrepancy_threshold_gallons': 'INTEGER NOT NULL DEFAULT 1000',
        "neo_fuel_excess_alert_gallons": "INTEGER NOT NULL DEFAULT 500",
        "planning_inbound_fuel_fallback_lbs": "INTEGER",
        "red_assignment_alert_threshold_minutes": "INTEGER NOT NULL DEFAULT 30",
        "ready_assignment_pulse_enabled": "BOOLEAN NOT NULL DEFAULT TRUE",
        "mission_row_height_percent": "INTEGER NOT NULL DEFAULT 100",
        "mission_row_height_shared_percent": "INTEGER",
        "assignment_setup_minutes": "NUMERIC(8, 2)",
        "advance_setup_window_minutes": "INTEGER",
        "assignment_finishing_minutes": "NUMERIC(8, 2)",
        "assignment_eta_safety_buffer_minutes": "NUMERIC(8, 2)",
        "spear_recommendations_enabled": "BOOLEAN NOT NULL DEFAULT TRUE",
        "spear_automation_enabled": "BOOLEAN NOT NULL DEFAULT FALSE",
        "spear_learning_capture_enabled": "BOOLEAN NOT NULL DEFAULT FALSE",
        "spear_live_calibration_mode": "VARCHAR(8) NOT NULL DEFAULT 'observe' CHECK (spear_live_calibration_mode IN ('observe', 'apply'))",
        "spear_minimum_truck_reserve_gallons": "INTEGER NOT NULL DEFAULT 500",
        "spear_do_not_top_off_above_percent": "INTEGER NOT NULL DEFAULT 70",
        "spear_truck_minutes_per_ramp_move": "NUMERIC(8, 2) NOT NULL DEFAULT 2",
        "spear_fueler_begins_at": "VARCHAR(16) NOT NULL DEFAULT 'Remote'",
        "spear_truck_begins_at": "VARCHAR(16) NOT NULL DEFAULT 'Remote'",
        "spear_truck_after_top_off": "VARCHAR(16) NOT NULL DEFAULT 'Remote'",
        "spear_incoming_early_staging_minutes": "INTEGER NOT NULL DEFAULT 15",
        "spear_recalculation_interval_minutes": "INTEGER NOT NULL DEFAULT 2",
        "spear_automation_stability_delay_seconds": "INTEGER NOT NULL DEFAULT 5",
        "spear_whole_sort_mode": "VARCHAR(8) NOT NULL DEFAULT 'shadow' CHECK (spear_whole_sort_mode IN ('shadow','active'))",
        "spear_top_off_roundtrip_minutes": "INTEGER NOT NULL DEFAULT 40 CHECK (spear_top_off_roundtrip_minutes > 0)",
        "spear_use_learned_top_off": "BOOLEAN NOT NULL DEFAULT FALSE",
        "spear_priority_order_json": "TEXT",
    },
    "neosubzero_departure_deice_events": {
        "reason_for_application": "VARCHAR(120)",
        "ucc_queue_order": "INTEGER",
        "ucc_queue_history": "TEXT",
    },
    "neosubzero_pretreat_states": {
        "pass2_plan": "VARCHAR(16)",
        "reason_for_application": "VARCHAR(120)",
    },
    "neosubzero_user_preferences": {
        "frost_risk_explanations_enabled": "BOOLEAN NOT NULL DEFAULT TRUE",
        "operations_mode": "VARCHAR(16)",
        "operations_layout": "VARCHAR(16)",
        "operations_ramp": "VARCHAR(24)",
        "operations_sort_id": "INTEGER",
    },
    "neoscorpion_aircraft_fuel_settings": {
        "assignment_pump_rate_gallons_per_minute": "NUMERIC(10, 2)",
        "max_lateral_imbalance_lbs": "INTEGER",
    },
    "neoscorpion_fuel_assignments": {
        "active_work_state_id": "INTEGER REFERENCES neoscorpion_fuel_work_states(id)",
        "fueler_assigned_at_utc": "TIMESTAMP",
        "truck_assigned_at_utc": "TIMESTAMP",
        "resource_assignment_by_user_id": "INTEGER",
        "ready_for_fuel_at_utc": "TIMESTAMP",
        "ready_for_fuel_by_user_id": "INTEGER",
        "fuel_on_board_at_utc": "TIMESTAMP",
        "fuel_on_board_by_user_id": "INTEGER",
        "completed_at_utc": "TIMESTAMP",
        "completed_by_user_id": "INTEGER",
        "confirmed_tail_number": "VARCHAR(32)",
        "operational_status": "VARCHAR(32) NOT NULL DEFAULT 'active'",
        "hold_reason": "TEXT",
        "hold_at_utc": "TIMESTAMP",
        "hold_by_user_id": "INTEGER",
        "current_cycle_type": "VARCHAR(16) NOT NULL DEFAULT 'fuel'",
        "current_cycle_number": "INTEGER NOT NULL DEFAULT 1",
        "fueler_update_version": "INTEGER NOT NULL DEFAULT 0",
        "fueler_update_message": "TEXT",
        "fueler_update_at_utc": "TIMESTAMP",
        "fueler_update_acknowledged_version": "INTEGER NOT NULL DEFAULT 0",
    },
    "neoscorpion_fueling_events": {
        "performance_snapshot": "JSON",
        "event_type": "VARCHAR(16) NOT NULL DEFAULT 'fuel'",
        "cycle_number": "INTEGER NOT NULL DEFAULT 1",
        "fueler_user_id": "INTEGER",
        "required_fuel_lbs": "INTEGER",
        "apu_running": "BOOLEAN",
        "apu_allowance_lbs": "INTEGER",
        "apu_source_tank_code": "VARCHAR(32)",
        "neo_fuel_lbs": "INTEGER",
        "center_fuel_lbs": "INTEGER",
    },
}


for _table in ('neoscorpion_spear_observations', 'neoscorpion_spear_fleet_observations',
               'neosubzero_archive_deliveries'):
    # Nullable and deliberately unfilled for legacy PUT/HEAD-only receipts.
    POSTGRES_OPTIONAL_COLUMNS.setdefault(_table, {})['verified_at'] = 'TIMESTAMP'
    LOCAL_SQLITE_OPTIONAL_COLUMNS.setdefault(_table, {})['verified_at'] = 'DATETIME'

POSTGRES_OPTIONAL_COLUMNS.setdefault('neoscorpion_spear_observations', {})['reconciled_at'] = 'TIMESTAMP'
LOCAL_SQLITE_OPTIONAL_COLUMNS.setdefault('neoscorpion_spear_observations', {})['reconciled_at'] = 'DATETIME'


def _sync_spear_reconciliation_index(table_names):
    """Add only queue metadata/index; never rewrite historical evidence."""
    if 'neoscorpion_spear_observations' in table_names:
        from app.models.neoscorpion_spear_observation import NeoScorpionSpearObservation
        index = next(index for index in NeoScorpionSpearObservation.__table__.indexes
                     if index.name == 'ix_spear_decision_unresolved')
        index.create(bind=db.session.connection(), checkfirst=True)


def _sync_subzero_archive_indexes(table_names):
    if 'sort_date_operations' in table_names:
        from sqlalchemy.schema import CreateIndex
        from app.models import SortDateOperation
        for index in SortDateOperation.__table__.indexes:
            if index.name in ('ix_subzero_archive_gateway_cursor', 'ix_subzero_archive_legacy_cursor'):
                # SQLite reflection omits expression indexes; IF NOT EXISTS
                # handles that and concurrent/repeated canonical bootstrap.
                db.session.execute(CreateIndex(index, if_not_exists=True))

# One SubZero contract feeds both canonical dialect registries.
from app.services.neosubzero_schema import NEOSUBZERO_OPTIONAL_COLUMNS
for _table, _columns in NEOSUBZERO_OPTIONAL_COLUMNS.items():
    POSTGRES_OPTIONAL_COLUMNS.setdefault(_table, {}).update(_columns)
    LOCAL_SQLITE_OPTIONAL_COLUMNS.setdefault(_table, {}).update({
        key: value.replace('TIMESTAMP', 'DATETIME') for key, value in _columns.items()
    })


def sync_local_sqlite_schema(app):
    database_uri = str(app.config.get("SQLALCHEMY_DATABASE_URI", ""))
    if not database_uri.startswith("sqlite:"):
        return

    from app.services.neostaffing_seniority_schema import sync_seniority_schema
    sync_seniority_schema()

    inspector = inspect(db.engine)
    table_names = set(inspector.get_table_names())
    _create_missing_application_tables(table_names)
    inspector = inspect(db.engine)
    table_names = set(inspector.get_table_names())
    migrate_existing_approved_users = _users_missing_password_policy_column(
        inspector,
        table_names,
    )

    table_columns = {
        table_name: {column["name"] for column in inspector.get_columns(table_name)}
        for table_name in table_names
    }

    for table_name, column_name in LOCAL_SQLITE_GATEWAY_COLUMNS.items():
        if table_name not in table_names:
            continue

        existing_columns = table_columns[table_name]
        if column_name in existing_columns:
            continue

        db.session.execute(text(f"ALTER TABLE {table_name} ADD COLUMN {column_name} INTEGER"))
        existing_columns.add(column_name)

    for table_name, columns in LOCAL_SQLITE_OPTIONAL_COLUMNS.items():
        if table_name not in table_names:
            continue

        existing_columns = table_columns[table_name]
        for column_name, column_type in columns.items():
            if column_name in existing_columns:
                continue

            db.session.execute(
                text(f"ALTER TABLE {table_name} ADD COLUMN {column_name} {column_type}")
            )
            existing_columns.add(column_name)

    _sync_spear_reconciliation_index(table_names)
    _sync_subzero_archive_indexes(table_names)
    _sync_staffing_people_employee_status_sqlite(table_names)
    from app.services.neoscorpion_continuation_schema import migrate_continuation_queue
    migrate_continuation_queue(db.session.connection())
    from app.services.neoscorpion_segment_schema import migrate_physical_segment_identity
    if migrate_physical_segment_identity(db.session.connection()):
        # Subsequent compatibility inspectors use the engine. With SQLite's
        # shared connection, close/rollback of an inspector must not undo the
        # identity backfill after rebuilding the legacy table.
        db.session.commit()
    _sync_sort_date_mission_status_constraints_sqlite(inspector, table_names)
    _create_google_mission_link_table()
    _create_google_live_poll_state_table()
    rebuilt_constraint_table = _sync_staffing_leadership_level_constraint_sqlite(
        inspector, table_names
    )
    rebuilt_constraint_table = (
        _sync_sort_date_tail_state_status_constraints_sqlite(inspector, table_names)
        or rebuilt_constraint_table
    )
    rebuilt_constraint_table = (
        _sync_neoscorpion_fuel_audit_actions_sqlite(inspector, table_names)
        or rebuilt_constraint_table
    )
    rebuilt_constraint_table = (
        _sync_neoscorpion_sort_truck_status_sqlite(inspector, table_names)
        or rebuilt_constraint_table
    )
    if rebuilt_constraint_table:
        db.session.commit()
        inspector = inspect(db.engine)
        table_names = set(inspector.get_table_names())
        table_columns = {
            table_name: {column["name"] for column in inspector.get_columns(table_name)}
            for table_name in table_names
        }
    _sync_uld_request_unique_constraint_sqlite(inspector, table_names)
    _backfill_motherbrain_parking_rule_defaults(table_names, table_columns)
    if migrate_existing_approved_users:
        _mark_existing_approved_users_for_password_policy_update(table_names)
    _validate_neoermac_door_pull_schema(table_names, table_columns)
    _backfill_neoermac_door_pull_timestamps(table_names, table_columns)
    _migrate_legacy_second_mix_pull_values(table_names, table_columns)
    from app.services.neoermac_door_preference_schema import backfill_neoermac_door_preferences

    backfill_neoermac_door_preferences(table_names)
    if "neoermac_building_lineups" in table_names:
        from app.services.neoermac_building_lineup import backfill_lineup_flight_identities
        backfill_lineup_flight_identities()
    sync_neorain_delay_info_schema(db.session.connection())
    db.session.flush()


def sync_database_schema(app):
    database_uri = str(app.config.get("SQLALCHEMY_DATABASE_URI", ""))
    if database_uri.startswith("sqlite:"):
        sync_local_sqlite_schema(app)
        from app.services.neosubzero_release2_schema import sync_release2_schema
        sync_release2_schema()
        from app.services.neosubzero_schema import sync_sqlite_ucc_early_out
        sync_sqlite_ucc_early_out()
        from app.services.neostaffing_assignment_schema import sync_staffing_assignment_schema
        sync_staffing_assignment_schema()
        return

    inspector = inspect(db.engine)
    table_names = set(inspector.get_table_names())
    _create_missing_application_tables(table_names)
    inspector = inspect(db.engine)
    table_names = set(inspector.get_table_names())
    migrate_existing_approved_users = _users_missing_password_policy_column(
        inspector,
        table_names,
    )

    # Reflect the same visible PostgreSQL tables in one batch. An Engine-bound
    # Inspector otherwise checks out a connection for every table at deployment.
    reflected = inspector.get_multi_columns(filter_names=sorted(table_names))
    table_columns = {
        table_name: {column["name"] for column in reflected[(None, table_name)]}
        for table_name in table_names
    }

    for table_name, columns in POSTGRES_OPTIONAL_COLUMNS.items():
        if table_name not in table_names:
            continue

        existing_columns = table_columns[table_name]
        for column_name, column_type in columns.items():
            if column_name in existing_columns:
                continue

            db.session.execute(
                text(
                    f"ALTER TABLE {table_name} "
                    f"ADD COLUMN IF NOT EXISTS {column_name} {column_type}"
                )
            )
            existing_columns.add(column_name)

    from app.services.neostaffing_employee_id_schema import sync_staffing_employee_id_schema

    sync_staffing_employee_id_schema()
    _sync_spear_reconciliation_index(table_names)
    _sync_subzero_archive_indexes(table_names)
    from app.services.mission_identity import sync_mission_identity_schema
    sync_mission_identity_schema(db.session.connection())
    _sync_neoermac_legacy_defaults_postgres(inspector, table_names)
    _sync_staffing_people_employee_status_postgres(table_names)
    _sync_staffing_leadership_level_constraint_postgres(table_names)
    _sync_sort_date_mission_status_constraints_postgres(table_names)
    _create_google_mission_link_table()
    _create_google_live_poll_state_table()
    _sync_sort_date_tail_state_status_constraints_postgres(table_names)
    _sync_neoscorpion_fuel_audit_actions_postgres(table_names)
    from app.services.neoscorpion_continuation_schema import migrate_continuation_queue
    migrate_continuation_queue(db.session.connection())
    from app.services.neoscorpion_segment_schema import migrate_physical_segment_identity
    migrate_physical_segment_identity(db.session.connection())
    _sync_neoscorpion_sort_truck_status_postgres(table_names)
    _sync_uld_request_unique_constraint_postgres(table_names)
    _backfill_motherbrain_parking_rule_defaults(table_names, table_columns)
    if migrate_existing_approved_users:
        _mark_existing_approved_users_for_password_policy_update(table_names)
    _validate_neoermac_door_pull_schema(table_names, table_columns)
    _backfill_neoermac_door_pull_timestamps(table_names, table_columns)
    _migrate_legacy_second_mix_pull_values(table_names, table_columns)
    from app.services.neoermac_door_preference_schema import backfill_neoermac_door_preferences

    backfill_neoermac_door_preferences(table_names)
    if "neoermac_building_lineups" in table_names:
        from app.services.neoermac_building_lineup import backfill_lineup_flight_identities
        backfill_lineup_flight_identities()
    from app.services.neostaffing_seniority_schema import sync_seniority_schema
    sync_seniority_schema()
    from app.services.neostaffing_assignment_schema import sync_staffing_assignment_schema
    sync_staffing_assignment_schema()
    from app.services.neosubzero_release2_schema import sync_release2_schema
    sync_release2_schema()
    from app.services.neosubzero_schema import upgrade_ucc_staffing_slots
    upgrade_ucc_staffing_slots(db.session.connection())
    sync_neorain_delay_info_schema(db.session.connection())
    db.session.flush()


def _sync_neoermac_legacy_defaults_postgres(inspector, table_names):
    """Repair retained legacy columns during explicit schema sync, not startup."""
    from app.services.neoermac_door_pull_schema import LEGACY_DOOR_PULL_BOOLEAN_COLUMNS

    table_name = "neoermac_door_pulls"
    if table_name not in table_names:
        return
    for column in inspector.get_columns(table_name):
        if column["name"] not in LEGACY_DOOR_PULL_BOOLEAN_COLUMNS:
            continue
        if str(column.get("default") or "").strip().lower() in {"false", "false::boolean"}:
            continue
        db.session.execute(text(
            f"ALTER TABLE {table_name} ALTER COLUMN {column['name']} SET DEFAULT FALSE"
        ))


def _backfill_motherbrain_parking_rule_defaults(table_names, table_columns):
    table_name = "motherbrain_parking_settings"
    if table_name not in table_names:
        return

    existing_columns = table_columns.get(table_name, set())
    for column_name in (
        "prevent_767_adjacent_to_a300",
        "force_767_to_position_4_8",
        "prevent_a300_in_position_5",
    ):
        if column_name not in existing_columns:
            continue
        db.session.execute(
            text(
                f"UPDATE {table_name} SET {column_name} = TRUE "
                f"WHERE {column_name} IS NULL"
            )
        )


def _validate_neoermac_door_pull_schema(table_names, table_columns):
    table_name = "neoermac_door_pulls"
    if table_name not in table_names:
        return

    from app.models import NeoErmacDoorPull

    expected_columns = {column.name for column in NeoErmacDoorPull.__table__.columns}
    missing_columns = expected_columns - table_columns.get(table_name, set())
    if missing_columns:
        missing_list = ", ".join(sorted(missing_columns))
        raise RuntimeError(
            "NeoErmac Door Pull schema is missing required foundational columns: "
            f"{missing_list}. Manual database repair is required before bootstrap."
        )


def _backfill_neoermac_door_pull_timestamps(table_names, table_columns):
    table_name = "neoermac_door_pulls"
    if table_name not in table_names:
        return

    existing_columns = table_columns.get(table_name, set())
    for column_name in ("created_at", "updated_at"):
        if column_name not in existing_columns:
            continue
        db.session.execute(
            text(
                f"UPDATE {table_name} "
                f"SET {column_name} = CURRENT_TIMESTAMP "
                f"WHERE {column_name} IS NULL"
            )
        )


def _migrate_legacy_second_mix_pull_values(table_names, table_columns=None):
    """Copy the retired 2nd Mix values into the new Mix Pull columns once."""
    time_migrations = (
        (
            "master_flight_schedules",
            "mix_pull_time_local",
            "final_mix_pull_time_local",
        ),
        (
            "sort_date_missions",
            "mix_pull_time_local",
            "final_mix_pull_time_local",
        ),
        (
            "sort_date_missions",
            "actual_mix_pull_time_local",
            "actual_second_mix_pull_time_local",
        ),
        (
            "neoermac_door_pulls",
            "actual_mix_pull_time_local",
            "actual_second_mix_pull_time_local",
        ),
    )
    boolean_migrations = (
        (
            "neoermac_door_pulls",
            "no_mix_pull",
            "no_second_mix_pull",
        ),
    )

    if table_columns is None:
        inspector = inspect(db.engine)
        table_columns = {
            table_name: {
                column["name"] for column in inspector.get_columns(table_name)
            }
            for table_name in table_names
        }

    for table_name, target_column, legacy_column in time_migrations:
        if table_name not in table_names:
            continue
        existing_columns = table_columns.get(table_name, set())
        if {target_column, legacy_column}.issubset(existing_columns):
            db.session.execute(
                text(
                    f"UPDATE {table_name} "
                    f"SET {target_column} = {legacy_column} "
                    f"WHERE {target_column} IS NULL AND {legacy_column} IS NOT NULL"
                )
            )

    for table_name, target_column, legacy_column in boolean_migrations:
        if table_name not in table_names:
            continue
        existing_columns = table_columns.get(table_name, set())
        if {target_column, legacy_column}.issubset(existing_columns):
            db.session.execute(
                text(
                    f"UPDATE {table_name} "
                    f"SET {target_column} = TRUE "
                    f"WHERE {legacy_column} IS TRUE "
                    f"AND COALESCE({target_column}, FALSE) IS FALSE"
                )
            )


def _users_missing_password_policy_column(inspector, table_names):
    if "users" not in table_names:
        return False

    existing_columns = {column["name"] for column in inspector.get_columns("users")}
    return "password_policy_update_required" not in existing_columns


def _mark_existing_approved_users_for_password_policy_update(table_names):
    approved_user_queries = []
    if "gateway_memberships" in table_names:
        approved_user_queries.append(
            "SELECT user_id FROM gateway_memberships "
            "WHERE status = 'approved' AND is_active IS TRUE"
        )
    if "portal_app_accesses" in table_names:
        approved_user_queries.append(
            "SELECT user_id FROM portal_app_accesses "
            "WHERE status = 'approved' AND is_active IS TRUE"
        )
    if not approved_user_queries:
        return

    db.session.execute(
        text(
            "UPDATE users SET password_policy_update_required = TRUE "
            f"WHERE id IN ({' UNION '.join(approved_user_queries)})"
        )
    )


def _sync_staffing_people_employee_status_sqlite(table_names):
    if "staffing_people" not in table_names:
        return

    existing_columns = {
        row[1] for row in db.session.execute(text("PRAGMA table_info(staffing_people)")).all()
    }
    if "employee_status" not in existing_columns:
        return

    if "roster_status" in existing_columns:
        db.session.execute(
            text(
                """
                UPDATE staffing_people
                SET employee_status = COALESCE(NULLIF(employee_status, ''), roster_status, 'active')
                WHERE employee_status IS NULL OR employee_status = ''
                """
            )
        )
        return

    db.session.execute(
        text(
            """
            UPDATE staffing_people
            SET employee_status = 'active'
            WHERE employee_status IS NULL OR employee_status = ''
            """
        )
    )


def _sync_staffing_people_employee_status_postgres(table_names):
    if "staffing_people" not in table_names:
        return

    column_names = {
        row[0]
        for row in db.session.execute(
            text(
                """
                SELECT column_name
                FROM information_schema.columns
                WHERE table_name = 'staffing_people'
                """
            )
        ).all()
    }
    if "employee_status" not in column_names:
        return

    if "roster_status" in column_names:
        db.session.execute(
            text(
                """
                UPDATE staffing_people
                SET employee_status = COALESCE(NULLIF(employee_status, ''), roster_status, 'active')
                WHERE employee_status IS NULL OR employee_status = ''
                """
            )
        )
        return

    db.session.execute(
        text(
            """
            UPDATE staffing_people
            SET employee_status = 'active'
            WHERE employee_status IS NULL OR employee_status = ''
            """
        )
    )


def _sync_sort_date_mission_status_constraints_sqlite(inspector, table_names):
    table_name = "sort_date_missions"
    legacy_table = "sort_date_missions_status_legacy"
    all_tables = set(inspector.get_table_names())
    if table_name not in table_names:
        return

    create_sql = db.session.execute(
        text(
            "SELECT sql FROM sqlite_master "
            "WHERE type = 'table' AND name = 'sort_date_missions'"
        )
    ).scalar() or ""
    mission_columns = {
        column["name"]: column for column in inspector.get_columns(table_name)
    }
    planned_columns_nullable = all(
        mission_columns.get(column_name, {}).get("nullable", False)
        for column_name in ("planned_datetime_local", "planned_datetime_utc")
    )
    if (
        "'cancelled'" in create_sql
        and "'on_ground'" in create_sql
        and "'departed'" in create_sql
        and "departure_status IN ('scheduled', 'loading'" in create_sql
        and "'google_motherbrain'" in create_sql
        and planned_columns_nullable
    ):
        return

    if legacy_table in all_tables:
        db.session.execute(text(f"DROP TABLE {legacy_table}"))

    from app.models import SortDateMission

    db.session.execute(text("PRAGMA legacy_alter_table=ON"))
    db.session.execute(text(f"ALTER TABLE {table_name} RENAME TO {legacy_table}"))
    _drop_sqlite_indexes_for_table(legacy_table)
    SortDateMission.__table__.create(bind=db.session.connection(), checkfirst=False)

    legacy_columns = {
        row[1]
        for row in db.session.execute(text(f"PRAGMA table_info({legacy_table})")).all()
    }
    copy_columns = [
        column.name
        for column in SortDateMission.__table__.columns
        if column.name in legacy_columns
    ]
    quoted_columns = ", ".join(_quote_sqlite_identifier(column) for column in copy_columns)
    db.session.execute(
        text(
            f"INSERT INTO {table_name} ({quoted_columns}) "
            f"SELECT {quoted_columns} FROM {legacy_table}"
        )
    )
    db.session.execute(text(f"DROP TABLE {legacy_table}"))
    db.session.execute(text("PRAGMA legacy_alter_table=OFF"))


def _sync_sort_date_mission_status_constraints_postgres(table_names):
    if "sort_date_missions" not in table_names:
        return

    db.session.execute(
        text(
            "ALTER TABLE sort_date_missions "
            "ALTER COLUMN planned_datetime_local DROP NOT NULL"
        )
    )
    db.session.execute(
        text(
            "ALTER TABLE sort_date_missions "
            "ALTER COLUMN planned_datetime_utc DROP NOT NULL"
        )
    )

    db.session.execute(
        text(
            "ALTER TABLE sort_date_missions "
            "DROP CONSTRAINT IF EXISTS ck_sort_date_missions_mission_source"
        )
    )
    db.session.execute(
        text(
            """
            ALTER TABLE sort_date_missions
            ADD CONSTRAINT ck_sort_date_missions_mission_source
            CHECK (
                mission_source IN (
                    'master',
                    'api',
                    'manual',
                    'google_motherbrain'
                )
            )
            """
        )
    )

    db.session.execute(
        text(
            "ALTER TABLE sort_date_missions "
            "DROP CONSTRAINT IF EXISTS ck_sort_date_missions_arrival_status"
        )
    )
    db.session.execute(
        text(
            """
            ALTER TABLE sort_date_missions
            ADD CONSTRAINT ck_sort_date_missions_arrival_status
            CHECK (
                arrival_status IS NULL OR arrival_status IN (
                    'scheduled',
                    'en_route',
                    'on_ground',
                    'arrived',
                    'unloaded',
                    'cancelled'
                )
            )
            """
        )
    )
    db.session.execute(
        text(
            "ALTER TABLE sort_date_missions "
            "DROP CONSTRAINT IF EXISTS ck_sort_date_missions_departure_status"
        )
    )
    db.session.execute(
        text(
            """
            ALTER TABLE sort_date_missions
            ADD CONSTRAINT ck_sort_date_missions_departure_status
            CHECK (
                departure_status IS NULL OR departure_status IN (
                    'scheduled',
                    'loading',
                    'last_uld_enroute',
                    'ramp_load_complete',
                    'crew_load_complete',
                    'blocked_out',
                    'departed',
                    'cancelled'
                )
            )
            """
        )
    )


def _sync_sort_date_tail_state_status_constraints_sqlite(inspector, table_names):
    table_name = "sort_date_tail_states"
    legacy_table = "sort_date_tail_states_status_legacy"
    all_tables = set(inspector.get_table_names())
    if table_name not in table_names:
        return False

    create_sql = db.session.execute(
        text(
            "SELECT sql FROM sqlite_master "
            "WHERE type = 'table' AND name = 'sort_date_tail_states'"
        )
    ).scalar() or ""
    if "'spare'" in create_sql and "'qt'" in create_sql and "'oos'" in create_sql:
        return False

    if legacy_table in all_tables:
        db.session.execute(text(f"DROP TABLE {legacy_table}"))

    from app.models import SortDateTailState

    db.session.execute(text("PRAGMA legacy_alter_table=ON"))
    db.session.execute(text(f"ALTER TABLE {table_name} RENAME TO {legacy_table}"))
    _drop_sqlite_indexes_for_table(legacy_table)
    SortDateTailState.__table__.create(bind=db.session.connection(), checkfirst=False)

    legacy_columns = {
        row[1]
        for row in db.session.execute(text(f"PRAGMA table_info({legacy_table})")).all()
    }
    target_columns = []
    select_expressions = []
    fallback_expressions = {
        "aircraft_type_source": "'unknown'",
        "mechanical_status": "0",
        "operational_status": "'normal'",
        "is_out_of_service": "0",
        "pushback_status": "0",
        "deice_status": "'unknown'",
        "pretreat_status": "0",
        "created_at": "CURRENT_TIMESTAMP",
        "updated_at": "CURRENT_TIMESTAMP",
    }
    for column in SortDateTailState.__table__.columns:
        column_name = column.name
        fallback = fallback_expressions.get(column_name)
        if column_name in legacy_columns:
            quoted_column = _quote_sqlite_identifier(column_name)
            expression = quoted_column
            if fallback:
                expression = f"COALESCE({quoted_column}, {fallback})"
        elif fallback:
            expression = fallback
        elif column.nullable:
            expression = "NULL"
        else:
            continue
        target_columns.append(column_name)
        select_expressions.append(expression)

    quoted_columns = ", ".join(_quote_sqlite_identifier(column) for column in target_columns)
    select_columns = ", ".join(select_expressions)
    db.session.execute(
        text(
            f"INSERT INTO {table_name} ({quoted_columns}) "
            f"SELECT {select_columns} FROM {legacy_table}"
        )
    )
    db.session.execute(text(f"DROP TABLE {legacy_table}"))
    db.session.execute(text("PRAGMA legacy_alter_table=OFF"))
    return True


def _sync_sort_date_tail_state_status_constraints_postgres(table_names):
    if "sort_date_tail_states" not in table_names:
        return

    db.session.execute(
        text(
            "ALTER TABLE sort_date_tail_states "
            "DROP CONSTRAINT IF EXISTS ck_sort_date_tail_states_operational_status"
        )
    )
    db.session.execute(
        text(
            """
            ALTER TABLE sort_date_tail_states
            ADD CONSTRAINT ck_sort_date_tail_states_operational_status
            CHECK (
                operational_status IN (
                    'normal',
                    'hot',
                    'spare',
                    'qt',
                    'oos'
                )
            )
            """
        )
    )


def _sync_neoscorpion_fuel_audit_actions_sqlite(inspector, table_names):
    table_name = "neoscorpion_fuel_audit_entries"
    legacy_table = "neoscorpion_fuel_audit_entries_action_legacy"
    if table_name not in table_names:
        return False
    create_sql = db.session.execute(
        text(
            "SELECT sql FROM sqlite_master "
            "WHERE type = 'table' AND name = 'neoscorpion_fuel_audit_entries'"
        )
    ).scalar() or ""
    if all(f"'{action}'" in create_sql for action in ("end_early", "auto_hold", "cancel_uplift", "cancel_defuel", "unassign_truck", "truck_on", "segment_transfer", "segment_transfer_review", "segment_transfer_review_required")):
        return False

    all_tables = set(inspector.get_table_names())
    if legacy_table in all_tables:
        db.session.execute(text(f"DROP TABLE {legacy_table}"))
    from app.models import NeoScorpionFuelAuditEntry

    db.session.execute(text("PRAGMA legacy_alter_table=ON"))
    db.session.execute(text(f"ALTER TABLE {table_name} RENAME TO {legacy_table}"))
    _drop_sqlite_indexes_for_table(legacy_table)
    NeoScorpionFuelAuditEntry.__table__.create(
        bind=db.session.connection(),
        checkfirst=False,
    )
    legacy_columns = {
        row[1]
        for row in db.session.execute(text(f"PRAGMA table_info({legacy_table})")).all()
    }
    copy_columns = [
        column.name
        for column in NeoScorpionFuelAuditEntry.__table__.columns
        if column.name in legacy_columns
    ]
    quoted_columns = ", ".join(
        _quote_sqlite_identifier(column) for column in copy_columns
    )
    db.session.execute(
        text(
            f"INSERT INTO {table_name} ({quoted_columns}) "
            f"SELECT {quoted_columns} FROM {legacy_table}"
        )
    )
    db.session.execute(text(f"DROP TABLE {legacy_table}"))
    db.session.execute(text("PRAGMA legacy_alter_table=OFF"))
    return True


def _sync_staffing_leadership_level_constraint_sqlite(inspector, table_names):
    """Replace the original role-like levels with canonical unit-scope levels."""
    table_name = "staffing_leadership_assignments"
    legacy_table = "staffing_leadership_assignments_level_legacy"
    if table_name not in table_names:
        return False
    create_sql = db.session.execute(
        text(
            "SELECT sql FROM sqlite_master "
            "WHERE type = 'table' AND name = 'staffing_leadership_assignments'"
        )
    ).scalar() or ""
    canonical_levels = ("work_area", "department", "operation", "sort")
    if all(f"'{level}'" in create_sql for level in canonical_levels):
        return False

    invalid_count = db.session.execute(
        text(
            """
            SELECT COUNT(*)
            FROM staffing_leadership_assignments AS assignment
            LEFT JOIN staffing_units AS unit ON unit.id = assignment.unit_id
            WHERE assignment.leadership_level NOT IN (
                'work_area', 'department', 'operation', 'sort',
                'work_area_lead', 'department_lead', 'operation_lead', 'sort_lead',
                'specialist_support'
            )
               OR (
                    assignment.leadership_level IN (
                        'work_area_lead', 'department_lead', 'operation_lead',
                        'sort_lead', 'specialist_support'
                    )
                    AND unit.unit_type NOT IN (
                        'work_area', 'department', 'operation', 'sort'
                    )
               )
            """
        )
    ).scalar()
    if invalid_count:
        raise RuntimeError(
            "NeoStaffing leadership assignments contain unsupported legacy levels."
        )

    all_tables = set(inspector.get_table_names())
    if legacy_table in all_tables:
        db.session.execute(text(f"DROP TABLE {legacy_table}"))
    from app.models import StaffingLeadershipAssignment

    db.session.execute(text("PRAGMA legacy_alter_table=ON"))
    db.session.execute(text(f"ALTER TABLE {table_name} RENAME TO {legacy_table}"))
    _drop_sqlite_indexes_for_table(legacy_table)
    StaffingLeadershipAssignment.__table__.create(
        bind=db.session.connection(),
        checkfirst=False,
    )
    legacy_columns = {
        row[1]
        for row in db.session.execute(text(f"PRAGMA table_info({legacy_table})")).all()
    }
    target_columns = []
    select_expressions = []
    for column in StaffingLeadershipAssignment.__table__.columns:
        if column.name not in legacy_columns:
            continue
        target_columns.append(column.name)
        if column.name == "leadership_level":
            select_expressions.append(
                "CASE WHEN leadership_level IN ("
                "'work_area_lead', 'department_lead', 'operation_lead', "
                "'sort_lead', 'specialist_support') THEN "
                "(SELECT unit_type FROM staffing_units WHERE id = legacy.unit_id) "
                "ELSE leadership_level END"
            )
        else:
            select_expressions.append(_quote_sqlite_identifier(column.name))
    quoted_columns = ", ".join(
        _quote_sqlite_identifier(column) for column in target_columns
    )
    db.session.execute(
        text(
            f"INSERT INTO {table_name} ({quoted_columns}) "
            f"SELECT {', '.join(select_expressions)} FROM {legacy_table} AS legacy"
        )
    )
    db.session.execute(text(f"DROP TABLE {legacy_table}"))
    db.session.execute(text("PRAGMA legacy_alter_table=OFF"))
    return True


def _sync_staffing_leadership_level_constraint_postgres(table_names):
    """Migrate the legacy production CHECK to canonical hierarchy scopes."""
    table_name = "staffing_leadership_assignments"
    constraint_name = "ck_staffing_leadership_assignments_level"
    if table_name not in table_names:
        return
    definition = db.session.execute(
        text(
            """
            SELECT pg_get_constraintdef(oid)
            FROM pg_constraint
            WHERE conname = :constraint_name
              AND conrelid = CAST(:table_name AS regclass)
            """
        ),
        {"constraint_name": constraint_name, "table_name": table_name},
    ).scalar()
    normalized = str(definition or "").casefold()
    canonical_levels = ("work_area", "department", "operation", "sort")
    if all(f"'{level}'" in normalized for level in canonical_levels) and not any(
        legacy in normalized
        for legacy in ("work_area_lead", "department_lead", "operation_lead", "sort_lead")
    ):
        return

    invalid_count = db.session.execute(
        text(
            """
            SELECT COUNT(*)
            FROM staffing_leadership_assignments AS assignment
            LEFT JOIN staffing_units AS unit ON unit.id = assignment.unit_id
            WHERE assignment.leadership_level NOT IN (
                'work_area', 'department', 'operation', 'sort',
                'work_area_lead', 'department_lead', 'operation_lead', 'sort_lead',
                'specialist_support'
            )
               OR (
                    assignment.leadership_level IN (
                        'work_area_lead', 'department_lead', 'operation_lead',
                        'sort_lead', 'specialist_support'
                    )
                    AND unit.unit_type NOT IN (
                        'work_area', 'department', 'operation', 'sort'
                    )
               )
            """
        )
    ).scalar()
    if invalid_count:
        raise RuntimeError(
            "NeoStaffing leadership assignments contain unsupported legacy levels."
        )

    db.session.execute(
        text(f"ALTER TABLE {table_name} DROP CONSTRAINT IF EXISTS {constraint_name}")
    )
    db.session.execute(
        text(
            """
            UPDATE staffing_leadership_assignments AS assignment
            SET leadership_level = unit.unit_type
            FROM staffing_units AS unit
            WHERE unit.id = assignment.unit_id
              AND assignment.leadership_level IN (
                  'work_area_lead', 'department_lead', 'operation_lead', 'sort_lead',
                  'specialist_support'
              )
            """
        )
    )
    db.session.execute(
        text(
            f"""
            ALTER TABLE {table_name}
            ADD CONSTRAINT {constraint_name}
            CHECK (leadership_level IN ('work_area', 'department', 'operation', 'sort'))
            NOT VALID
            """
        )
    )
    db.session.execute(
        text(f"ALTER TABLE {table_name} VALIDATE CONSTRAINT {constraint_name}")
    )


def _sync_neoscorpion_fuel_audit_actions_postgres(table_names):
    if "neoscorpion_fuel_audit_entries" not in table_names:
        return
    constraint_definition = db.session.execute(
        text(
            """
            SELECT pg_get_constraintdef(oid)
            FROM pg_constraint
            WHERE conname = 'ck_neoscorpion_fuel_audit_entry_action'
              AND conrelid = 'neoscorpion_fuel_audit_entries'::regclass
            """
        )
    ).scalar()
    if (
        constraint_definition
        and "auto_hold" in constraint_definition
        and "end_early" in constraint_definition
        and "cancel_uplift" in constraint_definition
        and "cancel_defuel" in constraint_definition
        and "unassign_truck" in constraint_definition
        and "truck_on" in constraint_definition
        and "segment_transfer_review_required" in constraint_definition
    ):
        return
    db.session.execute(
        text(
            "ALTER TABLE neoscorpion_fuel_audit_entries "
            "DROP CONSTRAINT IF EXISTS ck_neoscorpion_fuel_audit_entry_action"
        )
    )
    db.session.execute(
        text(
            """
            ALTER TABLE neoscorpion_fuel_audit_entries
            ADD CONSTRAINT ck_neoscorpion_fuel_audit_entry_action
            CHECK (
                action IN (
                    'reopen_off',
                    'correct_actual',
                    'auto_hold',
                    'resume_hold',
                    'swap_fueler',
                    'swap_truck',
                    'confirm_tail',
                    'end_early',
                    'cancel_uplift',
                    'cancel_defuel',
                    'unassign_truck',
                    'truck_on',
                    'segment_transfer',
                    'segment_transfer_review',
                    'segment_transfer_review_required'
                )
            )
            """
        )
    )


def _sync_neoscorpion_sort_truck_status_sqlite(inspector, table_names):
    table_name = "neoscorpion_sort_trucks"
    legacy_table = "neoscorpion_sort_trucks_status_legacy"
    if table_name not in table_names:
        return False
    create_sql = db.session.execute(
        text(
            "SELECT sql FROM sqlite_master "
            "WHERE type = 'table' AND name = 'neoscorpion_sort_trucks'"
        )
    ).scalar() or ""
    if "'needs_sump'" in create_sql:
        return False

    all_tables = set(inspector.get_table_names())
    if legacy_table in all_tables:
        db.session.execute(text(f"DROP TABLE {legacy_table}"))
    from app.models import NeoScorpionSortTruck

    db.session.execute(text("PRAGMA legacy_alter_table=ON"))
    db.session.execute(text(f"ALTER TABLE {table_name} RENAME TO {legacy_table}"))
    _drop_sqlite_indexes_for_table(legacy_table)
    NeoScorpionSortTruck.__table__.create(
        bind=db.session.connection(),
        checkfirst=False,
    )
    legacy_columns = {
        row[1]
        for row in db.session.execute(text(f"PRAGMA table_info({legacy_table})")).all()
    }
    copy_columns = [
        column.name
        for column in NeoScorpionSortTruck.__table__.columns
        if column.name in legacy_columns
    ]
    quoted_columns = ", ".join(
        _quote_sqlite_identifier(column) for column in copy_columns
    )
    db.session.execute(
        text(
            f"INSERT INTO {table_name} ({quoted_columns}) "
            f"SELECT {quoted_columns} FROM {legacy_table}"
        )
    )
    db.session.execute(text(f"DROP TABLE {legacy_table}"))
    db.session.execute(text("PRAGMA legacy_alter_table=OFF"))
    return True


def _sync_neoscorpion_sort_truck_status_postgres(table_names):
    if "neoscorpion_sort_trucks" not in table_names:
        return
    constraint_definition = db.session.execute(
        text(
            """
            SELECT pg_get_constraintdef(oid)
            FROM pg_constraint
            WHERE conname = 'ck_neoscorpion_sort_truck_status'
              AND conrelid = 'neoscorpion_sort_trucks'::regclass
            """
        )
    ).scalar()
    if constraint_definition and "needs_sump" in constraint_definition:
        return
    db.session.execute(
        text(
            "ALTER TABLE neoscorpion_sort_trucks "
            "DROP CONSTRAINT IF EXISTS ck_neoscorpion_sort_truck_status"
        )
    )
    db.session.execute(
        text(
            """
            ALTER TABLE neoscorpion_sort_trucks
            ADD CONSTRAINT ck_neoscorpion_sort_truck_status
            CHECK (
                status IN (
                    'available',
                    'unavailable_oos',
                    'topping_off',
                    'needs_sump'
                )
            )
            """
        )
    )


def _drop_sqlite_indexes_for_table(table_name):
    for row in db.session.execute(text(f"PRAGMA index_list({table_name})")).all():
        index_name = row[1]
        if str(index_name).startswith("sqlite_autoindex"):
            continue
        db.session.execute(
            text(f"DROP INDEX IF EXISTS {_quote_sqlite_identifier(index_name)}")
        )


def _quote_sqlite_identifier(value):
    return '"' + str(value).replace('"', '""') + '"'


def _sync_uld_request_unique_constraint_sqlite(inspector, table_names):
    table_name = "neoermac_uld_requests"
    legacy_table = "neoermac_uld_requests_legacy"
    all_tables = set(inspector.get_table_names())
    if table_name not in all_tables and legacy_table not in all_tables:
        return

    if legacy_table in all_tables:
        _restore_uld_request_sqlite_table_from_legacy(table_name, legacy_table)
        return

    unique_sets = {
        tuple(constraint.get("column_names") or ())
        for constraint in inspector.get_unique_constraints(table_name)
    }
    if (
        "gateway_id",
        "sort_date_operation_id",
        "door",
        "setup_needed",
        "requested_by_user_id",
    ) in unique_sets:
        return

    from app.models import NeoErmacUldRequest

    db.session.execute(text(f"ALTER TABLE {table_name} RENAME TO {legacy_table}"))
    _drop_uld_request_sqlite_indexes()
    NeoErmacUldRequest.__table__.create(
        bind=db.session.connection(),
        checkfirst=True,
    )
    _copy_uld_request_legacy_rows()
    db.session.execute(text(f"DROP TABLE {legacy_table}"))


def _restore_uld_request_sqlite_table_from_legacy(table_name, legacy_table):
    from app.models import NeoErmacUldRequest

    _drop_uld_request_sqlite_indexes()
    NeoErmacUldRequest.__table__.create(
        bind=db.session.connection(),
        checkfirst=True,
    )
    _copy_uld_request_legacy_rows()
    db.session.execute(text(f"DROP TABLE {legacy_table}"))


def _drop_uld_request_sqlite_indexes():
    db.session.execute(text("DROP INDEX IF EXISTS ix_neoermac_uld_requests_door"))
    db.session.execute(text("DROP INDEX IF EXISTS ix_neoermac_uld_requests_gateway_id"))
    db.session.execute(
        text("DROP INDEX IF EXISTS ix_neoermac_uld_requests_sort_date_operation_id")
    )
    db.session.execute(
        text("DROP INDEX IF EXISTS ix_neoermac_uld_requests_requested_by_user_id")
    )


def _copy_uld_request_legacy_rows():
    _ensure_sqlite_column(
        "neoermac_uld_requests_legacy",
        "sort_date_operation_id",
        "INTEGER",
    )
    _ensure_sqlite_column(
        "neoermac_uld_requests_legacy",
        "requested_by_user_id",
        "INTEGER",
    )
    db.session.execute(
        text(
            """
            INSERT OR IGNORE INTO neoermac_uld_requests (
                id,
                gateway_id,
                sort_date_operation_id,
                door,
                a2_count,
                a1_count,
                amp_count,
                setup_needed,
                requested_by_user_id,
                created_at,
                updated_at
            )
            SELECT
                id,
                gateway_id,
                sort_date_operation_id,
                door,
                a2_count,
                a1_count,
                amp_count,
                setup_needed,
                requested_by_user_id,
                created_at,
                updated_at
            FROM neoermac_uld_requests_legacy
            """
        )
    )


def _ensure_sqlite_column(table_name, column_name, column_type):
    existing_columns = {
        row[1] for row in db.session.execute(text(f"PRAGMA table_info({table_name})")).all()
    }
    if column_name in existing_columns:
        return
    db.session.execute(
        text(f"ALTER TABLE {table_name} ADD COLUMN {column_name} {column_type}")
    )


def _sync_uld_request_unique_constraint_postgres(table_names):
    if "neoermac_uld_requests" not in table_names:
        return

    db.session.execute(
        text(
            "ALTER TABLE neoermac_uld_requests "
            "DROP CONSTRAINT IF EXISTS uq_neoermac_uld_requests_gateway_door"
        )
    )
    db.session.execute(
        text(
            "ALTER TABLE neoermac_uld_requests "
            "DROP CONSTRAINT IF EXISTS uq_neoermac_uld_requests_gateway_door_setup"
        )
    )
    db.session.execute(
        text(
            "ALTER TABLE neoermac_uld_requests DROP CONSTRAINT IF EXISTS "
            "uq_neoermac_uld_requests_gateway_operation_door_setup"
        )
    )
    db.session.execute(
        text(
            """
            DO $$
            BEGIN
                IF NOT EXISTS (
                    SELECT 1
                    FROM pg_constraint
                    WHERE conname = 'uq_neoermac_uld_request_scope_requester'
                ) THEN
                    ALTER TABLE neoermac_uld_requests
                    ADD CONSTRAINT uq_neoermac_uld_request_scope_requester
                    UNIQUE (
                        gateway_id,
                        sort_date_operation_id,
                        door,
                        setup_needed,
                        requested_by_user_id
                    );
                END IF;
            END
            $$;
            """
        )
    )


def _create_missing_application_tables(existing_table_names):
    from app.models.staffing_sheet_sync import StaffingSheetSync
    StaffingSheetSync.__table__.create(bind=db.session.connection(), checkfirst=True)
    from app.models.staffing_raiden_sync import StaffingRaidenSync
    StaffingRaidenSync.__table__.create(bind=db.session.connection(), checkfirst=True)
    from app.models import NeoRainMissionOverride, NeoRainOverrideAudit
    NeoRainMissionOverride.__table__.create(bind=db.session.connection(), checkfirst=True)
    NeoRainOverrideAudit.__table__.create(bind=db.session.connection(), checkfirst=True)
    from app.models.motherbrain_google_integration_setting import NeoRainIntegrationEvent
    NeoRainIntegrationEvent.__table__.create(bind=db.session.connection(), checkfirst=True)
    from app.models import (NeoScorpionTruckDriver, NeoScorpionTruckDriverAudit, NeoScorpionVendorAccount,
        NeoScorpionVendorNight, NeoScorpionVendorRequest, NeoScorpionVendorAudit, NeoScorpionInventoryReading, NeoScorpionTopOffEvent)
    from app.models.staffing_employee_record import StaffingEmployeeRecordSetting, StaffingEmployeeRecord, StaffingEmployeeRecordEvent
    from app.models.staffing_employee_recovery import StaffingEmployeeRecovery, StaffingEmployeeRecoveryAudit
    # Parent tables already exist on production; create these after the normal
    # registry below on fresh databases as well.
    from app.models import (
        AuthRateLimitState,
        FlightApiReviewItem,
        LiveScreenRefreshSetting,
        MotherBrainAlert,
        MotherBrainAlertUserState,
        MotherBrainGoogleIntegrationSetting,
        MotherBrainParkingRule,
        MotherBrainParkingSettings,
        NeoErmacDoorSupervision,
        NeoErmacDoorPreference,
        NeoRainOperationalSetting,
        NeoRainCrewAdminAssignment,
        NeoRainDelayInfo,
        NeoRainMissionNote,
        NeoRainReportEntry,
        NeoRainStaffingPlan,
        NeoRainGoogleRolloverState,
        NeoRainFuelReviewAcknowledgement,
        NeoRainGoogleFuelValue,
        NeoRainOutboundServiceState,
        NeoSubZeroPretreatState,
        NeoSubZeroDepartureDeiceEvent,
        NeoSubZeroSetting,
        NeoSubZeroCalloutAssignment,
        NeoSubZeroUccAssignment,
        NeoSubZeroUccTruckAssignment,
        NeoSubZeroSprayRecord,
        NeoSubZeroOperationContext,
        NeoSubZeroAuditEntry,
        NeoSubZeroArchiveDelivery, NeoSubZeroArchiveCursor, NeoSubZeroArchiveCheckpoint,
        FrostDocument,
        FrostDocumentAudit,
        FrostHistoryTask,
        FrostModelArtifact,
        FrostModelRelease,
        NeoScorpionAircraftFuelSetting,
        NeoScorpionDispatcherCheck,
        NeoScorpionCallDispatchAck,
        NeoScorpionFuelAuditEntry,
        NeoScorpionFuelAssignment,
        NeoScorpionFuelingEvent,
        NeoScorpionFuelingEventTankSnapshot,
        NeoScorpionTruckInventoryAudit,
        NeoScorpionFuelCycleHistory,
        NeoScorpionFuelTankState,
        NeoScorpionFuelTruck,
        NeoScorpionFuelerNickname,
        NeoScorpionFuelWorkState,
        NeoScorpionSettings,
        NeoScorpionSpearAuditEntry,
        NeoScorpionSpearCalibrationReset,
        NeoScorpionSortAssetState,
        NeoScorpionSortFueler,
        NeoScorpionSortTruck,
        NeoScorpionTailFuelState,
        PortalAppAccess,
        SortDateParkingAssignment,
        SortDateAlpPreview,
        StaffingLeadershipAssignment,
        StaffingChangeRequest,
        StaffingChangeRequestEvent,
        StaffingChangeRequestItem,
        StaffingGroup,
        StaffingGroupMembership,
        StaffingNotification,
        StaffingOperationSchedule,
        StaffingReportingRelationship,
        StaffingTwentyCAffiliation,
        StaffingDailyAttendance,
        StaffingTimecardWeek, StaffingTimecardSlice, StaffingTimecardSegment, StaffingTimecardEdit,
        StaffingAttendanceSummary,
        StaffingAttendanceOccurrence,
        StaffingTrackerSetting, StaffingComboWorkday, StaffingAccountabilityWorkday,
        StaffingAccountabilitySource, StaffingAccountabilityResolution,
        StaffingAccountabilityCoverage, StaffingAccountabilityReconciliation,
        StaffingPerson,
        StaffingPersonQualification,
        StaffingUnit,
        StaffingWorkAssignment,
        StaffingVacationManagementCapacity,
        StaffingVacationManagementSelection,
        StaffingVacationManagementTurnResolution,
        StaffingVacationManagementTurnState,
        StaffingVacationManagementWeekOverride,
        StaffingVacationUnionCalendar,
        StaffingVacationUnionCalendarScope,
        StaffingVacationUnionSelection,
        StaffingVacationWeekConversion,
        StaffingVacationDaySelection,
        SortTimelineApiParticipation,
        SortTimelineMonthVariance,
        SortTimelineSettings,
        SortTimelineSortSetting,
        SortTimelineSpecialPollTime,
        SortTimelineUsageCounter,
    )

    for model in (
        AuthRateLimitState,
        FlightApiReviewItem,
        LiveScreenRefreshSetting,
        MotherBrainAlert,
        MotherBrainAlertUserState,
        MotherBrainGoogleIntegrationSetting,
        MotherBrainParkingRule,
        MotherBrainParkingSettings,
        NeoErmacDoorSupervision,
        NeoErmacDoorPreference,
        NeoRainOperationalSetting,
        NeoRainCrewAdminAssignment,
        NeoRainDelayInfo,
        NeoRainMissionNote,
        NeoRainReportEntry,
        NeoRainStaffingPlan,
        NeoRainGoogleRolloverState,
        NeoRainFuelReviewAcknowledgement,
        NeoRainGoogleFuelValue,
        NeoRainOutboundServiceState,
        NeoSubZeroPretreatState,
        NeoSubZeroDepartureDeiceEvent,
        NeoSubZeroSetting,
        NeoSubZeroCalloutAssignment,
        NeoSubZeroUccAssignment,
        NeoSubZeroUccTruckAssignment,
        NeoSubZeroSprayRecord,
        NeoSubZeroOperationContext,
        NeoSubZeroAuditEntry,
        NeoSubZeroArchiveDelivery, NeoSubZeroArchiveCursor, NeoSubZeroArchiveCheckpoint,
        FrostDocument,
        FrostDocumentAudit,
        FrostHistoryTask,
        FrostModelArtifact,
        FrostModelRelease,
        NeoScorpionTailFuelState,
        NeoScorpionFuelTruck,
        NeoScorpionFuelerNickname,
        NeoScorpionFuelAssignment,
        NeoScorpionDispatcherCheck,
        NeoScorpionCallDispatchAck,
        NeoScorpionFuelWorkState,
        NeoScorpionFuelTankState,
        NeoScorpionFuelingEvent,
        NeoScorpionFuelingEventTankSnapshot,
        NeoScorpionTruckInventoryAudit,
        NeoScorpionFuelCycleHistory,
        NeoScorpionFuelAuditEntry,
        NeoScorpionAircraftFuelSetting,
        NeoScorpionSettings,
        NeoScorpionSpearAuditEntry,
        NeoScorpionSpearCalibrationReset,
        NeoScorpionSortAssetState,
        NeoScorpionSortFueler,
        NeoScorpionSortTruck,
        PortalAppAccess,
        SortDateParkingAssignment,
        SortDateAlpPreview,
        StaffingPerson,
        StaffingPersonQualification,
        StaffingUnit,
        StaffingWorkAssignment,
        StaffingLeadershipAssignment,
        StaffingReportingRelationship,
        StaffingTwentyCAffiliation,
        StaffingChangeRequest,
        StaffingChangeRequestItem,
        StaffingChangeRequestEvent,
        StaffingGroup,
        StaffingGroupMembership,
        StaffingNotification,
        StaffingOperationSchedule,
        StaffingDailyAttendance,
        StaffingTimecardWeek, StaffingTimecardSlice, StaffingTimecardSegment, StaffingTimecardEdit,
        StaffingAttendanceSummary,
        StaffingAttendanceOccurrence,
        StaffingTrackerSetting, StaffingComboWorkday, StaffingAccountabilityWorkday,
        StaffingAccountabilitySource, StaffingAccountabilityResolution,
        StaffingAccountabilityCoverage, StaffingAccountabilityReconciliation,
        StaffingVacationUnionCalendar,
        StaffingVacationUnionCalendarScope,
        StaffingVacationUnionSelection,
        StaffingVacationManagementCapacity,
        StaffingVacationManagementWeekOverride,
        StaffingVacationManagementSelection,
        StaffingVacationWeekConversion,
        StaffingVacationDaySelection,
        StaffingVacationManagementTurnState,
        StaffingVacationManagementTurnResolution,
        SortTimelineSettings,
        SortTimelineApiParticipation,
        SortTimelineMonthVariance,
        SortTimelineSortSetting,
        SortTimelineSpecialPollTime,
        SortTimelineUsageCounter,
    ):
        if model.__tablename__ in existing_table_names:
            continue
        model.__table__.create(bind=db.engine, checkfirst=True)

    for model in (NeoScorpionTruckDriver, NeoScorpionTruckDriverAudit,
                  NeoScorpionVendorAccount, NeoScorpionVendorNight, NeoScorpionVendorRequest,
                  NeoScorpionVendorAudit, NeoScorpionInventoryReading, NeoScorpionTopOffEvent,
                  StaffingEmployeeRecovery, StaffingEmployeeRecoveryAudit,
                  StaffingEmployeeRecordSetting, StaffingEmployeeRecord, StaffingEmployeeRecordEvent):
        model.__table__.create(bind=db.engine, checkfirst=True)
    from app.services.neostaffing_employee_record_schema import ensure_employee_record_delivery
    from app.services.neostaffing_employee_recovery_schema import install_recovery_guards
    if isinstance(db.engine, Connection):
        # The release job owns a transaction spanning DDL, seeds and the release receipt.
        ensure_employee_record_delivery(db.engine)
        install_recovery_guards(db.engine)
    else:
        ensure_employee_record_delivery()
        with db.engine.begin() as connection:
            install_recovery_guards(connection)


def _create_google_mission_link_table():
    from app.models import SortDateGoogleMissionLink

    SortDateGoogleMissionLink.__table__.create(
        bind=db.session.connection(),
        checkfirst=True,
    )


def _create_google_live_poll_state_table():
    from app.models import MotherBrainGoogleLivePollState

    MotherBrainGoogleLivePollState.__table__.create(
        bind=db.session.connection(),
        checkfirst=True,
    )
