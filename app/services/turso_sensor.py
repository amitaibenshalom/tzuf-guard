"""Write sensor contacts in a single Turso HTTP transaction."""

import logging

from flask import current_app
from sqlalchemy import inspect

from app.errors import ApiError
from app.extensions import db
from app.models import utcnow
from app.services.turso import (
    TursoStatementError,
    TursoTransportError,
    encode_argument,
    execute_pipeline,
    uses_turso,
)

logger = logging.getLogger(__name__)


class SensorWriteConflict(Exception):
    """A batch was rolled back or its input snapshot was superseded."""


def flush_sensor_contact(door, *, event=None, jobs=()):
    if not uses_turso() or not current_app.config.get("QSTASH_TOKEN"):
        db.session.flush()
        return
    write_turso_contact(door, event=event, jobs=jobs)


def write_turso_contact(door, *, event=None, jobs=()):
    previous_update = door.updated_at
    door.updated_at = utcnow()
    state = inspect(door)
    changes = {
        column.key: getattr(door, column.key)
        for column in state.mapper.column_attrs
        if state.attrs[column.key].history.has_changes()
    }
    assignments = ", ".join(f"{name} = ?" for name in changes)
    statements = [
        (
            f"UPDATE doors SET {assignments} WHERE id = ? AND token_hash = ? AND updated_at = ?",
            [*changes.values(), door.id, door.token_hash, previous_update],
        ),
    ]
    if event is not None:
        statements.append((
            "INSERT INTO door_events (door_id, status, device_name, received_at) "
            "SELECT ?, ?, ?, ? WHERE changes() = 1",
            [door.id, event.status, event.device_name, event.received_at],
        ))
    for job in jobs:
        statements.append((
            "INSERT INTO background_jobs (id, deduplication_key, kind, door_id, user_id, payload, "
            "due_at, next_dispatch_at, attempts, created_at) "
            "SELECT ?, ?, ?, ?, ?, ?, ?, ?, 0, ? WHERE changes() = 1",
            [job.id, job.deduplication_key, job.kind, door.id, job.user_id, job.payload,
             job.due_at, job.next_dispatch_at, job.due_at],
        ))

    # The ORM objects serve as a snapshot for the response. Release the read
    # connection before Turso opens the write transaction on the server.
    db.session.expunge_all()
    db.session.rollback()
    results = execute_batch(statements)
    if results[0]["affected_row_count"] != 1:
        raise SensorWriteConflict()
    if event is not None:
        event.id = int(results[1]["last_insert_rowid"])


def execute_batch(statements):
    steps = [{"stmt": {"sql": "BEGIN IMMEDIATE", "want_rows": False}}]
    for sql, args in [*statements, ("COMMIT", [])]:
        steps.append({
            "condition": {"type": "ok", "step": len(steps) - 1},
            "stmt": {"sql": sql, "args": [encode_argument(value) for value in args], "want_rows": False},
        })
    try:
        result = execute_pipeline({"type": "batch", "batch": {"steps": steps}})
        errors = [error for error in result["step_errors"] if error is not None]
        if not errors and result["step_results"][-1] is not None:
            return result["step_results"][1:-1]
        codes = [error.get("code") or "UNKNOWN" for error in errors]
    except TursoStatementError as error:
        codes = [error.code]
    except (TursoTransportError, KeyError, IndexError, TypeError, ValueError) as error:
        # A lost response can be ambiguous. Let the ESP resend its state.
        reason = str(error) if isinstance(error, TursoTransportError) else type(error).__name__
        logger.warning("Turso sensor batch response unavailable: %s", reason)
        raise ApiError("Sensor report could not be confirmed. Retry shortly.", 503, "sensor_retry") from error

    if any(code.startswith("SQLITE_BUSY") for code in codes):
        raise SensorWriteConflict()
    logger.error("Turso sensor batch was rejected: %s", codes)
    raise ApiError("Sensor report could not be saved. Retry shortly.", 503, "sensor_retry")
