"""Exit nonzero if a silent independent PostgreSQL commit misses the Ermac grace deadline."""

from datetime import timedelta, timezone
import json
from pathlib import Path
import sys
from unittest.mock import patch

from sqlalchemy import text

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from app.extensions import db
from app.services.node_finalization import current_state
from tests.test_neoermac_snapshot_pilot import OPEN, disposable_fixture, set_session, state_path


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


if __name__ == "__main__":
    result = check()
    print(json.dumps(result))
    sys.exit(0 if result["on_time"] else 1)
