import base64
import hashlib
import json
import logging
import math
from datetime import timedelta
from time import sleep
from uuid import uuid4

import requests
from cryptography.fernet import Fernet
from flask import current_app
from sqlalchemy import or_, update
from sqlalchemy.dialects.sqlite import insert
from sqlalchemy.exc import DBAPIError

from app.device_state import as_utc, door_is_online
from app.extensions import db
from app.models import BackgroundJob, DoorInvitation, PasswordResetToken, User, utcnow
from app.security import hash_reset_token
from app.serializers import isoformat
from app.services.turso import TursoStatementError, TursoTransportError, execute_write, uses_turso

logger = logging.getLogger(__name__)
REMINDER_MINUTES = (0, 2, 5, 15, 30)


class JobLeaseBusy(Exception):
    """The job is already leased and this callback should be retried."""


def enabled():
    return bool(current_app.config.get("QSTASH_TOKEN"))


def encrypt_payload(payload):
    key = hashlib.sha256((current_app.config["SECRET_KEY"] + ":background-jobs:v1").encode()).digest()
    return Fernet(base64.urlsafe_b64encode(key)).encrypt(json.dumps(payload).encode()).decode()


def decrypt_payload(value):
    key = hashlib.sha256((current_app.config["SECRET_KEY"] + ":background-jobs:v1").encode()).digest()
    return json.loads(Fernet(base64.urlsafe_b64encode(key)).decrypt(value.encode()))


def create_job(kind, payload, *, key, due_at=None, door_id=None, user_id=None):
    existing = BackgroundJob.query.filter_by(deduplication_key=key).first()
    if existing:
        return existing
    due_at = as_utc(due_at) or utcnow()
    db.session.execute(insert(BackgroundJob).values(
        id=uuid4().hex, deduplication_key=key, kind=kind,
        payload=encrypt_payload(payload), due_at=due_at, next_dispatch_at=utcnow(),
        door_id=door_id, user_id=user_id, attempts=0, created_at=utcnow(),
    ).on_conflict_do_nothing(index_elements=["deduplication_key"]))
    return BackgroundJob.query.filter_by(deduplication_key=key).one()


def stage_job(kind, payload, *, door_id, user_id=None):
    job_id = uuid4().hex
    now = utcnow()
    job = BackgroundJob(
        id=job_id, deduplication_key=f"{kind}:{job_id}", kind=kind,
        door_id=door_id, user_id=user_id, payload=encrypt_payload(payload),
        due_at=now, next_dispatch_at=now,
    )
    db.session.add(job)
    return job


def stage_device_update(door, status_changed, transitions):
    if not enabled() or not (
        status_changed or any(transitions[key] for key in ("recovered", "firmware_changed", "update_completed"))
    ):
        return None
    payload = {
        "changed_at": isoformat(door.status_changed_at) if status_changed else None,
        "notifications_staged": True,
        "recovered": transitions["recovered"],
        "device_changed": transitions["firmware_changed"] or transitions["update_completed"],
    }
    return stage_job("device_update", payload, door_id=door.id)


def job_signal(job):
    door_id = job.door_id if job.kind == "device_update" else None
    return job.id, job.due_at, job.next_dispatch_at, door_id


def kick_device_jobs(signals):
    if not signals:
        return
    try:
        # Maintenance also publishes committed jobs if the fast handoff fails.
        if len(signals) == 1:
            job_id, due_at, next_dispatch_at, door_id = signals[0]
            send_job_message(job_id, due_at, next_dispatch_at, timeout=(0.5, 1.0), door_id=door_id)
        else:
            send_job_batch(signals)
    except (requests.RequestException, ValueError):
        logger.warning("Sensor jobs queued for maintenance recovery count=%s", len(signals))


def prepare_reminders(door):
    """Reconcile reminder jobs with the current door state and preferences."""
    jobs = BackgroundJob.query.filter_by(door_id=door.id, kind="left_open").filter(
        BackgroundJob.completed_at.is_(None)
    ).all()
    if door.last_status != "opened" or not door.status_changed_at:
        for job in jobs:
            job.completed_at = utcnow()
        return

    opening = isoformat(door.status_changed_at)
    preferences = [(door.user_id, door)] + [(item.user_id, item) for item in door.memberships]
    valid_keys = set()
    for user_id, preference in preferences:
        minutes = preference.left_open_minutes or 0
        if not preference.notifications_enabled or not minutes:
            continue
        key = f"left-open:{door.id}:{user_id}:{opening}"
        valid_keys.add(key)
        due_at = as_utc(door.status_changed_at) + timedelta(minutes=minutes)
        job = create_job(
            "left_open", {"opening": opening, "minutes": minutes},
            key=key, due_at=due_at, door_id=door.id, user_id=user_id,
        )
        if job.completed_at is None and job.cancelled_at is not None:
            job.cancelled_at = None
            job.next_dispatch_at = utcnow()
        if job.completed_at is None and as_utc(job.due_at) != due_at:
            job.due_at = due_at
            job.next_dispatch_at = utcnow()
    for job in jobs:
        if job.deduplication_key not in valid_keys:
            job.cancelled_at = utcnow()


def job_message(job_id, due_at, next_dispatch_at, door_id):
    now = utcnow()
    destination = f"{current_app.config['PUBLIC_APP_URL']}/api/internal/jobs"
    headers = {
        "Content-Type": "application/json",
        "Upstash-Deduplication-Id": f"{job_id}-{int(as_utc(next_dispatch_at).timestamp())}",
        "Upstash-Retries": "6",
        "Upstash-Retry-Delay": "min(300000, 10000 * pow(2, retried))",
        "Upstash-Timeout": "30s",
    }
    if as_utc(due_at) > now:
        headers["Upstash-Not-Before"] = str(math.ceil(as_utc(due_at).timestamp()))
    if door_id is not None:
        headers["Upstash-Flow-Control-Key"] = f"device-update-{door_id}"
        headers["Upstash-Flow-Control-Value"] = "parallelism=1"
    return {"destination": destination, "body": json.dumps({"job_id": job_id}), "headers": headers}


def send_job_message(job_id, due_at, next_dispatch_at, *, timeout, door_id=None):
    message = job_message(job_id, due_at, next_dispatch_at, door_id)
    response = requests.post(
        f"{current_app.config['QSTASH_URL']}/v2/publish/{message['destination']}",
        json={"job_id": job_id},
        headers={**message["headers"], "Authorization": f"Bearer {current_app.config['QSTASH_TOKEN']}"},
        timeout=timeout,
    )
    response.raise_for_status()


def send_job_batch(signals):
    response = requests.post(
        f"{current_app.config['QSTASH_URL']}/v2/batch",
        json=[job_message(*signal) for signal in signals],
        headers={"Authorization": f"Bearer {current_app.config['QSTASH_TOKEN']}"},
        timeout=(0.5, 1.0),
    )
    response.raise_for_status()
    results = response.json()
    if not isinstance(results, list) or len(results) != len(signals) or not all(
        isinstance(result, dict) and result.get("messageId") for result in results
    ):
        raise ValueError("QStash did not confirm all device jobs")


def close_job_transaction():
    from app.services.device_health import is_aborted_turso_transaction

    try:
        db.session.rollback()
    except (DBAPIError, ValueError) as error:
        if not is_aborted_turso_transaction(error):
            raise
        db.session().invalidate()


def write_job_state(statement, *, idempotent=True):
    if not uses_turso():
        count = db.session.execute(statement.execution_options(synchronize_session=False)).rowcount
        db.session.commit()
        return count

    close_job_transaction()
    for attempt in range(2):
        try:
            return execute_write(statement)
        except TursoStatementError as error:
            if attempt or not error.code.startswith("SQLITE_BUSY"):
                raise
        except TursoTransportError:
            if attempt or not idempotent:
                raise
        sleep(0.025)


def leased_job_update(job_id, leased_until):
    return update(BackgroundJob).where(
        BackgroundJob.id == job_id,
        BackgroundJob.lease_until == leased_until,
        BackgroundJob.completed_at.is_(None),
    )


def checkpoint_notification(job_id, leased_until, payload):
    if not write_job_state(leased_job_update(job_id, leased_until).values(payload=encrypt_payload(payload))):
        raise JobLeaseBusy()


def publish_job(job):
    if not enabled() or job.completed_at is not None or job.cancelled_at is not None:
        return False
    job_id = job.id
    due_at = job.due_at
    next_dispatch_at = job.next_dispatch_at
    door_id = job.door_id if job.kind == "device_update" else None
    close_job_transaction()
    now = utcnow()
    try:
        send_job_message(job_id, due_at, next_dispatch_at, timeout=(3, 8), door_id=door_id)
    except requests.RequestException as error:
        status = error.response.status_code if error.response is not None else None
        logger.warning("Background job publication failed job_id=%s reason=%s status=%s", job_id, type(error).__name__, status)
        next_retry = now + timedelta(minutes=5)
        published = False
    else:
        # A periodic sweep can recover jobs whose delivery retries were exhausted.
        next_retry = max(as_utc(due_at), now) + timedelta(minutes=30)
        published = True
    write_job_state(update(BackgroundJob).where(
        BackgroundJob.id == job_id,
        BackgroundJob.next_dispatch_at == next_dispatch_at,
        BackgroundJob.completed_at.is_(None),
        BackgroundJob.cancelled_at.is_(None),
    ).values(next_dispatch_at=next_retry))
    return published


def dispatch_pending(limit=20, door_id=None, kind=None):
    if not enabled():
        return 0
    now = utcnow()
    query = BackgroundJob.query.filter(
        BackgroundJob.completed_at.is_(None),
        BackgroundJob.cancelled_at.is_(None),
        BackgroundJob.next_dispatch_at <= now,
        or_(BackgroundJob.lease_until.is_(None), BackgroundJob.lease_until <= now),
    )
    if door_id is not None:
        query = query.filter_by(door_id=door_id)
    if kind is not None:
        query = query.filter_by(kind=kind)
    jobs = query.order_by(BackgroundJob.next_dispatch_at, BackgroundJob.id).limit(limit).all()
    published = 0
    for job in jobs:
        if not publish_job(job):
            break
        published += 1
    return published


def process_job(job_id):
    job = db.session.get(BackgroundJob, job_id)
    if job is None or job.completed_at is not None:
        return "completed"
    if job.cancelled_at is not None:
        return "cancelled"
    now = utcnow()
    if as_utc(job.due_at) > now:
        publish_job(job)
        return "rescheduled"
    leased_until = now + timedelta(minutes=2)
    claim = update(BackgroundJob).where(
        BackgroundJob.id == job_id,
        BackgroundJob.completed_at.is_(None),
        BackgroundJob.cancelled_at.is_(None),
        or_(BackgroundJob.lease_until.is_(None), BackgroundJob.lease_until <= now),
    ).values(lease_until=leased_until, attempts=BackgroundJob.attempts + 1)
    try:
        claimed = write_job_state(claim, idempotent=False)
    except TursoTransportError:
        # A lost reply may hide a successful claim. Verify ownership before
        # starting delivery and avoid incrementing attempts a second time.
        actual_lease = db.session.query(BackgroundJob.lease_until).filter_by(id=job_id).scalar()
        if as_utc(actual_lease) != leased_until:
            raise
        claimed = True
    if not claimed:
        raise JobLeaseBusy()
    leased_job = leased_job_update(job_id, leased_until)
    try:
        db.session.refresh(job)
        payload = decrypt_payload(job.payload)
        if job.kind == "left_open":
            deliver_reminder(job, payload)
        elif job.kind == "email":
            deliver_email(job, payload)
        elif job.kind == "notification":
            from app.services.notifications import notification_service
            notification_service.deliver_job(job, payload)
        elif job.kind == "device_update":
            from app.services.doors import deliver_device_update
            deliver_device_update(job.door_id, payload)
        elif job.kind == "cleanup":
            cleanup_expired_records()
        else:
            raise ValueError("Unsupported job type")
        # Clear sensitive contents promptly after the job finishes.
        write_job_state(leased_job.values(
            completed_at=utcnow(), lease_until=None, payload=encrypt_payload({}),
        ))
    except Exception as error:
        from app.services.device_health import is_aborted_turso_transaction

        try:
            if is_aborted_turso_transaction(error):
                db.session().invalidate()
            else:
                close_job_transaction()
            write_job_state(leased_job.values(
                lease_until=None, next_dispatch_at=utcnow() + timedelta(minutes=5),
            ))
        except Exception:
            db.session().invalidate()
            logger.exception("Could not release background job lease job_id=%s", job_id)
        raise
    return "completed"


def deliver_reminder(job, payload):
    door = job.door
    if door is None or job.user is None or door.last_status != "opened":
        return
    if isoformat(door.status_changed_at) != payload["opening"]:
        return
    preference = door if door.user_id == job.user_id else next(
        (item for item in door.memberships if item.user_id == job.user_id), None
    )
    if preference is None or not preference.notifications_enabled or not preference.left_open_minutes:
        return
    if not door_is_online(door):
        # Keep the reminder pending while the last known state is uncertain.
        raise RuntimeError("Waiting for the sensor to reconnect")
    from app.services.notifications import notification_service
    notification_service.deliver_job(job, {
        **payload,
        "title": f"{door.name} is still open",
        "body": f"{door.name} has been open for at least {preference.left_open_minutes} minutes.",
        "data": {"door_id": str(door.id), "event": "door_left_open"},
    })


def queue_email_retry(kind, record, token):
    if not enabled() or not current_app.config.get("SMTP_HOST"):
        return False
    user_id = record.user_id if kind == "password_reset" else record.invited_by_user_id
    job = create_job(
        "email", {"type": kind, "record_id": record.id, "token": token},
        key=f"email:{kind}:{record.id}:{hash_reset_token(token)}",
        user_id=user_id,
        door_id=record.door_id if kind == "invitation" else None,
        due_at=utcnow() + timedelta(seconds=30),
    )
    db.session.commit()
    publish_job(job)
    return True


def deliver_email(job, payload):
    from app.services.email import email_service
    if not current_app.config.get("SMTP_HOST"):
        raise RuntimeError("Email delivery is not configured")
    if payload["type"] == "invitation":
        record = db.session.get(DoorInvitation, payload["record_id"])
        if record is None or record.accepted_at or record.revoked_at or record.declined_at:
            return
        if as_utc(record.expires_at) <= utcnow() or record.token_hash != hash_reset_token(payload["token"]):
            return
        email_service.send_door_invitation(record, payload["token"])
    else:
        record = db.session.get(PasswordResetToken, payload["record_id"])
        if record is None or record.used_at or as_utc(record.expires_at) <= utcnow():
            return
        email_service.send_password_reset(record.user, payload["token"])


def cleanup_expired_records():
    now = utcnow()
    removed = {}
    for model, condition in (
        (BackgroundJob, or_(BackgroundJob.completed_at < now - timedelta(days=7), BackgroundJob.cancelled_at < now - timedelta(days=7))),
        (PasswordResetToken, PasswordResetToken.expires_at < now),
        (DoorInvitation, DoorInvitation.expires_at < now),
    ):
        rows = model.query.filter(condition).limit(200).all()
        for row in rows:
            db.session.delete(row)
        removed[model.__tablename__] = len(rows)
    continuation = None
    if enabled() and any(count == 200 for count in removed.values()):
        continuation = create_job(
            "cleanup", {}, key=f"cleanup:{uuid4().hex}",
            due_at=now + timedelta(seconds=30),
        )
    db.session.commit()
    if continuation:
        publish_job(continuation)
    return removed
