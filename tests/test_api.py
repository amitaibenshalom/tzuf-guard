import hashlib
import json
from datetime import timedelta

import jwt
import pytest
import requests

from app import create_app
from app.extensions import db
from app.models import Door, DoorEvent, PasswordResetToken, PushDevice, User, utcnow
from app.security import DOOR_TOKEN_WORDS, hash_reset_token
from app.services.notifications import NotificationService
from app.services.realtime import RealtimeService

from .conftest import auth_headers, login_user, register_user, qstash_headers


def test_production_config_requires_turso(monkeypatch):
    monkeypatch.setenv("SECRET_KEY", "secret-key-with-at-least-thirty-two-bytes")
    monkeypatch.setenv("JWT_SECRET_KEY", "jwt-secret-with-at-least-thirty-two-bytes")
    monkeypatch.delenv("TURSO_DATABASE_URL", raising=False)
    monkeypatch.delenv("TURSO_AUTH_TOKEN", raising=False)

    with pytest.raises(RuntimeError, match="TURSO_DATABASE_URL"):
        create_app()


def test_homepage(client):
    response = client.get("/")

    assert response.status_code == 200
    assert b"TzufGuard" in response.data
    assert b"Know the moment a door changes" in response.data
    assert b'id="public-demo"' in response.data
    assert b'id="door-grid"' not in response.data
    assert b'id="auth-form"' not in response.data


def test_web_pages_have_separate_responsibilities(client):
    login = client.get("/login")
    register = client.get("/register")
    reset = client.get("/reset-password")
    dashboard = client.get("/app/doors")

    assert login.status_code == 200
    assert b'data-auth-mode="login"' in login.data
    assert b'data-endpoint="/auth/login"' in login.data
    assert b'id="door-grid"' not in login.data

    assert register.status_code == 200
    assert b'data-auth-mode="register"' in register.data
    assert b'data-endpoint="/auth/register"' in register.data

    assert reset.status_code == 200
    assert b'id="reset-form"' in reset.data

    assert dashboard.status_code == 200
    assert b'id="door-grid"' in dashboard.data
    assert b'id="auth-form"' not in dashboard.data


def test_legacy_app_routes_redirect_to_canonical_dashboard(client):
    for path in ("/app", "/dashboard", "/doors"):
        response = client.get(path)
        assert response.status_code == 302
        assert response.headers["Location"] == "/app/doors"


def test_web_404_is_html_and_api_404_stays_json(client):
    web = client.get("/missing-page")
    api = client.get("/api/missing-page")

    assert web.status_code == 404
    assert web.content_type.startswith("text/html")
    assert b"This doorway leads nowhere" in web.data
    assert api.status_code == 404
    assert api.is_json
    assert api.get_json()["error"]["code"] == "not_found"


def test_frontend_assets(client):
    for asset in (
        "/app.css",
        "/favicon.svg",
        "/common.js",
        "/home.js",
        "/auth.js",
        "/reset-password.js",
        "/dashboard.js",
    ):
        assert client.get(asset).status_code == 200


def test_health_and_cors(client):
    response = client.get(
        "/api/health",
        headers={"Origin": "http://localhost:3000"},
    )

    assert response.status_code == 200
    assert response.get_json() == {"status": "ok"}
    assert response.headers["Access-Control-Allow-Origin"] == "http://localhost:3000"


def test_user_registration(client):
    response = register_user(client, email="new@example.com")

    assert response.status_code == 201
    body = response.get_json()
    assert body["user"]["email"] == "new@example.com"
    assert "access_token" in body
    assert "password_hash" not in body["user"]


def test_duplicate_user_email(client):
    register_user(client, email="dupe@example.com")
    response = register_user(client, email="dupe@example.com")

    assert response.status_code == 409
    assert response.get_json()["error"]["code"] == "duplicate_email"


def test_registration_requires_name(client):
    response = client.post(
        "/api/auth/register",
        json={"email": "nameless@example.com", "password": "password123"},
    )

    assert response.status_code == 400
    assert response.get_json()["error"]["code"] == "validation_error"


def test_login_success_and_failure(client):
    register_user(client, email="login@example.com", password="password123")

    success = login_user(client, email="login@example.com", password="password123")
    failure = login_user(client, email="login@example.com", password="wrongpass")

    assert success.status_code == 200
    assert "access_token" in success.get_json()
    assert failure.status_code == 401


def test_google_login_creates_user(client, app, monkeypatch):
    def fake_verify(raw_id_token, audiences):
        assert raw_id_token == "valid-google-token"
        assert set(audiences) == {
            "62060365746-5lrgdhjnr57qg7pbumo4p3durcf9nbl1.apps.googleusercontent.com",
            "62060365746-ht958df0nupek5s87uuthu274qin8s98.apps.googleusercontent.com",
        }
        return {
            "sub": "google-sub-123",
            "email": "GoogleUser@Example.com",
            "email_verified": True,
            "name": "Google User",
        }

    monkeypatch.setattr("app.routes.auth.verify_google_id_token", fake_verify)

    response = client.post("/api/auth/google", json={"id_token": "valid-google-token"})

    assert response.status_code == 200
    body = response.get_json()
    assert body["user"]["email"] == "googleuser@example.com"
    assert body["user"]["name"] == "Google User"
    assert "access_token" in body

    with app.app_context():
        user = User.query.filter_by(email="googleuser@example.com").one()
        assert user.google_sub == "google-sub-123"
        assert user.check_password("valid-google-token") is False


def test_google_login_existing_linked_user(client, app, monkeypatch):
    with app.app_context():
        user = User(email="linked@example.com", name="Linked", google_sub="google-sub-123")
        user.set_password("unusable-password")
        db.session.add(user)
        db.session.commit()
        user_id = user.id

    monkeypatch.setattr(
        "app.routes.auth.verify_google_id_token",
        lambda raw_id_token, audiences: {
            "sub": "google-sub-123",
            "email": "linked@example.com",
            "email_verified": True,
            "name": "Changed Name",
        },
    )

    response = client.post("/api/auth/google", json={"id_token": "valid-google-token"})

    assert response.status_code == 200
    assert response.get_json()["user"]["id"] == user_id

    with app.app_context():
        assert User.query.count() == 1


def test_google_login_links_existing_email_user(client, app, monkeypatch):
    register_user(client, email="linkme@example.com", name="Password User")
    monkeypatch.setattr(
        "app.routes.auth.verify_google_id_token",
        lambda raw_id_token, audiences: {
            "sub": "new-google-sub",
            "email": "linkme@example.com",
            "email_verified": True,
            "name": "Google Name",
            "hd": "example.com",
        },
    )

    response = client.post("/api/auth/google", json={"id_token": "valid-google-token"})

    assert response.status_code == 200

    with app.app_context():
        user = User.query.filter_by(email="linkme@example.com").one()
        assert user.google_sub == "new-google-sub"
        assert user.check_password("password123") is True
        assert user.name == "Password User"


def test_google_login_does_not_auto_link_non_authoritative_email(client, monkeypatch):
    register_user(client, email="external@example.com", name="Password User")
    monkeypatch.setattr(
        "app.routes.auth.verify_google_id_token",
        lambda raw_id_token, audiences: {
            "sub": "external-google-sub",
            "email": "external@example.com",
            "email_verified": True,
            "name": "Google User",
        },
    )

    response = client.post(
        "/api/auth/google", json={"id_token": "valid-google-token"}
    )

    assert response.status_code == 409
    assert response.get_json()["error"]["code"] == "google_link_requires_password"


def test_google_login_invalid_token(client, monkeypatch):
    def fake_verify(raw_id_token, audiences):
        raise ValueError("bad token")

    monkeypatch.setattr("app.routes.auth.verify_google_id_token", fake_verify)

    response = client.post("/api/auth/google", json={"id_token": "bad-google-token"})

    assert response.status_code == 401
    assert response.get_json()["error"]["code"] == "invalid_google_token"


def test_google_login_rejects_unverified_email(client, monkeypatch):
    monkeypatch.setattr(
        "app.routes.auth.verify_google_id_token",
        lambda raw_id_token, audiences: {
            "sub": "google-sub-123",
            "email": "user@example.com",
            "email_verified": False,
            "name": "User",
        },
    )

    response = client.post("/api/auth/google", json={"id_token": "valid-google-token"})

    assert response.status_code == 401
    assert response.get_json()["error"]["code"] == "google_email_unverified"


def test_google_login_requires_token(client):
    response = client.post("/api/auth/google", json={})

    assert response.status_code == 400
    assert response.get_json()["error"]["code"] == "missing_google_token"


def test_current_user_endpoint(client):
    response = register_user(client, email="me@example.com")
    headers = auth_headers(response.get_json()["access_token"])

    me = client.get("/api/me", headers=headers)

    assert me.status_code == 200
    assert me.get_json()["user"]["email"] == "me@example.com"


def test_public_demo_is_safe_when_unconfigured(client):
    response = client.get("/api/public/demo-door")

    assert response.status_code == 200
    assert response.get_json() == {
        "available": False,
        "duration_seconds": None,
        "last_seen_seconds": None,
        "label": "Amitai's door",
        "online": None,
        "status": None,
    }
    assert response.headers["Cache-Control"] == (
        "public, max-age=0, s-maxage=5, stale-while-revalidate=10"
    )


def test_public_demo_exposes_only_configured_label_and_status(client, auth, app):
    created = client.post(
        "/api/doors",
        headers=auth,
        json={"name": "Private bedroom", "location": "Home", "token": "demo-door-secret-token"},
    ).get_json()["door"]
    client.post(
        "/api/door-status",
        json={
            "token": "demo-door-secret-token",
            "status": "opened",
            "device": "TzufGuard-PRIVATE",
        },
    )
    app.config["PUBLIC_DEMO_DOOR_ID"] = str(created["id"])
    app.config["PUBLIC_DEMO_DOOR_LABEL"] = "Amitai's door"

    response = client.get("/api/public/demo-door")

    assert response.status_code == 200
    payload = response.get_json()
    assert payload["available"] is True
    assert payload["label"] == "Amitai's door"
    assert payload["status"] == "opened"
    assert 0 <= payload["duration_seconds"] <= 5
    body = response.get_data(as_text=True)
    assert "Private bedroom" not in body
    assert "Home" not in body
    assert "TzufGuard-PRIVATE" not in body
    assert "demo-door-secret-token" not in body


def test_forgot_password_always_returns_generic_message(client, monkeypatch):
    sent = []

    monkeypatch.setattr(
        "app.routes.auth.email_service.send_password_reset",
        lambda user, token: sent.append((user.email, token)),
    )

    missing = client.post(
        "/api/auth/forgot-password",
        json={"email": "missing@example.com"},
    )
    register_user(client, email="reset@example.com")
    existing = client.post(
        "/api/auth/forgot-password",
        json={"email": "reset@example.com"},
    )

    expected = {"message": "If that email exists, reset instructions were sent."}
    assert missing.status_code == 200
    assert missing.get_json() == expected
    assert existing.status_code == 200
    assert existing.get_json() == expected
    assert len(sent) == 1
    assert sent[0][0] == "reset@example.com"


def test_reset_password_works_with_valid_token(client, monkeypatch):
    sent = []

    monkeypatch.setattr(
        "app.routes.auth.email_service.send_password_reset",
        lambda user, token: sent.append(token),
    )

    register_user(client, email="resetworks@example.com", password="oldpassword123")
    client.post(
        "/api/auth/forgot-password",
        json={"email": "resetworks@example.com"},
    )

    response = client.post(
        "/api/auth/reset-password",
        json={"token": sent[0], "password": "newpassword123"},
    )
    login = login_user(
        client,
        email="resetworks@example.com",
        password="newpassword123",
    )

    assert response.status_code == 200
    assert response.get_json() == {"message": "Password reset successfully."}
    assert login.status_code == 200

    with client.application.app_context():
        token_hash = hash_reset_token(sent[0])
        token_record = PasswordResetToken.query.filter_by(token_hash=token_hash).one()
        assert token_record.used_at is not None


def test_reset_password_rejects_used_token(client, monkeypatch):
    sent = []

    monkeypatch.setattr(
        "app.routes.auth.email_service.send_password_reset",
        lambda user, token: sent.append(token),
    )

    register_user(client, email="usedreset@example.com")
    client.post("/api/auth/forgot-password", json={"email": "usedreset@example.com"})
    client.post(
        "/api/auth/reset-password",
        json={"token": sent[0], "password": "newpassword123"},
    )
    response = client.post(
        "/api/auth/reset-password",
        json={"token": sent[0], "password": "anotherpassword123"},
    )

    assert response.status_code == 400
    assert response.get_json()["error"]["code"] == "invalid_reset_token"


def test_reset_password_rejects_expired_token(client, app):
    register_user(client, email="expiredreset@example.com")

    with app.app_context():
        user = User.query.filter_by(email="expiredreset@example.com").one()
        token = "expired-reset-token"
        db.session.add(
            PasswordResetToken(
                user_id=user.id,
                token_hash=hash_reset_token(token),
                expires_at=utcnow() - timedelta(minutes=1),
            )
        )
        db.session.commit()

    response = client.post(
        "/api/auth/reset-password",
        json={"token": token, "password": "newpassword123"},
    )

    assert response.status_code == 400
    assert response.get_json()["error"]["code"] == "invalid_reset_token"


def test_create_door(client, auth):
    response = client.post(
        "/api/doors",
        headers=auth,
        json={"name": "Front Door", "token": "front-door-secret-token"},
    )

    assert response.status_code == 201
    door = response.get_json()["door"]
    assert door["name"] == "Front Door"
    assert door["notifications_enabled"] is True
    assert door["is_pinned"] is False
    assert "token" not in door
    assert "token_hash" not in door


def test_door_preferences_can_be_updated_and_pins_sort_first(client, auth):
    first = client.post(
        "/api/doors",
        headers=auth,
        json={"name": "First", "token": "first-door-preference-token"},
    ).get_json()["door"]
    second = client.post(
        "/api/doors",
        headers=auth,
        json={"name": "Second", "token": "second-door-preference-token"},
    ).get_json()["door"]

    updated = client.patch(
        f"/api/doors/{second['id']}",
        headers=auth,
        json={"is_pinned": True, "notifications_enabled": False},
    )

    assert updated.status_code == 200
    door = updated.get_json()["door"]
    assert door["is_pinned"] is True
    assert door["notifications_enabled"] is False
    listed = client.get("/api/doors", headers=auth).get_json()["doors"]
    assert [item["id"] for item in listed] == [second["id"], first["id"]]


def test_door_preferences_require_booleans(client, auth):
    door = client.post(
        "/api/doors",
        headers=auth,
        json={"name": "Front", "token": "invalid-preference-token"},
    ).get_json()["door"]

    response = client.patch(
        f"/api/doors/{door['id']}",
        headers=auth,
        json={"is_pinned": "yes"},
    )

    assert response.status_code == 400
    assert response.get_json()["error"]["code"] == "validation_error"


def test_create_door_generates_one_time_word_phrase(client, auth):
    response = client.post(
        "/api/doors",
        headers=auth,
        json={"name": "Kitchen Door", "location": "Kitchen"},
    )

    assert response.status_code == 201
    body = response.get_json()
    phrase = body["provisioning_token"]
    words = phrase.split("-")
    assert len(words) == 6
    assert all(word in DOOR_TOKEN_WORDS for word in words)

    listed = client.get("/api/doors", headers=auth).get_json()["doors"][0]
    detailed = client.get(f"/api/doors/{body['door']['id']}", headers=auth).get_json()[
        "door"
    ]
    assert "provisioning_token" not in listed
    assert "provisioning_token" not in detailed
    assert "token_hash" not in listed

    report = client.post(
        "/api/door-status",
        json={"token": phrase, "status": "closed"},
    )
    assert report.status_code == 200


def test_duplicate_door_token(client, auth):
    payload = {"name": "Front Door", "token": "shared-secret-token"}
    client.post("/api/doors", headers=auth, json=payload)
    response = client.post(
        "/api/doors",
        headers=auth,
        json={"name": "Back Door", "token": "shared-secret-token"},
    )

    assert response.status_code == 409
    assert response.get_json()["error"]["code"] == "duplicate_token"


def test_users_cannot_access_another_users_door(client):
    first = register_user(client, email="first@example.com").get_json()["access_token"]
    second = register_user(client, email="second@example.com").get_json()["access_token"]

    created = client.post(
        "/api/doors",
        headers=auth_headers(first),
        json={"name": "Private Door", "token": "private-secret-token"},
    )
    door_id = created.get_json()["door"]["id"]

    response = client.get(f"/api/doors/{door_id}", headers=auth_headers(second))

    assert response.status_code == 404


def test_esp32_status_update_success(client, auth):
    client.post(
        "/api/doors",
        headers=auth,
        json={"name": "Front Door", "token": "esp32-secret-token"},
    )

    response = client.post(
        "/api/door-status",
        json={
            "token": "esp32-secret-token",
            "status": "opened",
            "device": "TzufGuard-ABC123",
        },
    )

    assert response.status_code == 200
    body = response.get_json()
    assert body["door"]["last_status"] == "opened"
    assert body["event"]["status"] == "opened"
    assert body["status_changed"] is True
    assert body["door"]["last_seen_at"].endswith("+00:00")
    assert body["door"]["status_changed_at"] == body["event"]["received_at"]
    assert body["event"]["received_at"].endswith("+00:00")
    assert "battery_mv" not in body["door"]
    assert "battery_mv" not in body["event"]


@pytest.mark.parametrize("manual_only", [False, True])
def test_firmware_download_is_authenticated_versioned_and_checksummed(
    client, auth, app, tmp_path, manual_only
):
    token = "firmware-device-token"
    door_id = client.post(
        "/api/doors",
        headers=auth,
        json={"name": "OTA Door", "token": token},
    ).get_json()["door"]["id"]
    binary = b"\xe9test-firmware-image"
    checksum = hashlib.md5(binary, usedforsecurity=False).hexdigest()
    sha256 = hashlib.sha256(binary).hexdigest()
    (tmp_path / "tzufguard-esp32-c3.bin").write_bytes(binary)
    manifest = {
        "model": "esp32-c3",
        "version": "1.2.0",
        "filename": "tzufguard-esp32-c3.bin",
        "md5": checksum,
        "sha256": sha256,
        "size": len(binary),
    }
    if manual_only:
        manifest["manual_only"] = True
    (tmp_path / "esp32-c3.json").write_text(json.dumps(manifest), encoding="utf-8")
    app.config["FIRMWARE_DIRECTORY"] = str(tmp_path)

    download_url = "/api/firmware/esp32-c3"
    device_headers = {"X-TzufGuard-Token": token, "X-ESP32-Version": "1.1.0"}
    if manual_only:
        assert client.get(download_url, headers=device_headers).status_code == 304
        queued = client.post(f"/api/doors/{door_id}/firmware-update", headers=auth)
        assert queued.status_code == 202

    response = client.get(download_url, headers=device_headers)

    assert response.status_code == 200
    assert response.data == binary
    assert response.headers["X-MD5"] == checksum
    assert response.headers["X-Firmware-Version"] == "1.2.0"
    assert response.headers["Cache-Control"] == "no-store"

    current = client.get(
        "/api/firmware/esp32-c3",
        headers={
            "X-TzufGuard-Token": token,
            "X-ESP32-Version": "1.2.0",
        },
    )
    assert current.status_code == 304


def test_firmware_download_rejects_unknown_device(client, app, tmp_path):
    app.config["FIRMWARE_DIRECTORY"] = str(tmp_path)
    response = client.get(
        "/api/firmware/esp32-c3",
        headers={"X-TzufGuard-Token": "unknown-firmware-token"},
    )

    assert response.status_code == 403
    assert response.get_json()["error"]["code"] == "firmware_forbidden"


def test_device_heartbeat_records_health_and_firmware(client, auth):
    client.post(
        "/api/doors",
        headers=auth,
        json={"name": "Heartbeat Door", "token": "heartbeat-device-token"},
    )

    response = client.post(
        "/api/device/heartbeat",
        json={
            "token": "heartbeat-device-token",
            "device": "TzufGuard-HEART",
            "firmware_version": "1.0.0",
        },
    )

    assert response.status_code == 200
    body = response.get_json()
    assert body["door"]["is_online"] is True
    assert body["door"]["firmware_version"] == "1.0.0"
    assert body["door"]["last_heartbeat_at"] is not None
    assert body["firmware_update_requested"] is False
    assert body["next_heartbeat_seconds"] == 300


def test_firmware_update_request_stays_queued_until_target_reports(
    client, auth, app
):
    created = client.post(
        "/api/doors",
        headers=auth,
        json={"name": "OTA Door", "token": "queued-update-device-token"},
    ).get_json()["door"]
    client.post(
        "/api/device/heartbeat",
        json={
            "token": "queued-update-device-token",
            "firmware_version": "0.9.0",
        },
    )

    queued = client.post(
        f"/api/doors/{created['id']}/firmware-update",
        headers=auth,
    )

    assert queued.status_code == 202
    target = queued.get_json()["firmware_update"]["target_version"]
    assert queued.get_json()["firmware_update"]["status"] == "queued"
    waiting = client.post(
        "/api/device/heartbeat",
        json={
            "token": "queued-update-device-token",
            "firmware_version": "0.9.0",
        },
    ).get_json()
    assert waiting["firmware_update_requested"] is True
    assert waiting["firmware_update_target_version"] == target

    completed = client.post(
        "/api/device/heartbeat",
        json={
            "token": "queued-update-device-token",
            "firmware_version": target,
        },
    ).get_json()
    assert completed["firmware_update_requested"] is False
    assert completed["door"]["firmware_update_requested_at"] is None
    assert completed["door"]["firmware_update_target_version"] is None


def test_health_cron_marks_sensor_offline_once_and_heartbeat_recovers(
    client, auth, app, monkeypatch
):
    health_events = []
    offline_notifications = []
    monkeypatch.setattr(
        "app.services.device_health.realtime_service.publish_door_health_changed",
        lambda door, health: health_events.append((door.id, health)),
    )
    monkeypatch.setattr(
        "app.services.device_health.notification_service.send_sensor_offline",
        lambda door: offline_notifications.append(door.id),
    )
    created = client.post(
        "/api/doors",
        headers=auth,
        json={"name": "Garage", "token": "offline-heartbeat-token"},
    ).get_json()["door"]
    client.post(
        "/api/device/heartbeat",
        json={
            "token": "offline-heartbeat-token",
            "firmware_version": "1.0.0",
        },
    )
    with app.app_context():
        door = db.session.get(Door, created["id"])
        door.last_seen_at = utcnow() - timedelta(minutes=11)
        db.session.commit()

    path = "/api/internal/maintenance"
    unauthorized = client.post(path, json={})
    first = client.post(path, data="{}", headers=qstash_headers(app, path))
    second = client.post(path, data="{}", headers=qstash_headers(app, path))

    assert unauthorized.status_code == 401
    assert first.get_json()["newly_offline"] == 1
    assert second.get_json()["newly_offline"] == 0
    assert health_events == [(created["id"], "offline")]
    assert offline_notifications == [created["id"]]

    recovered = client.post(
        "/api/device/heartbeat",
        json={
            "token": "offline-heartbeat-token",
            "firmware_version": "1.0.0",
        },
    )
    assert recovered.status_code == 200
    assert recovered.get_json()["door"]["is_online"] is True
    assert health_events[-1] == (created["id"], "online")


def test_realtime_token_is_private_and_subscribe_only(client, auth, app):
    secret = "test-secret-with-at-least-thirty-two-bytes"
    app.config["ABLY_API_KEY"] = f"test-app.test-key:{secret}"
    response = client.post("/api/realtime/token", headers=auth)

    assert response.status_code == 200
    body = response.get_json()
    claims = jwt.decode(body["token"], secret, algorithms=["HS256"])
    headers = jwt.get_unverified_header(body["token"])

    assert body["channel"] == "doors:user:1"
    assert headers["kid"] == "test-app.test-key"
    assert claims["x-ably-clientId"] == "user-1"
    assert json.loads(claims["x-ably-capability"]) == {
        "doors:user:1": ["subscribe"]
    }


def test_realtime_token_requires_login(client):
    response = client.post("/api/realtime/token")

    assert response.status_code == 401


def test_public_demo_realtime_token_is_subscribe_only(client, app):
    secret = "test-secret-with-at-least-thirty-two-bytes"
    app.config["ABLY_API_KEY"] = f"test-app.test-key:{secret}"

    client_id = "demo-0123456789abcdef0123456789abcdef"
    response = client.post(
        "/api/public/demo-door/realtime-token",
        json={"client_id": client_id},
    )

    assert response.status_code == 200
    body = response.get_json()
    claims = jwt.decode(body["token"], secret, algorithms=["HS256"])
    assert body["channel"] == "demo:public-door"
    assert claims["x-ably-clientId"] == client_id
    assert json.loads(claims["x-ably-capability"]) == {
        "demo:public-door": ["subscribe"]
    }


def test_public_demo_realtime_token_rejects_invalid_client_id(client, app):
    app.config["ABLY_API_KEY"] = (
        "test-app.test-key:test-secret-with-at-least-thirty-two-bytes"
    )

    response = client.post(
        "/api/public/demo-door/realtime-token",
        json={"client_id": "shared-or-user-controlled"},
    )

    assert response.status_code == 400
    assert response.get_json()["error"]["code"] == "invalid_realtime_client"


def test_realtime_publish_uses_ably_server_rest_request(monkeypatch):
    calls = []

    class FakeResponse:
        def raise_for_status(self):
            return None

    def capture_post(url, **kwargs):
        calls.append((url, kwargs))
        return FakeResponse()

    monkeypatch.setattr("app.services.realtime.requests.post", capture_post)

    RealtimeService._publish(
        "test-app.test-key:server-secret",
        [("doors:user:9", "door.status.changed", {"version": 1})],
    )

    assert len(calls) == 1
    url, kwargs = calls[0]
    assert url.endswith("/channels/doors%3Auser%3A9/messages")
    assert kwargs["params"] == {"clientType": "server"}
    assert kwargs["auth"] == ("test-app.test-key", "server-secret")
    assert kwargs["headers"]["X-Ably-Version"] == "6"
    assert kwargs["headers"]["Ably-Agent"].startswith("tzufguard-server/")
    assert kwargs["json"] == {
        "name": "door.status.changed",
        "data": {"version": 1},
    }
    assert kwargs["timeout"] == (3, 5)


def test_status_change_publishes_realtime_once(client, auth, app, monkeypatch):
    published = []

    def capture_publish(api_key, publications):
        published.extend((api_key, *publication) for publication in publications)

    app.config["ABLY_API_KEY"] = (
        "test-app.test-key:test-secret-with-at-least-thirty-two-bytes"
    )
    monkeypatch.setattr(
        RealtimeService,
        "_publish",
        staticmethod(capture_publish),
    )
    client.post(
        "/api/doors",
        headers=auth,
        json={"name": "Front Door", "token": "realtime-secret-token"},
    )

    first = client.post(
        "/api/door-status",
        json={"token": "realtime-secret-token", "status": "opened"},
    )
    second = client.post(
        "/api/door-status",
        json={"token": "realtime-secret-token", "status": "opened"},
    )

    assert first.status_code == 200
    assert second.status_code == 200
    assert len(published) == 1
    assert published[0][1] == "doors:user:1"
    assert published[0][2] == "door.status.changed"
    assert published[0][3]["version"] == 1
    assert published[0][3]["door"]["last_status"] == "opened"
    assert published[0][3]["event"]["status"] == "opened"


def test_public_demo_realtime_payload_exposes_only_public_fields(
    client, auth, app, monkeypatch
):
    published = []

    def capture_publish(_api_key, publications):
        published.extend(publications)

    app.config["ABLY_API_KEY"] = (
        "test-app.test-key:test-secret-with-at-least-thirty-two-bytes"
    )
    monkeypatch.setattr(
        RealtimeService,
        "_publish",
        staticmethod(capture_publish),
    )
    created = client.post(
        "/api/doors",
        headers=auth,
        json={
            "name": "Private bedroom",
            "location": "Home",
            "token": "public-demo-realtime-token",
        },
    ).get_json()["door"]
    app.config["PUBLIC_DEMO_DOOR_ID"] = str(created["id"])

    response = client.post(
        "/api/door-status",
        json={
            "token": "public-demo-realtime-token",
            "status": "opened",
            "device": "Private device name",
        },
    )

    assert response.status_code == 200
    assert len(published) == 2
    channel, event_name, payload = published[1]
    assert channel == "demo:public-door"
    assert event_name == "demo.status.changed"
    assert set(payload) == {
        "version",
        "available",
        "label",
        "status",
        "duration_seconds",
        "online",
        "last_seen_seconds",
    }
    assert payload["status"] == "opened"
    assert "Private bedroom" not in payload.values()
    assert "Private device name" not in payload.values()


def test_realtime_failure_does_not_reject_sensor_report(
    client, auth, app, monkeypatch
):
    def fail_publish(*_args):
        raise RuntimeError("Ably is unavailable")

    app.config["ABLY_API_KEY"] = (
        "test-app.test-key:test-secret-with-at-least-thirty-two-bytes"
    )
    monkeypatch.setattr(
        RealtimeService,
        "_publish",
        staticmethod(fail_publish),
    )
    client.post(
        "/api/doors",
        headers=auth,
        json={"name": "Front Door", "token": "realtime-failure-token"},
    )

    response = client.post(
        "/api/door-status",
        json={"token": "realtime-failure-token", "status": "closed"},
    )

    assert response.status_code == 200
    assert response.get_json()["status_changed"] is True


def test_unknown_device_token(client):
    response = client.post(
        "/api/door-status",
        json={"token": "unknown-secret-token", "status": "closed"},
    )

    assert response.status_code == 404
    assert response.get_json()["error"]["code"] == "unknown_door_token"


def test_invalid_status(client, auth):
    client.post(
        "/api/doors",
        headers=auth,
        json={"name": "Front Door", "token": "invalid-status-token"},
    )

    response = client.post(
        "/api/door-status",
        json={"token": "invalid-status-token", "status": "ajar"},
    )

    assert response.status_code == 400
    assert response.get_json()["error"]["code"] == "invalid_status"


def test_event_history_creation(client, auth, app):
    client.post(
        "/api/doors",
        headers=auth,
        json={"name": "Front Door", "token": "history-secret-token"},
    )

    client.post(
        "/api/door-status",
        json={"token": "history-secret-token", "status": "closed"},
    )
    client.post(
        "/api/door-status",
        json={"token": "history-secret-token", "status": "opened"},
    )

    with app.app_context():
        door = Door.query.one()
        assert DoorEvent.query.filter_by(door_id=door.id).count() == 2


def test_unchanged_status_updates_last_seen_without_duplicate_event(client, auth, app):
    client.post(
        "/api/doors",
        headers=auth,
        json={"name": "Front Door", "token": "heartbeat-secret-token"},
    )
    first = client.post(
        "/api/door-status",
        json={"token": "heartbeat-secret-token", "status": "closed"},
    )
    second = client.post(
        "/api/door-status",
        json={"token": "heartbeat-secret-token", "status": "closed"},
    )

    assert first.get_json()["event"] is not None
    assert second.get_json()["event"] is None
    assert second.get_json()["status_changed"] is False
    assert (
        second.get_json()["door"]["status_changed_at"]
        == first.get_json()["door"]["status_changed_at"]
    )
    with app.app_context():
        assert DoorEvent.query.count() == 1


def test_door_edit_history_pagination_and_delete(client, auth):
    created = client.post(
        "/api/doors",
        headers=auth,
        json={"name": "Old name", "token": "management-secret-token"},
    ).get_json()["door"]
    for status in ["closed", "opened", "closed"]:
        client.post(
            "/api/door-status",
            json={"token": "management-secret-token", "status": status},
        )

    updated = client.patch(
        f"/api/doors/{created['id']}",
        headers=auth,
        json={"name": "Back Door", "location": "Garden"},
    )
    history = client.get(
        f"/api/doors/{created['id']}/events?page=1&per_page=2", headers=auth
    )

    assert updated.status_code == 200
    assert updated.get_json()["door"]["name"] == "Back Door"
    assert history.status_code == 200
    assert len(history.get_json()["events"]) == 2
    assert history.get_json()["pagination"]["next_cursor"]
    assert history.get_json()["pagination"] == {
        "page": 1,
        "per_page": 2,
        "total": 3,
        "has_more": True,
        "next_cursor": history.get_json()["pagination"]["next_cursor"],
    }

    deleted = client.delete(f"/api/doors/{created['id']}", headers=auth)
    assert deleted.status_code == 200
    assert client.get(f"/api/doors/{created['id']}", headers=auth).status_code == 404


def test_no_duplicate_push_notification_when_status_unchanged(
    client, auth, monkeypatch
):
    calls = []

    class StubNotificationService:
        def send_door_status_changed(self, door, previous_status):
            calls.append((door.id, previous_status, door.last_status))

    monkeypatch.setattr(
        "app.services.doors.notification_service", StubNotificationService()
    )

    client.post(
        "/api/doors",
        headers=auth,
        json={"name": "Front Door", "token": "notify-secret-token"},
    )
    client.post(
        "/api/door-status",
        json={"token": "notify-secret-token", "status": "opened"},
    )
    client.post(
        "/api/door-status",
        json={"token": "notify-secret-token", "status": "opened"},
    )

    assert len(calls) == 1


def test_push_token_registration(client, auth, app):
    response = client.post(
        "/api/push-devices",
        headers=auth,
        json={"platform": "android", "push_token": "push-token-123"},
    )

    assert response.status_code == 201
    assert response.get_json()["push_device"]["platform"] == "android"

    with app.app_context():
        assert PushDevice.query.count() == 1


def test_delete_push_device_by_token(client, auth, app):
    client.post(
        "/api/push-devices",
        headers=auth,
        json={"platform": "android", "push_token": "push-token-123"},
    )
    client.post(
        "/api/push-devices",
        headers=auth,
        json={"platform": "ios", "push_token": "push-token-123"},
    )

    response = client.delete(
        "/api/push-devices",
        headers=auth,
        json={"push_token": "push-token-123"},
    )

    assert response.status_code == 200
    assert response.get_json() == {"message": "Push device deleted."}

    with app.app_context():
        remaining = PushDevice.query.one()
        assert remaining.platform == "ios"
        assert remaining.push_token == "push-token-123"


def test_delete_push_device_requires_token(client, auth):
    response = client.delete(
        "/api/push-devices",
        headers=auth,
        json={},
    )

    assert response.status_code == 400
    assert response.get_json()["error"]["code"] == "missing_push_token"


def test_status_change_sends_expo_push(client, auth, monkeypatch):
    sent = []

    class StubResponse:
        def raise_for_status(self):
            return None

        def json(self):
            return {"data": {"status": "ok", "id": "ticket-123"}}

    def fake_post(url, **kwargs):
        sent.append((url, kwargs))
        return StubResponse()

    monkeypatch.setattr("app.services.notifications.requests.post", fake_post)

    client.post(
        "/api/push-devices",
        headers=auth,
        json={
            "platform": "ios",
            "push_token": "ExponentPushToken[valid-token]",
        },
    )
    client.post(
        "/api/doors",
        headers=auth,
        json={"name": "Front Door", "token": "expo-secret-token"},
    )
    response = client.post(
        "/api/door-status",
        json={"token": "expo-secret-token", "status": "opened"},
    )

    assert response.status_code == 200
    assert len(sent) == 1
    url, kwargs = sent[0]
    assert url == "https://exp.host/--/api/v2/push/send"
    assert kwargs["json"]["to"] == "ExponentPushToken[valid-token]"
    assert kwargs["json"]["title"] == "🚨 Front Door opened!"
    assert kwargs["json"]["body"] == "🚪 Someone opened Front Door."
    assert kwargs["json"]["data"] == {
        "door_id": str(response.get_json()["door"]["id"]),
        "status": "opened",
        "previous_status": "",
        "status_changed_at": response.get_json()["door"]["status_changed_at"],
    }
    assert kwargs["json"]["sound"] == "default"
    assert kwargs["json"]["priority"] == "high"
    assert kwargs["timeout"] == 10


def test_status_change_skips_push_when_door_notifications_are_disabled(
    client, auth, monkeypatch
):
    sent = []
    monkeypatch.setattr(
        "app.services.notifications.requests.post",
        lambda *args, **kwargs: sent.append((args, kwargs)),
    )
    client.post(
        "/api/push-devices",
        headers=auth,
        json={
            "platform": "android",
            "push_token": "ExponentPushToken[valid-token]",
        },
    )
    door = client.post(
        "/api/doors",
        headers=auth,
        json={"name": "Quiet Door", "token": "quiet-door-token-12345"},
    ).get_json()["door"]
    client.patch(
        f"/api/doors/{door['id']}",
        headers=auth,
        json={"notifications_enabled": False},
    )

    response = client.post(
        "/api/door-status",
        json={"token": "quiet-door-token-12345", "status": "opened"},
    )

    assert response.status_code == 200
    assert sent == []


def test_status_change_closed_uses_safe_emoji(client, auth, monkeypatch):
    sent = []

    class StubResponse:
        def raise_for_status(self):
            return None

        def json(self):
            return {"data": {"status": "ok", "id": "ticket-123"}}

    monkeypatch.setattr(
        "app.services.notifications.requests.post",
        lambda url, **kwargs: sent.append((url, kwargs)) or StubResponse(),
    )

    client.post(
        "/api/push-devices",
        headers=auth,
        json={
            "platform": "ios",
            "push_token": "ExponentPushToken[valid-token]",
        },
    )
    client.post(
        "/api/doors",
        headers=auth,
        json={"name": "Front Door", "token": "closed-emoji-token"},
    )
    client.post(
        "/api/door-status",
        json={"token": "closed-emoji-token", "status": "opened"},
    )
    response = client.post(
        "/api/door-status",
        json={"token": "closed-emoji-token", "status": "closed"},
    )

    assert response.status_code == 200
    assert len(sent) == 2
    assert sent[1][1]["json"]["title"] == "✅ Front Door closed"
    assert sent[1][1]["json"]["body"] == "🔒 Front Door is now closed."


def test_status_change_includes_location_when_present(client, auth, monkeypatch):
    sent = []

    class StubResponse:
        def raise_for_status(self):
            return None

        def json(self):
            return {"data": {"status": "ok", "id": "ticket-123"}}

    monkeypatch.setattr(
        "app.services.notifications.requests.post",
        lambda url, **kwargs: sent.append((url, kwargs)) or StubResponse(),
    )

    client.post(
        "/api/push-devices",
        headers=auth,
        json={
            "platform": "ios",
            "push_token": "ExponentPushToken[valid-token]",
        },
    )
    client.post(
        "/api/doors",
        headers=auth,
        json={
            "name": "Front Door",
            "location": "the hallway",
            "token": "location-emoji-token",
        },
    )
    response = client.post(
        "/api/door-status",
        json={"token": "location-emoji-token", "status": "opened"},
    )

    assert response.status_code == 200
    assert sent[0][1]["json"]["body"] == "🚪 Someone opened Front Door in the hallway."


def test_notification_service_skips_invalid_expo_token(app, monkeypatch):
    calls = []

    def fake_post(*args, **kwargs):
        calls.append((args, kwargs))

    monkeypatch.setattr("app.services.notifications.requests.post", fake_post)

    with app.app_context():
        push_device = PushDevice(
            user_id=1,
            platform="android",
            push_token="not-an-expo-token",
        )
        push_device.id = 42

        NotificationService().send_push(push_device, "Title", "Body")

    assert calls == []


def test_notification_service_deletes_unregistered_device(app, monkeypatch):
    class StubResponse:
        def raise_for_status(self):
            return None

        def json(self):
            return {
                "data": {
                    "status": "error",
                    "message": "Device not registered",
                    "details": {"error": "DeviceNotRegistered"},
                }
            }

    monkeypatch.setattr(
        "app.services.notifications.requests.post", lambda *args, **kwargs: StubResponse()
    )

    with app.app_context():
        user = register_user(app.test_client(), email="pushdelete@example.com").get_json()[
            "user"
        ]
        push_device = PushDevice(
            user_id=user["id"],
            platform="ios",
            push_token="ExponentPushToken[stale-token]",
        )
        db.session.add(push_device)
        db.session.commit()
        push_device_id = push_device.id

        NotificationService().send_push(push_device, "Title", "Body")

        assert db.session.get(PushDevice, push_device_id) is None


def test_notification_service_logs_request_failures(app, monkeypatch):
    def raise_timeout(*args, **kwargs):
        raise requests.Timeout("too slow")

    monkeypatch.setattr("app.services.notifications.requests.post", raise_timeout)

    with app.app_context():
        push_device = PushDevice(
            user_id=1,
            platform="ios",
            push_token="ExponentPushToken[timeout-token]",
        )
        push_device.id = 99

        NotificationService().send_push(push_device, "Title", "Body")
