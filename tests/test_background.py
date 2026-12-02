import json
from datetime import timedelta

import pytest
import requests

from app.extensions import db
from app.models import BackgroundJob, Door, DoorEvent, DoorMembership, PushDevice, User, utcnow
from app.serializers import isoformat
from app.services.background import decrypt_payload, dispatch_pending, prepare_reminders, process_job
from .conftest import auth_headers, qstash_headers, register_user


def make_open_door(client, auth, app, minutes=5):
    result = client.post("/api/doors", headers=auth, json={"name": "Front door"}).get_json()
    door_id = result["door"]["id"]
    client.patch(f"/api/doors/{door_id}", headers=auth, json={"left_open_minutes": minutes})
    client.post("/api/door-status", json={"token": result["provisioning_token"], "status": "opened"})
    door = db.session.get(Door, door_id)
    return door, result["provisioning_token"]


def make_reminder_due(door):
    door.status_changed_at = utcnow() - timedelta(minutes=6)
    prepare_reminders(door)
    db.session.commit()
    return BackgroundJob.query.filter_by(door_id=door.id, kind="left_open", completed_at=None, cancelled_at=None).one()


def test_qstash_verifies_body_url_and_rotated_key(client, app):
    path = "/api/internal/jobs"
    body = json.dumps({"job_id": "0" * 32})
    valid = qstash_headers(app, path, body)
    assert client.post(path, data=body, headers=valid).status_code == 200
    assert client.post(path, data=body + " ", headers=valid).status_code == 401
    wrong_url = qstash_headers(app, "/api/internal/cleanup", body)
    assert client.post(path, data=body, headers=wrong_url).status_code == 401
    next_key = qstash_headers(app, path, body, app.config["QSTASH_NEXT_SIGNING_KEY"])
    assert client.post(path, data=body, headers=next_key).status_code == 200


def test_reminder_sends_once_and_closed_openings_are_obsolete(client, auth, app, monkeypatch):
    door, token = make_open_door(client, auth, app)
    job = make_reminder_due(door)
    db.session.add(PushDevice(user_id=door.user_id, platform="android", push_token="ExponentPushToken[test]"))
    db.session.commit()
    sent = []
    monkeypatch.setattr("app.services.notifications.notification_service.send_push", lambda *args: sent.append(args) or True)
    assert process_job(job.id) == "completed"
    assert process_job(job.id) == "completed"
    assert len(sent) == 1
    client.post("/api/door-status", json={"token": token, "status": "closed"})
    client.post("/api/door-status", json={"token": token, "status": "opened"})
    pending = BackgroundJob.query.filter_by(door_id=door.id, kind="left_open", completed_at=None).one()
    client.post("/api/door-status", json={"token": token, "status": "closed"})
    sent.clear()
    process_job(pending.id)
    assert sent == []


def test_reminder_preferences_are_personal_and_can_be_reenabled(client, auth, app):
    door, _token = make_open_door(client, auth, app)
    owner_job = BackgroundJob.query.filter_by(door_id=door.id, kind="left_open").one()
    client.patch(f"/api/doors/{door.id}", headers=auth, json={"left_open_minutes": 0})
    assert owner_job.cancelled_at is not None
    client.patch(f"/api/doors/{door.id}", headers=auth, json={"left_open_minutes": 15})
    assert owner_job.cancelled_at is None
    assert decrypt_payload(owner_job.payload)["opening"] == isoformat(door.status_changed_at)
    member_response = register_user(client, "member@example.com").get_json()
    member_id = member_response["user"]["id"]
    db.session.add(DoorMembership(door_id=door.id, user_id=member_id))
    db.session.commit()
    response = client.patch(f"/api/doors/{door.id}", headers=auth_headers(member_response["access_token"]), json={"left_open_minutes": 2})
    assert response.get_json()["door"]["left_open_minutes"] == 2
    assert door.left_open_minutes == 15
    assert BackgroundJob.query.filter_by(door_id=door.id, kind="left_open", user_id=member_id).count() == 1
    assert client.patch(f"/api/doors/{door.id}", headers=auth, json={"left_open_minutes": True}).status_code == 400
    assert client.patch(f"/api/doors/{door.id}", headers=auth, json={"left_open_minutes": 3}).status_code == 400


def test_reminder_defers_offline_and_retries_only_failed_devices(client, auth, app, monkeypatch):
    door, _token = make_open_door(client, auth, app)
    job = make_reminder_due(door)
    door.last_seen_at = utcnow() - timedelta(minutes=11)
    db.session.commit()
    with pytest.raises(RuntimeError, match="reconnect"):
        process_job(job.id)
    assert job.completed_at is None
    assert job.lease_until is None
    door.last_seen_at = utcnow()
    first = PushDevice(user_id=door.user_id, platform="android", push_token="ExponentPushToken[first]")
    second = PushDevice(user_id=door.user_id, platform="android", push_token="ExponentPushToken[second]")
    db.session.add_all([first, second])
    db.session.commit()
    attempts = []
    def send(device, *_args):
        attempts.append(device.id)
        return device.id == first.id
    monkeypatch.setattr("app.services.notifications.notification_service.send_push", send)
    with pytest.raises(RuntimeError, match="deliveries"):
        process_job(job.id)
    assert job.completed_at is None
    monkeypatch.setattr("app.services.notifications.notification_service.send_push", lambda device, *_args: attempts.append(device.id) or True)
    process_job(job.id)
    assert attempts.count(first.id) == 1
    assert attempts.count(second.id) == 2


def test_revoked_member_does_not_receive_reminder(client, auth, app, monkeypatch):
    door, _token = make_open_door(client, auth, app, minutes=0)
    member_response = register_user(client, "removed@example.com").get_json()
    membership = DoorMembership(door_id=door.id, user_id=member_response["user"]["id"], left_open_minutes=5)
    db.session.add(membership)
    db.session.commit()
    job = make_reminder_due(door)
    db.session.delete(membership)
    db.session.commit()
    sent = []
    monkeypatch.setattr("app.services.notifications.notification_service.deliver_job", lambda *args: sent.append(args))
    process_job(job.id)
    assert sent == []


def test_failed_publication_keeps_recoverable_jobs(client, auth, app, monkeypatch):
    app.config["QSTASH_TOKEN"] = "test-token"
    calls = []
    def unavailable(url, **kwargs):
        calls.append((url, kwargs))
        raise requests.ConnectionError("offline")
    monkeypatch.setattr("app.services.background.requests.post", unavailable)
    door, _token = make_open_door(client, auth, app)
    jobs = BackgroundJob.query.filter_by(door_id=door.id, completed_at=None).all()
    assert jobs
    assert calls
    for url, arguments in calls:
        if url.endswith("/v2/batch"):
            for message in arguments["json"]:
                assert set(json.loads(message["body"])) == {"job_id"}
                assert ":" not in message["headers"]["Upstash-Deduplication-Id"]
            assert "Upstash-Flow-Control-Key" not in arguments["json"][0]["headers"]
            assert arguments["json"][-1]["headers"]["Upstash-Flow-Control-Value"] == "parallelism=1"
        else:
            assert set(arguments["json"]) == {"job_id"}
            assert ":" not in arguments["headers"]["Upstash-Deduplication-Id"]
    for job in jobs:
        job.next_dispatch_at = utcnow() - timedelta(seconds=1)
    db.session.commit()
    class Accepted:
        def raise_for_status(self):
            return None
    monkeypatch.setattr("app.services.background.requests.post", lambda *args, **kwargs: Accepted())
    assert dispatch_pending() == len(jobs)


def test_sensor_retries_a_rolled_back_transaction_without_duplicate_work(client, auth, app, monkeypatch):
    door = client.post("/api/doors", headers=auth, json={"name": "Door"}).get_json()
    app.config["QSTASH_TOKEN"] = "test-token"
    session = db.session()
    commit = session.commit
    rollbacks = []
    signalled = []

    def commit_with_one_idle_failure():
        if not rollbacks:
            try:
                raise ValueError("SQLITE_BUSY: interactive transaction was rolled back because the stream was idle")
            except ValueError:
                raise ValueError("SQLITE_UNKNOWN: cannot rollback - no transaction is active")
        commit()

    def invalidate():
        rollbacks.append(True)
        session.rollback()  # Preserve the in-memory SQLite connection in this test.

    def send(signals):
        assert not session.in_transaction()
        signalled.extend(signal[0] for signal in signals)

    monkeypatch.setattr(session, "commit", commit_with_one_idle_failure)
    monkeypatch.setattr(session, "invalidate", invalidate)
    monkeypatch.setattr("app.services.background.send_job_batch", send)

    report = {"token": door["provisioning_token"], "status": "opened"}
    first = client.post("/api/door-status", json=report)
    duplicate = client.post("/api/door-status", json=report)
    assert first.status_code == duplicate.status_code == 200
    assert first.get_json()["status_changed"] is True
    assert duplicate.get_json()["status_changed"] is False
    assert len(rollbacks) == 1
    assert DoorEvent.query.count() == 1
    assert signalled == [
        BackgroundJob.query.filter_by(kind="notification").one().id,
        BackgroundJob.query.filter_by(kind="device_update").one().id,
    ]


def test_turso_sensor_batch_retries_a_superseded_snapshot_atomically(client, auth, app, monkeypatch):
    from app.services.turso_sensor import encode_argument, write_turso_contact

    created = client.post("/api/doors", headers=auth, json={"name": "Door"}).get_json()
    door_id = created["door"]["id"]
    app.config["QSTASH_TOKEN"] = "test-token"
    changes = []

    def execute(statements):
        connection = db.engine.raw_connection()
        try:
            cursor = connection.cursor()
            if not changes:
                cursor.execute("UPDATE doors SET name = ?, updated_at = ? WHERE id = ?", [
                    "Renamed concurrently", encode_argument(utcnow())["value"], door_id,
                ])
                connection.commit()
            cursor.execute("BEGIN IMMEDIATE")
            results = []
            for sql, args in statements:
                cursor.execute(sql, [encode_argument(value).get("value") for value in args])
                results.append({"affected_row_count": cursor.rowcount, "last_insert_rowid": cursor.lastrowid})
            connection.commit()
            changes.append([result["affected_row_count"] for result in results])
            return results
        finally:
            connection.close()

    monkeypatch.setattr("app.services.doors.flush_sensor_contact", write_turso_contact)
    monkeypatch.setattr("app.services.turso_sensor.execute_batch", execute)
    monkeypatch.setattr("app.services.background.send_job_batch", lambda signals: None)
    report = client.post("/api/door-status", json={"token": created["provisioning_token"], "status": "opened"})
    assert report.status_code == 200
    assert report.get_json()["door"]["name"] == "Renamed concurrently"
    assert changes == [[0, 0, 0, 0], [1, 1, 1, 1]]
    assert report.get_json()["event"]["id"] == DoorEvent.query.one().id
    assert report.get_json()["event"]["door_id"] == door_id
    assert BackgroundJob.query.filter_by(kind="device_update").count() == 1
    assert BackgroundJob.query.filter_by(kind="notification").count() == 1


def test_push_delivers_while_live_update_is_still_queued(client, auth, app, monkeypatch):
    result = client.post("/api/doors", headers=auth, json={"name": "Door"}).get_json()
    door_id = result["door"]["id"]
    client.patch(f"/api/doors/{door_id}", headers=auth, json={"left_open_minutes": 5})
    client.post("/api/push-devices", headers=auth, json={
        "platform": "android", "push_token": "ExponentPushToken[test]",
    })
    app.config.update(QSTASH_TOKEN="test-token", ABLY_API_KEY="name:secret")
    publications = []

    def publish(_key, messages):
        assert not db.session().in_transaction()
        publications.extend(messages)

    def unavailable(*args, **kwargs):
        raise requests.Timeout("QStash unavailable")

    monkeypatch.setattr("app.services.background.send_job_message", unavailable)
    monkeypatch.setattr("app.services.background.send_job_batch", unavailable)
    monkeypatch.setattr("app.services.realtime.RealtimeService._publish", staticmethod(publish))
    report = client.post("/api/door-status", json={"token": result["provisioning_token"], "status": "opened"})

    assert report.status_code == 200
    assert publications == []
    job = BackgroundJob.query.filter_by(kind="device_update").one()
    assert job.completed_at is None
    notification = BackgroundJob.query.filter_by(kind="notification").one()
    sent = []

    def send(device, *_args):
        assert not db.session().in_transaction()
        sent.append(device.push_token)
        return True

    monkeypatch.setattr("app.services.notifications.notification_service.send_push", send)
    assert process_job(notification.id) == process_job(notification.id) == "completed"
    assert sent == ["ExponentPushToken[test]"]
    assert job.completed_at is None

    path = "/api/internal/jobs"
    body = json.dumps({"job_id": job.id})
    for _ in range(2):
        callback = client.post(path, data=body, headers=qstash_headers(app, path, body))
        assert callback.status_code == 200
    assert [event for _, event, _ in publications] == ["door.status.changed"]
    assert publications[0][2]["event"] == report.get_json()["event"]
    assert BackgroundJob.query.filter_by(kind="left_open", completed_at=None).count() == 1
    assert BackgroundJob.query.filter_by(kind="notification").count() == 1


def test_superseded_device_update_keeps_history_without_publishing_stale_state(client, auth, app, monkeypatch):
    result = client.post("/api/doors", headers=auth, json={"name": "Door"}).get_json()
    client.post("/api/push-devices", headers=auth, json={
        "platform": "android", "push_token": "ExponentPushToken[test]",
    })
    app.config.update(QSTASH_TOKEN="test-token", ABLY_API_KEY="name:secret")
    publications = []
    monkeypatch.setattr("app.services.background.send_job_message", lambda *args, **kwargs: None)
    monkeypatch.setattr("app.services.background.send_job_batch", lambda signals: None)
    monkeypatch.setattr(
        "app.services.realtime.RealtimeService._publish",
        staticmethod(lambda _key, messages: publications.extend(messages)),
    )
    for status in ("opened", "closed"):
        assert client.post(
            "/api/door-status", json={"token": result["provisioning_token"], "status": status},
        ).status_code == 200
    earlier, later = BackgroundJob.query.filter_by(kind="device_update").order_by(BackgroundJob.created_at).all()

    assert process_job(later.id) == process_job(earlier.id) == "completed"
    assert [payload["door"]["last_status"] for _, _, payload in publications] == ["closed"]
    assert DoorEvent.query.count() == 2
    sent = []
    monkeypatch.setattr(
        "app.services.notifications.notification_service.send_push",
        lambda _device, _title, _body, data: sent.append((data["status_changed_at"], data["status"])) or True,
    )
    for notification in BackgroundJob.query.filter_by(kind="notification").all():
        assert process_job(notification.id) == "completed"
    assert [status for _, status in sorted(sent)] == ["opened", "closed"]


def test_job_releases_lease_after_turso_rollback(client, auth, app, monkeypatch):
    from app.services.background import create_job

    job = create_job("notification", {}, key="worker-rollback", user_id=User.query.one().id)
    job.lease_until = utcnow() + timedelta(minutes=1)
    db.session.commit()
    path = "/api/internal/jobs"
    body = json.dumps({"job_id": job.id})
    headers = qstash_headers(app, path, body)
    busy = client.post(path, data=body, headers=headers)
    assert busy.status_code == 503
    assert busy.get_json()["error"]["code"] == "job_busy"
    assert job.attempts == 0
    job.lease_until = None
    db.session.commit()

    resets = []
    session = db.session()

    def invalidate():
        resets.append(True)
        session.rollback()  # Keep the in-memory SQLite connection available.

    def aborted(*args):
        raise ValueError("SQLITE_BUSY: interactive transaction was rolled back because the stream was idle")

    monkeypatch.setattr(session, "invalidate", invalidate)
    monkeypatch.setattr("app.services.notifications.notification_service.deliver_job", aborted)
    assert client.post(path, data=body, headers=headers).status_code == 503
    assert resets == [True]
    assert job.lease_until is None
    assert job.completed_at is None

    monkeypatch.setattr("app.services.notifications.notification_service.deliver_job", lambda *args: None)
    assert client.post(path, data=body, headers=headers).status_code == 200
    assert job.attempts == 2
    assert job.completed_at is not None


def test_turso_claim_recovers_lost_reply_without_multiple_pushes(client, auth, app, monkeypatch):
    from app.services.background import create_job
    from app.services.turso import TursoStatementError, TursoTransportError

    user_id = User.query.one().id
    db.session.add(PushDevice(user_id=user_id, platform="android", push_token="ExponentPushToken[test]"))
    job = create_job("notification", {"title": "Door opened", "body": "Test"}, key="lost-claim", user_id=user_id)
    db.session.commit()
    job_id = job.id
    claims = []
    pushes = []

    def execute(command):
        assert command["type"] == "execute"
        assert not db.session().in_transaction()
        statement = command["stmt"]
        sql = statement["sql"]
        is_claim = "attempts=" in sql
        if is_claim:
            claims.append(sql)
            if len(claims) == 1:
                raise TursoStatementError("SQLITE_BUSY")
        connection = db.engine.raw_connection()
        try:
            cursor = connection.cursor()
            cursor.execute(sql, [arg.get("value") for arg in statement["args"]])
            count = cursor.rowcount
            connection.commit()
        finally:
            connection.close()
        if is_claim:
            raise TursoTransportError("ReadTimeout")
        return {"affected_row_count": count}

    monkeypatch.setattr("app.services.background.uses_turso", lambda: True)
    monkeypatch.setattr("app.services.turso.execute_pipeline", execute)
    monkeypatch.setattr(
        "app.services.notifications.notification_service.send_push",
        lambda device, *_args: pushes.append(device.id) or True,
    )

    assert process_job(job_id) == process_job(job_id) == "completed"
    assert len(claims) == 2
    assert len(pushes) == 1
    assert job.attempts == 1
    assert job.completed_at is not None


def test_filtered_history_uses_local_boundaries_and_stable_cursor(client, auth, app):
    result = client.post("/api/doors", headers=auth, json={"name": "History"}).get_json()
    door_id = result["door"]["id"]
    from datetime import datetime, timezone
    for hour in (0, 1, 2, 3):
        db.session.add(DoorEvent(door_id=door_id, status="opened", received_at=datetime(2026, 11, 10, hour, tzinfo=timezone.utc)))
    db.session.commit()
    path = f"/api/doors/{door_id}/events"
    query = {"from": "2026-11-10T03:00:00+02:00", "until": "2026-11-10T05:00:00+02:00", "per_page": 1}
    first = client.get(path, headers=auth, query_string=query).get_json()
    assert first["pagination"]["total"] == 2
    db.session.add(DoorEvent(door_id=door_id, status="closed", received_at=datetime(2026, 11, 10, 2, 30, tzinfo=timezone.utc)))
    db.session.commit()
    second = client.get(path, headers=auth, query_string={**query, "cursor": first["pagination"]["next_cursor"]}).get_json()
    assert first["events"][0]["id"] != second["events"][0]["id"]
    assert second["events"][0]["received_at"].startswith("2026-11-10T01:")
    assert second["pagination"]["has_more"] is False
    assert client.get(path, headers=auth, query_string={"from": "invalid"}).status_code == 400
    assert client.get(path, headers=auth, query_string={"from": "2026-11-11", "until": "2026-11-10"}).status_code == 400


def test_failed_invitation_email_is_queued_and_secret_is_encrypted(client, auth, app, monkeypatch):
    app.config.update(QSTASH_TOKEN="test-token", SMTP_HOST="smtp.example.com")
    monkeypatch.setattr("app.services.background.publish_job", lambda job: True)
    def unavailable(*args):
        raise RuntimeError("SMTP unavailable")
    monkeypatch.setattr("app.routes.sharing.email_service.send_door_invitation", unavailable)
    door = client.post("/api/doors", headers=auth, json={"name": "Shared door"}).get_json()["door"]
    response = client.post(f"/api/doors/{door['id']}/invitations", headers=auth, json={"email": "friend@example.com"})
    assert response.status_code == 201
    assert response.get_json()["email_sent"] is False
    assert response.get_json()["email_delivery"] == "queued"
    job = BackgroundJob.query.filter_by(kind="email").one()
    token = response.get_json()["invitation_url"].split("token=")[1]
    assert token not in job.payload
    assert decrypt_payload(job.payload)["token"] == token
    job.due_at = utcnow() - timedelta(seconds=1)
    db.session.commit()
    sent = []
    monkeypatch.setattr("app.services.email.email_service.send_door_invitation", lambda *args: sent.append(args) or True)
    process_job(job.id)
    assert len(sent) == 1
    assert decrypt_payload(job.payload) == {}


def test_threshold_change_cannot_send_from_an_earlier_callback(client, auth, app, monkeypatch):
    door, _token = make_open_door(client, auth, app)
    job = make_reminder_due(door)
    client.patch(f"/api/doors/{door.id}", headers=auth, json={"left_open_minutes": 15})
    published = []
    monkeypatch.setattr("app.services.background.publish_job", lambda item: published.append(item.id) or True)
    assert process_job(job.id) == "rescheduled"
    assert published == [job.id]
    assert job.completed_at is None


def test_browser_notifications_removed_and_account_deletion_cleans_jobs(client, auth, app):
    assert client.get("/api/web-push/config").status_code == 404
    assert not any(rule.rule.startswith("/api/web-push/") for rule in app.url_map.iter_rules())
    door, _ = make_open_door(client, auth, app)
    assert BackgroundJob.query.filter_by(door_id=door.id).count() == 1
    deleted = client.delete("/api/me", headers=auth, json={"confirmation_email": "user@example.com"})
    assert deleted.status_code == 200
    assert BackgroundJob.query.count() == 0


def test_cleanup_preserves_active_tokens_and_jobs(client, auth, app):
    from app.models import PasswordResetToken
    from app.services.background import create_job
    user_id = User.query.one().id
    now = utcnow()
    db.session.add_all([
        PasswordResetToken(user_id=user_id, token_hash="expired", expires_at=now - timedelta(hours=1)),
        PasswordResetToken(user_id=user_id, token_hash="active", expires_at=now + timedelta(hours=1)),
    ])
    active = create_job("notification", {}, key="active", user_id=user_id)
    old = create_job("notification", {}, key="completed", user_id=user_id)
    old.completed_at = now - timedelta(days=8)
    cancelled = create_job("notification", {}, key="cancelled", user_id=user_id)
    cancelled.cancelled_at = now - timedelta(days=8)
    db.session.commit()
    path = "/api/internal/cleanup"
    response = client.post(path, data="{}", headers=qstash_headers(app, path))
    assert response.status_code == 200
    assert PasswordResetToken.query.one().token_hash == "active"
    assert BackgroundJob.query.one().id == active.id


def test_cleanup_continues_when_a_batch_is_full(client, auth, app, monkeypatch):
    from app.models import PasswordResetToken
    from app.services.background import cleanup_expired_records
    app.config["QSTASH_TOKEN"] = "test-token"
    user_id = User.query.one().id
    db.session.add_all([
        PasswordResetToken(user_id=user_id, token_hash=f"expired-{number}", expires_at=utcnow() - timedelta(days=1))
        for number in range(201)
    ])
    db.session.commit()
    published = []
    monkeypatch.setattr("app.services.background.publish_job", lambda job: published.append(job.id) or True)
    removed = cleanup_expired_records()
    assert removed["password_reset_tokens"] == 200
    assert PasswordResetToken.query.count() == 1
    continuation = BackgroundJob.query.filter_by(kind="cleanup").one()
    assert published == [continuation.id]
    continuation.due_at = utcnow() - timedelta(seconds=1)
    db.session.commit()
    process_job(continuation.id)
    assert PasswordResetToken.query.count() == 0
