from datetime import datetime

from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import joinedload

from app.errors import ApiError
from app.extensions import db
from app.models import Door, DoorEvent, utcnow
from app.security import hash_door_token
from app.serializers import door_event_to_dict, door_to_dict, isoformat
from app.services.background import (
    dispatch_pending,
    enabled,
    job_signal,
    kick_device_jobs,
    prepare_reminders,
    stage_device_update,
)
from app.services.device_health import (
    commit_sensor_contact,
    publish_contact_transitions,
    record_device_contact,
)
from app.services.notifications import notification_service
from app.services.realtime import (
    DOOR_DEVICE_EVENT,
    DOOR_HEALTH_EVENT,
    DOOR_STATUS_EVENT,
    realtime_service,
)
from app.services.turso_sensor import flush_sensor_contact


def create_door_for_user(user, name, token, location=None):
    door = Door(
        user_id=user.id,
        name=name,
        location=location,
        token_hash=hash_door_token(token),
    )
    db.session.add(door)

    try:
        db.session.commit()
    except IntegrityError as exc:
        db.session.rollback()
        raise ApiError("Door token is already registered.", 409, "duplicate_token") from exc

    return door


def update_door_status(token, status, device_name=None, firmware_version=None):
    token_hash = hash_door_token(token)

    def write():
        return _record_door_status(token_hash, status, device_name, firmware_version)

    payload, signals, door, event, previous_status, transitions = commit_sensor_contact(write)
    if enabled():
        kick_device_jobs(signals)
    else:
        if event is not None:
            realtime_service.publish_door_status_changed(door, event)
            notification_service.send_door_status_changed(door, previous_status)
        publish_contact_transitions(door, transitions)
    return payload


def _record_door_status(token_hash, status, device_name, firmware_version):
    door = (
        Door.query.options(joinedload(Door.memberships))
        .filter_by(token_hash=token_hash)
        .first()
    )
    if door is None:
        raise ApiError("Unknown door token.", 404, "unknown_door_token")

    previous_status = door.last_status
    status_changed = previous_status != status
    received_at = utcnow()
    transitions = record_device_contact(
        door,
        device_name=device_name,
        firmware_version=firmware_version,
        received_at=received_at,
    )

    door.last_status = status

    event = None
    jobs = []
    if status_changed:
        door.status_changed_at = received_at
        event = DoorEvent(
            door_id=door.id,
            status=status,
            device_name=device_name,
            received_at=received_at,
        )
        db.session.add(event)
        if enabled():
            jobs.extend(notification_service.stage_door_status_notifications(door, previous_status, event))
        else:
            prepare_reminders(door)
    job = stage_device_update(door, status_changed, transitions)
    if job is not None:
        jobs.append(job)
    signals = [job_signal(job) for job in jobs]
    flush_sensor_contact(door, event=event, jobs=jobs)
    payload = {
        "door": door_to_dict(door),
        "event": door_event_to_dict(event) if event else None,
        "status_changed": status_changed,
    }
    return payload, signals, door, event, previous_status, transitions


def deliver_device_update(door_id, payload):
    door = Door.query.options(joinedload(Door.memberships)).filter_by(id=door_id).first()
    if door is None:
        return

    publications = []
    if payload["changed_at"] is not None:
        changed_at = datetime.fromisoformat(payload["changed_at"])
        event = DoorEvent.query.filter_by(door_id=door_id, received_at=changed_at).first()
        if event is not None:
            # Jobs queued before notifications were staged with the sensor report.
            if not payload.get("notifications_staged"):
                notification_service.send_door_status_changed(door, payload["previous_status"], event=event)
            if payload["changed_at"] == isoformat(door.status_changed_at):
                prepare_reminders(door)
                publications.extend(realtime_service.door_update_publications(door, DOOR_STATUS_EVENT, event))
    if payload["recovered"] and door.offline_since is None:
        publications.extend(realtime_service.door_update_publications(door, DOOR_HEALTH_EVENT, reason="online"))
    if payload["device_changed"]:
        publications.extend(realtime_service.door_update_publications(door, DOOR_DEVICE_EVENT))

    db.session.commit()
    realtime_service.publish_updates(publications)
    dispatch_pending(door_id=door_id, kind="left_open" if payload.get("notifications_staged") else None)
