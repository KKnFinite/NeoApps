"""Exit nonzero if a silent independent PostgreSQL commit misses the Ermac grace deadline."""

from datetime import timedelta, timezone
import json
import os
from pathlib import Path
import re
import subprocess
import sys
from unittest.mock import Mock, patch

from sqlalchemy import text

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from app.extensions import db
from app.services.node_finalization import current_state
from tests.test_neoermac_snapshot_pilot import OPEN, URI, disposable_fixture, make_app, set_session, state_path


def check():
    with disposable_fixture() as (app, operation, _, _):
        app.config["NEOERMAC_PILOT_ARM_DEADLINES"] = True
        start = OPEN.astimezone(timezone.utc).replace(tzinfo=None)
        client = app.test_client()
        set_session(app, client)
        try:
            with patch("app.services.background_deadlines.utcnow", return_value=start):
                assert client.get(state_path("view-outbound")).json["lifecycle"]["state"] == "live"
                with app.app_context():
                    # An entirely separate transaction. There is no Flask Session commit
                    # hook, viewer request or application restart after this writer exits.
                    with db.engine.begin() as writer:
                        affected = writer.execute(text("UPDATE sort_date_missions SET ramp_load_completed_at_utc=:at "
                                                       "WHERE sort_date_operation_id=:op"),
                                                  {"at": start, "op": operation}).rowcount
                app.config["CURRENT_GATEWAY_LOCAL_DATETIME_OVERRIDE"] = OPEN + timedelta(minutes=15)
                with app.app_context():
                    before = current_state(operation, "ermac")
                    armed = len(app.extensions.get("bounded_transition_deadlines", {}).get("entries", {}))
                after = client.get(state_path("view-outbound")).json["lifecycle"]
                return {"missions_updated": affected, "phase_before_next_viewer": before["phase"],
                        "deadline_before_next_viewer": str(before["deadline"]) if before["deadline"] else None,
                        "armed_one_shots": armed, "phase_at_first_demand_after_grace": after["state"],
                        "on_time": after["state"] == "finalized"}
        finally:
            # The clock is simulated. Do not leave a timer touching a discarded fixture.
            for _, _, timer in app.extensions.get("bounded_transition_deadlines", {}).get("entries", {}).values():
                timer.cancel()


def commit_then_exit(schema, directory):
    if not re.fullmatch(r"neo87_[0-9a-f]{32}", schema):
        raise ValueError("Expected a generated disposable fixture schema.")
    app = make_app(URI, schema, pilot=directory)
    with app.app_context(), patch("app.services.neoermac_snapshot_pilot.arm_deadline",
                                  side_effect=lambda *args, **kwargs: os._exit(87)):
        db.session.execute(text("UPDATE sort_date_missions SET ramp_load_completed_at_utc=:at"),
                           {"at": OPEN.astimezone(timezone.utc).replace(tzinfo=None)})
        db.session.commit()
    raise AssertionError("Fixture writer never reached post-commit handoff")


def check_survivor():
    from app.services.background_deadlines import ArchiveDeadlines
    with disposable_fixture() as (app, op, directory, schema):
        app.config["NEOERMAC_PILOT_ARM_DEADLINES"] = True
        start = OPEN.astimezone(timezone.utc).replace(tzinfo=None)
        client = app.test_client()
        set_session(app, client)
        with app.app_context(), patch("app.services.background_deadlines.utcnow", return_value=start):
            archive = ArchiveDeadlines(app, Mock())
            archive.recover_node_deadlines(start)
        writer = subprocess.run([sys.executable, __file__, "--fixture-writer", schema, directory], timeout=45)
        if writer.returncode != 87:
            raise RuntimeError(f"Fixture writer exited before the requested crash point: {writer.returncode}")
        app.config["CURRENT_GATEWAY_LOCAL_DATETIME_OVERRIDE"] += timedelta(minutes=15)
        with app.app_context():
            archive.recover_node_deadlines(start + timedelta(minutes=15))
            row = current_state(op, "ermac")
            armed = len(app.extensions.get("bounded_transition_deadlines", {}).get("entries", {}))
        later = client.get(state_path("view-outbound")).json["lifecycle"]
        return {"phase_before_next_viewer": row["phase"], "persisted_deadline": str(row["deadline"]),
                "survivor_one_shots": armed, "phase_at_first_demand_after_grace": later["state"],
                "on_time": row["phase"] == "finalized"}


if __name__ == "__main__":
    if sys.argv[1:2] == ["--fixture-writer"]:
        commit_then_exit(*sys.argv[2:])
    result = {"independent_sql": check(), "participating_writer_exit": check_survivor()}
    print(json.dumps(result))
    sys.exit(0 if all(arm["on_time"] for arm in result.values()) else 1)
