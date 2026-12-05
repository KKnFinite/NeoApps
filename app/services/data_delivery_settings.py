"""Gateway-owned Ermac snapshot rebuild policy, separate from screen cadence."""

from sqlalchemy import Column, Integer, Table, select

from app.extensions import db
from app.services.account_security import record_security_change
from app.services.form_feedback import FormFieldError
from app.services.node_finalization import SCHEMA, gate


REBUILD_SECONDS = (1, 5, 10, 15)
DEFAULT_REBUILD_SECONDS = 5
DELIVERY_SETTINGS = Table(
    "node_finalization_pilot_delivery_settings", SCHEMA,
    Column("gateway_id", Integer, primary_key=True),
    Column("minimum_rebuild_seconds", Integer, nullable=False),
    Column("version", Integer, nullable=False),
)


def rebuild_interval_expression(gateway_id):
    return select(DELIVERY_SETTINGS.c.minimum_rebuild_seconds).where(
        DELIVERY_SETTINGS.c.gateway_id == gateway_id).scalar_subquery()


def rebuild_setting(gateway_id):
    row = db.session.execute(select(DELIVERY_SETTINGS).where(
        DELIVERY_SETTINGS.c.gateway_id == gateway_id)).mappings().one_or_none()
    return (row["minimum_rebuild_seconds"], row["version"]) if row else (DEFAULT_REBUILD_SECONDS, 0)


def change_rebuild_setting(gateway_id, value, expected_version, actor):
    if value not in REBUILD_SECONDS:
        raise FormFieldError("minimum_rebuild_seconds", "Choose a listed rebuild interval.")
    gate(gateway_id, "ermac")
    previous, version = rebuild_setting(gateway_id)
    if version != expected_version:
        raise RebuildSettingConflict("The rebuild setting changed. Review the current value before saving.")
    if previous == value:
        return False
    values = {"minimum_rebuild_seconds": value, "version": version + 1}
    if version:
        db.session.execute(DELIVERY_SETTINGS.update().where(
            DELIVERY_SETTINGS.c.gateway_id == gateway_id).values(**values))
    else:
        db.session.execute(DELIVERY_SETTINGS.insert().values(gateway_id=gateway_id, **values))
    record_security_change("data_delivery_rebuild_interval_changed", actor,
                           gateway_id=gateway_id, previous_seconds=previous, minimum_rebuild_seconds=value)
    return True


class RebuildSettingConflict(ValueError):
    pass
