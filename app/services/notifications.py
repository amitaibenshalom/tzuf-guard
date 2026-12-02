import logging

import requests
from flask import current_app

from app.extensions import db
from app.models import PushDevice
from app.serializers import isoformat

logger = logging.getLogger(__name__)

EXPO_PUSH_URL = "https://exp.host/--/api/v2/push/send"


class NotificationService:
    def send_door_status_changed(self, door, previous_status, *, event=None):
        if not current_app.config["NOTIFICATIONS_ENABLED"]:
            return
        recipients, payload = self._door_status_notification(door, previous_status, event)
        self._send_to_users(
            recipients,
            payload["title"],
            payload["body"],
            payload["data"],
            queue_key=f"door-event:{event.id}" if event is not None else None,
        )

    def stage_door_status_notifications(self, door, previous_status, event):
        from app.services.background import stage_job

        if not current_app.config["NOTIFICATIONS_ENABLED"]:
            return []
        recipients, payload = self._door_status_notification(door, previous_status, event)
        return [
            stage_job("notification", payload, door_id=door.id, user_id=user_id)
            for user_id in recipients
        ]

    def _door_status_notification(self, door, previous_status, event):
        recipients = {membership.user_id for membership in door.memberships if membership.notifications_enabled}
        if door.notifications_enabled:
            recipients.add(door.user_id)
        location = f" in {door.location}" if door.location else ""
        status = door.last_status if event is None else event.status
        changed_at = door.status_changed_at if event is None else event.received_at
        if status == "opened":
            title = f"🚨 {door.name} opened!"
            body = f"🚪 Someone opened {door.name}{location}."
        else:
            title = f"✅ {door.name} closed"
            body = f"🔒 {door.name}{location} closed." if event else f"🔒 {door.name}{location} is now closed."

        data = {
            "door_id": str(door.id),
            "status": status,
            "previous_status": previous_status or "",
            "status_changed_at": isoformat(changed_at),
        }
        if event is not None and event.id is not None:
            data["event_id"] = event.id
        elif event is not None:
            data["event"] = "door_status_changed"
        return recipients, {"title": title, "body": body, "data": data}

    def send_sensor_offline(self, door):
        if not current_app.config["NOTIFICATIONS_ENABLED"]:
            return

        recipients = []
        if door.notifications_enabled:
            recipients.append(door.user_id)
        recipients.extend(
            membership.user_id
            for membership in door.memberships
            if membership.notifications_enabled
        )
        location = f" in {door.location}" if door.location else ""
        self._send_to_users(
            recipients,
            f"{door.name} sensor is offline",
            f"No signal has been received from {door.name}{location} for 10 minutes.",
            {"door_id": str(door.id), "event": "sensor_offline"},
            defer=True,
        )

    def _send_to_users(self, user_ids, title, body, data, defer=False, queue_key=None):
        from app.services.background import create_job, enabled, process_job, publish_job
        if enabled():
            from uuid import uuid4
            for user_id in set(user_ids):
                job = create_job(
                    "notification", {"title": title, "body": body, "data": data or {}},
                    key=f"{queue_key}:{user_id}" if queue_key else f"notification:{uuid4().hex}",
                    user_id=user_id,
                    door_id=int(data["door_id"]) if data and data.get("door_id") else None,
                )
                if defer or queue_key:
                    continue
                db.session.commit()
                try:
                    process_job(job.id)
                except Exception:
                    logger.warning("Notification retry queued job_id=%s", job.id)
                    publish_job(job)
            if defer:
                db.session.commit()
            return
        for user_id in set(user_ids):
            devices = PushDevice.query.filter_by(user_id=user_id).all()
            for device in devices:
                self.send_push(device, title, body, data)

    def deliver_job(self, job, payload):
        from app.services.background import checkpoint_notification, close_job_transaction

        if not current_app.config["NOTIFICATIONS_ENABLED"] or job.user is None:
            return
        if job.door_id:
            door = job.door
            if door is None:
                return
            preference = door if door.user_id == job.user_id else next(
                (item for item in door.memberships if item.user_id == job.user_id), None
            )
            if preference is None or not preference.notifications_enabled:
                return
            data = payload.get("data", {})
            opening = data.get("status_changed_at")
            is_door_event = "event_id" in data or data.get("event") == "door_status_changed"
            if opening and not is_door_event and opening != isoformat(door.status_changed_at):
                return
            if data.get("event") == "sensor_offline":
                from app.device_state import door_is_online
                if door_is_online(door):
                    return

        delivered = payload.setdefault("delivered", [])
        job_id, leased_until = job.id, job.lease_until
        devices = PushDevice.query.filter_by(user_id=job.user_id).all()
        for device in devices:
            db.session.expunge(device)
        close_job_transaction()
        failed = False
        for device in devices:
            delivery_key = f"expo:{device.id}"
            if delivery_key in delivered:
                continue
            if self.send_push(device, payload["title"], payload["body"], payload.get("data")):
                delivered.append(delivery_key)
                checkpoint_notification(job_id, leased_until, payload)
            else:
                failed = True

        if failed:
            raise RuntimeError("Some notification deliveries failed")

    def send_push(self, push_device, title, body, data=None):
        token = push_device.push_token

        if not token or not token.startswith(("ExponentPushToken[", "ExpoPushToken[")):
            logger.warning("Skipping invalid Expo push token id=%s", push_device.id)
            return True

        payload = {
            "to": token,
            "title": title,
            "body": body,
            "data": data or {},
            "sound": "default",
            "priority": "high",
        }

        try:
            response = requests.post(
                EXPO_PUSH_URL,
                json=payload,
                headers={
                    "Accept": "application/json",
                    "Content-Type": "application/json",
                },
                timeout=10,
            )
            response.raise_for_status()
            result = response.json()

            ticket = result.get("data", {})
            if ticket.get("status") == "error":
                logger.warning(
                    "Expo push failed token_id=%s details=%s",
                    push_device.id,
                    ticket,
                )
                if ticket.get("details", {}).get("error") == "DeviceNotRegistered":
                    db.session.delete(push_device)
                    db.session.commit()
                    return True
                return False

            logger.info("Expo push sent token_id=%s ticket=%s", push_device.id, ticket)
            return True

        except requests.RequestException:
            logger.exception("Expo push request failed token_id=%s", push_device.id)
            return False


notification_service = NotificationService()
