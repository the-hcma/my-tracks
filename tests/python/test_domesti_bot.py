"""Tests for domesti-bot config model, API, and Admin Panel."""

from __future__ import annotations

from datetime import timedelta
from decimal import Decimal
from typing import Any, cast
from unittest.mock import MagicMock, patch

import pytest
from django.contrib.auth.models import User
from django.db import connection
from django.test import Client
from django.utils import timezone
from hamcrest import assert_that, contains_string, equal_to, has_entries, has_item, has_length, is_, not_
from rest_framework import status
from rest_framework.test import APIClient

from app.domesti_bot import (
    TEST_LOCATION_DEFAULT_LAT,
    TEST_LOCATION_DEFAULT_LON,
    append_webhook_log_entry,
    build_location_webhook_payload,
    location_metadata_for_webhook,
    location_post_url_for_source,
    location_relay_fingerprint,
    log_pairing_activity,
    record_relayed_location,
    send_location_webhook,
)
from app.domesti_location_request import LOCATION_REQUEST_USER_COOLDOWN_SECONDS_DEFAULT
from app.models import Device, DomestiBotConfig, Location


@pytest.fixture
def admin_user(db: Any) -> User:
    return User.objects.create_user(username="admin", password="secret", is_staff=True)


@pytest.fixture
def regular_user(db: Any) -> User:
    return User.objects.create_user(username="henrique", password="secret")


@pytest.fixture
def admin_client(admin_user: User) -> APIClient:
    client = APIClient()
    client.force_authenticate(user=admin_user)
    return client


@pytest.fixture
def user_client(regular_user: User) -> APIClient:
    client = APIClient()
    client.force_authenticate(user=regular_user)
    return client


@pytest.fixture
def django_admin_client(admin_user: User) -> Client:
    client = Client()
    client.force_login(admin_user)
    return client


def _pair_payload() -> dict[str, str]:
    return {
        "api_key": "domesti-secret-key",
        "user_location_test_url": "http://192.168.1.10:8003/v1/webhooks/presence/test",
        "user_location_update_url": "http://192.168.1.10:8003/v1/webhooks/presence",
        "domesti_base_url": "http://192.168.1.10:8003",
    }


def test_config_get_requires_admin(user_client: APIClient) -> None:
    response = user_client.get("/api/admin/domesti-bot/config/")
    assert_that(response.status_code, equal_to(status.HTTP_403_FORBIDDEN))


def test_config_get_unpaired_empty(admin_client: APIClient) -> None:
    response = admin_client.get("/api/admin/domesti-bot/config/")
    assert_that(response.status_code, equal_to(status.HTTP_200_OK))
    body = response.json()
    assert_that(body["is_paired"], is_(False))
    assert_that(body["user_location_test_url"], equal_to(""))
    assert_that(body["recent_webhook_log"], has_length(0))


def test_pair_stores_encrypted_key_and_enables_updates(admin_client: APIClient) -> None:
    response = admin_client.post("/api/admin/domesti-bot/pair/", _pair_payload(), format="json")
    assert_that(response.status_code, equal_to(status.HTTP_200_OK))
    body = response.json()
    assert_that(body["api_key_configured"], is_(True))
    assert_that(body["location_request_device_cooldown_seconds"], equal_to(2))
    assert_that(body["location_request_user_cooldown_seconds"], equal_to(30))
    assert_that(
        body["location_request_rate_limits"],
        has_entries(
            {
                "user_cooldown_seconds": 30,
                "device_cooldown_seconds": 2,
                "user_cooldown_seconds_by_reason": has_entries({"approach_monitoring": 5}),
            }
        ),
    )
    assert_that(
        body["user_location_test_url"],
        equal_to("http://192.168.1.10:8003/v1/webhooks/presence/test"),
    )

    config = DomestiBotConfig.get_solo()
    assert_that(
        location_post_url_for_source(config, source="test"),
        equal_to("http://192.168.1.10:8003/v1/webhooks/presence/test"),
    )
    recent_log = cast(list[dict[str, Any]], config.recent_webhook_log)
    assert_that(recent_log, has_length(1))
    assert_that(recent_log[0]["source"], equal_to("pairing"))
    assert_that(recent_log[0]["success"], is_(True))


@pytest.mark.django_db(transaction=True)
def test_legacy_pairing_logs_after_the_pairing_transaction_commits(admin_client: APIClient) -> None:
    logged_inside_transaction: list[bool] = []
    real_log = log_pairing_activity

    def record_transaction_state(*args: Any, **kwargs: Any) -> None:
        logged_inside_transaction.append(connection.in_atomic_block)
        real_log(*args, **kwargs)

    with patch("app.domesti_bot_api.log_pairing_activity", side_effect=record_transaction_state):
        response = admin_client.post("/api/admin/domesti-bot/pair/", _pair_payload(), format="json")

    assert_that(response.status_code, equal_to(status.HTTP_200_OK))
    assert_that(logged_inside_transaction, equal_to([False]))


def test_pair_rejects_invalid_url(admin_client: APIClient) -> None:
    response = admin_client.post(
        "/api/admin/domesti-bot/pair/",
        {"api_key": "x", "user_location_test_url": "x", "user_location_update_url": "not-a-url"},
        format="json",
    )
    assert_that(response.status_code, equal_to(status.HTTP_400_BAD_REQUEST))
    recent_log = cast(list[dict[str, Any]], DomestiBotConfig.get_solo().recent_webhook_log)
    assert_that(recent_log, has_length(1))
    assert_that(recent_log[0]["source"], equal_to("pairing"))
    assert_that(recent_log[0]["success"], is_(False))


def test_reveal_api_key_endpoint_is_gone(admin_client: APIClient) -> None:
    admin_client.post("/api/admin/domesti-bot/pair/", _pair_payload(), format="json")
    response = admin_client.get("/api/admin/domesti-bot/reveal-api-key/")
    assert_that(response.status_code, equal_to(status.HTTP_404_NOT_FOUND))
    assert_that(response.content.decode(), not_(contains_string("domesti-secret-key")))


def test_admin_panel_never_contains_stored_relay_key(admin_client: APIClient) -> None:
    admin_client.post("/api/admin/domesti-bot/pair/", _pair_payload(), format="json")
    client = Client()
    client.force_login(User.objects.get(username="admin"))
    response = client.get("/admin-panel/")
    body = response.content.decode()
    assert_that(response.status_code, equal_to(status.HTTP_200_OK))
    assert_that(body, not_(contains_string("domesti-secret-key")))
    assert_that(body, not_(contains_string("reveal-api-key")))
    assert_that(body, contains_string("The key is never shown"))


def test_patch_config_requires_pairing(admin_client: APIClient) -> None:
    response = admin_client.patch(
        "/api/admin/domesti-bot/config/",
        {"location_updates_enabled": False},
        format="json",
    )
    assert_that(response.status_code, equal_to(status.HTTP_403_FORBIDDEN))


def test_patch_config_updates_toggle_when_paired(admin_client: APIClient) -> None:
    admin_client.post("/api/admin/domesti-bot/pair/", _pair_payload(), format="json")
    response = admin_client.patch(
        "/api/admin/domesti-bot/config/",
        {"location_updates_enabled": False},
        format="json",
    )
    assert_that(response.status_code, equal_to(status.HTTP_200_OK))
    assert_that(response.json()["location_updates_enabled"], is_(False))


def test_build_location_webhook_payload_uses_user_id(admin_user: User) -> None:
    username = str(admin_user.username)
    payload = build_location_webhook_payload(
        lat=TEST_LOCATION_DEFAULT_LAT,
        lon=TEST_LOCATION_DEFAULT_LON,
        user_id=username,
    )
    assert_that(payload["user_id"], equal_to(username))


def test_build_location_webhook_payload_includes_connection_type(
    admin_user: User,
) -> None:
    username = str(admin_user.username)
    payload = build_location_webhook_payload(
        lat=TEST_LOCATION_DEFAULT_LAT,
        lon=TEST_LOCATION_DEFAULT_LON,
        user_id=username,
        connection_type="w",
    )
    assert_that(payload["connection_type"], equal_to("w"))


def test_build_location_webhook_payload_merges_location_metadata(
    admin_user: User,
) -> None:
    username = str(admin_user.username)
    payload = build_location_webhook_payload(
        lat=TEST_LOCATION_DEFAULT_LAT,
        lon=TEST_LOCATION_DEFAULT_LON,
        user_id=username,
        reported_at_iso="2026-06-30T14:01:22Z",
        timestamp_iso="2026-06-30T12:09:05Z",
        location_metadata={
            "fix_source": "network",
            "trigger": "p",
            "wifi_ssid": "home",
        },
    )
    assert_that(payload["source"], equal_to("my-tracks"))
    assert_that(payload["reported_at"], equal_to("2026-06-30T14:01:22Z"))
    assert_that(payload["timestamp"], equal_to("2026-06-30T12:09:05Z"))
    assert_that(payload["fix_source"], equal_to("network"))
    assert_that(payload["trigger"], equal_to("p"))
    assert_that(payload["wifi_ssid"], equal_to("home"))


def test_location_metadata_for_webhook_includes_optional_fields(
    admin_user: User,
    db: Any,
) -> None:
    device = Device.objects.create(
        owner=admin_user,
        device_id="pixel7pro",
        mqtt_user=admin_user.username,
    )
    created_at = timezone.now()
    location = Location.objects.create(
        device=device,
        latitude=Decimal("41.194085"),
        longitude=Decimal("-73.888365"),
        timestamp=created_at,
        accuracy=100,
        connection_type="w",
        received_via="mqtt",
        owntracks_message_id="abc123",
        owntracks_created_at=created_at,
        trigger="p",
        battery_status=2,
        fix_source="network",
        vertical_accuracy=5,
        course=180,
        monitoring_mode=2,
        wifi_bssid="aa:bb:cc:dd:ee:ff",
        wifi_ssid="home",
        in_regions=["home"],
        altitude=42,
        velocity=3,
        battery_level=85,
        tracker_id="01",
    )
    metadata = location_metadata_for_webhook(location)
    assert_that(metadata["owntracks_message_id"], equal_to("abc123"))
    assert_that(metadata["trigger"], equal_to("p"))
    assert_that(metadata["fix_source"], equal_to("network"))
    assert_that(metadata["wifi_ssid"], equal_to("home"))
    assert_that(metadata["in_regions"], equal_to(["home"]))
    assert_that(metadata["vertical_accuracy_m"], equal_to(5))
    assert_that(metadata["battery_status"], equal_to(2))


def test_location_relay_fingerprint_uses_message_id_when_present(
    admin_user: User,
    db: Any,
) -> None:
    device = Device.objects.create(
        owner=admin_user,
        device_id="pixel7pro",
        mqtt_user=admin_user.username,
    )
    location = Location.objects.create(
        device=device,
        latitude=Decimal("41.194085"),
        longitude=Decimal("-73.888365"),
        timestamp=timezone.now(),
        accuracy=12,
        received_via="mqtt",
        owntracks_message_id="msg-42",
    )
    assert_that(
        location_relay_fingerprint(location),
        equal_to(f"{admin_user.username}|msg:msg-42"),
    )


def test_location_relay_fingerprint_falls_back_to_report_time(
    admin_user: User,
    db: Any,
) -> None:
    device = Device.objects.create(
        owner=admin_user,
        device_id="pixel7pro",
        mqtt_user=admin_user.username,
    )
    reported = timezone.now()
    location = Location.objects.create(
        device=device,
        latitude=Decimal("41.194085"),
        longitude=Decimal("-73.888365"),
        timestamp=reported - timedelta(hours=2),
        accuracy=12,
        received_via="mqtt",
        owntracks_created_at=reported,
    )
    fingerprint = location_relay_fingerprint(location)
    assert_that(fingerprint.startswith(f"{admin_user.username}|report:"), is_(True))
    assert_that(fingerprint.endswith("|41.194085|-73.888365"), is_(True))


def test_location_relay_fingerprint_falls_back_to_fix_time_without_created_at(
    admin_user: User,
    db: Any,
) -> None:
    device = Device.objects.create(
        owner=admin_user,
        device_id="pixel7pro",
        mqtt_user=admin_user.username,
    )
    fix_at = timezone.now() - timedelta(hours=2)
    location = Location.objects.create(
        device=device,
        latitude=Decimal("41.194085"),
        longitude=Decimal("-73.888365"),
        timestamp=fix_at,
        accuracy=12,
        received_via="mqtt",
    )
    fingerprint = location_relay_fingerprint(location)
    assert_that(fingerprint.startswith(f"{admin_user.username}|fix:"), is_(True))
    assert_that(fingerprint.endswith("|41.194085|-73.888365"), is_(True))


def test_test_location_update_uses_test_url(admin_client: APIClient, admin_user: User) -> None:
    admin_client.post("/api/admin/domesti-bot/pair/", _pair_payload(), format="json")
    mock_response = MagicMock()
    mock_response.__enter__.return_value = mock_response
    mock_response.__exit__.return_value = False
    mock_response.status = 200
    mock_response.read.return_value = b'{"ok":true}'

    with patch("app.domesti_bot.urllib.request.urlopen", return_value=mock_response):
        response = admin_client.post(
            "/api/admin/domesti-bot/test-location-update/",
            {"user_id": admin_user.username},
            format="json",
        )

    assert_that(response.status_code, equal_to(status.HTTP_200_OK))
    assert_that(response.json()["ok"], is_(True))
    config = DomestiBotConfig.get_solo()
    recent_log = cast(list[dict[str, Any]], config.recent_webhook_log)
    assert_that(recent_log, has_length(2))
    assert_that(recent_log[0]["source"], equal_to("test"))
    assert_that(recent_log[0]["user_id"], equal_to(admin_user.username))
    assert_that(recent_log[0]["payload"]["user_id"], equal_to(admin_user.username))
    assert_that(
        recent_log[0]["post_url"],
        equal_to("http://192.168.1.10:8003/v1/webhooks/presence/test"),
    )


def test_test_location_update_reports_failure_with_url(admin_client: APIClient, admin_user: User) -> None:
    admin_client.post("/api/admin/domesti-bot/pair/", _pair_payload(), format="json")
    with patch(
        "app.domesti_bot.urllib.request.urlopen",
        side_effect=__import__("urllib").error.URLError("connection refused"),
    ):
        response = admin_client.post(
            "/api/admin/domesti-bot/test-location-update/",
            {"user_id": admin_user.username},
            format="json",
        )

    assert_that(response.status_code, equal_to(status.HTTP_200_OK))
    body = response.json()
    assert_that(body["ok"], is_(False))
    assert_that(
        body["post_url"],
        equal_to("http://192.168.1.10:8003/v1/webhooks/presence/test"),
    )
    assert_that(body["message"], contains_string("connection refused"))
    assert_that(body["message"], contains_string(body["post_url"]))


def test_send_location_webhook_logs_unexpected_delivery_error(admin_client: APIClient, admin_user: User) -> None:
    admin_client.post("/api/admin/domesti-bot/pair/", _pair_payload(), format="json")
    config = DomestiBotConfig.get_solo()
    payload = build_location_webhook_payload(
        lat=TEST_LOCATION_DEFAULT_LAT,
        lon=TEST_LOCATION_DEFAULT_LON,
        user_id=str(admin_user.username),
    )
    with patch("app.domesti_bot.urllib.request.urlopen", side_effect=RuntimeError("unexpected")):
        entry = send_location_webhook(config, payload=payload, source="test")

    assert_that(entry["success"], is_(False))
    assert_that(entry["response_preview"], contains_string("unexpected"))
    recent_log = cast(list[dict[str, Any]], config.recent_webhook_log)
    assert_that(recent_log[0]["source"], equal_to("test"))
    assert_that(recent_log[0]["success"], is_(False))
    assert_that(
        recent_log[0]["post_url"],
        equal_to("http://192.168.1.10:8003/v1/webhooks/presence/test"),
    )


def test_webhook_log_ring_buffer_keeps_five(admin_client: APIClient) -> None:
    config = DomestiBotConfig.get_solo()
    for index in range(7):
        append_webhook_log_entry(
            config,
            {
                "sent_at": timezone.now().isoformat(),
                "success": index % 2 == 0,
                "http_status": 200 if index % 2 == 0 else 500,
                "user_id": f"user{index}",
                "payload": {"n": index},
                "response_preview": "ok",
                "source": "live",
                "elapsed_ms": 10,
            },
        )
        config.refresh_from_db()

    recent_log = cast(list[dict[str, Any]], config.recent_webhook_log)
    assert_that(recent_log, has_length(5))


def test_record_relayed_location_keeps_fingerprint_committed_after_snapshot(db: Any) -> None:
    config = DomestiBotConfig.get_solo()
    config.last_relayed_location_by_user = {"alice": "alice-old"}
    config.save(update_fields=["last_relayed_location_by_user", "updated_at"])
    stale = DomestiBotConfig.get_solo()
    concurrent = DomestiBotConfig.get_solo()
    concurrent.last_relayed_location_by_user = {"alice": "alice-new"}
    concurrent.save(update_fields=["last_relayed_location_by_user", "updated_at"])

    record_relayed_location(stale, user_id="bob", fingerprint="bob-fp")

    saved = cast(dict[str, str], DomestiBotConfig.get_solo().last_relayed_location_by_user)
    assert_that(saved, equal_to({"alice": "alice-new", "bob": "bob-fp"}))
    assert_that(cast(dict[str, str], stale.last_relayed_location_by_user).get("bob"), equal_to("bob-fp"))


def test_append_webhook_log_entry_keeps_entry_committed_after_snapshot(db: Any) -> None:
    config = DomestiBotConfig.get_solo()
    config.recent_webhook_log = [{"source": "old"}]
    config.save(update_fields=["recent_webhook_log", "updated_at"])
    stale = DomestiBotConfig.get_solo()
    concurrent = DomestiBotConfig.get_solo()
    concurrent.recent_webhook_log = [{"source": "concurrent"}, {"source": "old"}]
    concurrent.save(update_fields=["recent_webhook_log", "updated_at"])

    append_webhook_log_entry(stale, {"source": "mine"})

    recent_log = cast(list[dict[str, Any]], DomestiBotConfig.get_solo().recent_webhook_log)
    assert_that([entry["source"] for entry in recent_log], equal_to(["mine", "concurrent", "old"]))
    assert_that(cast(list[dict[str, Any]], stale.recent_webhook_log)[0]["source"], equal_to("mine"))


def test_patch_config_updates_remote_request_toggle(admin_client: APIClient) -> None:
    admin_client.post("/api/admin/domesti-bot/pair/", _pair_payload(), format="json")
    response = admin_client.patch(
        "/api/admin/domesti-bot/config/",
        {"remote_request_location_enabled": True},
        format="json",
    )
    assert_that(response.status_code, equal_to(status.HTTP_200_OK))
    assert_that(response.json()["remote_request_location_enabled"], is_(True))

    config = DomestiBotConfig.get_solo()
    assert_that(bool(config.remote_request_location_enabled), is_(True))


def test_patch_config_updates_user_cooldown(admin_client: APIClient) -> None:
    admin_client.post("/api/admin/domesti-bot/pair/", _pair_payload(), format="json")
    response = admin_client.patch(
        "/api/admin/domesti-bot/config/",
        {"location_request_user_cooldown_seconds": 45},
        format="json",
    )
    assert_that(response.status_code, equal_to(status.HTTP_200_OK))
    assert_that(response.json()["location_request_user_cooldown_seconds"], equal_to(45))
    assert_that(response.json()["location_request_rate_limits"]["user_cooldown_seconds"], equal_to(45))

    config = DomestiBotConfig.get_solo()
    assert_that(cast(int, config.location_request_user_cooldown_seconds), equal_to(45))


def test_patch_config_rejects_boolean_user_cooldown(admin_client: APIClient) -> None:
    admin_client.post("/api/admin/domesti-bot/pair/", _pair_payload(), format="json")
    response = admin_client.patch(
        "/api/admin/domesti-bot/config/",
        {"location_request_user_cooldown_seconds": True},
        format="json",
    )
    assert_that(response.status_code, equal_to(status.HTTP_400_BAD_REQUEST))
    assert_that(
        response.json()["errors"],
        has_item("location_request_user_cooldown_seconds must be a positive integer"),
    )


def test_config_get_includes_remote_request_toggle(admin_client: APIClient) -> None:
    pair_response = admin_client.post("/api/admin/domesti-bot/pair/", _pair_payload(), format="json")
    assert_that(pair_response.status_code, equal_to(status.HTTP_200_OK))
    response = admin_client.get("/api/admin/domesti-bot/config/")
    assert_that(response.status_code, equal_to(status.HTTP_200_OK))
    body = response.json()
    assert_that(body["is_paired"], is_(True))
    assert_that(body["remote_request_location_enabled"], is_(False))
    assert_that(body["location_request_device_cooldown_seconds"], equal_to(2))
    assert_that(body["location_request_user_cooldown_seconds"], equal_to(30))
    assert_that(
        body["location_request_rate_limits"],
        has_entries(
            {
                "user_cooldown_seconds": LOCATION_REQUEST_USER_COOLDOWN_SECONDS_DEFAULT,
                "device_cooldown_seconds": 2,
                "user_cooldown_seconds_by_reason": has_entries({"approach_monitoring": 5}),
            }
        ),
    )


def test_admin_panel_integrations_tab(django_admin_client: Client, admin_client: APIClient) -> None:
    admin_client.post("/api/admin/domesti-bot/pair/", _pair_payload(), format="json")
    response = django_admin_client.get("/admin-panel/")
    assert_that(response.status_code, equal_to(200))
    content = response.content.decode()
    assert_that(content, contains_string('data-tab="integrations"'))
    assert_that(content, contains_string("Integrations"))
    assert_that(content, contains_string('class="pairing-badge paired">Paired</span>'))
    assert_that(
        content,
        contains_string(
            'href="http://192.168.1.10:8003" target="_blank" rel="noopener noreferrer">domesti-bot</a> again.'
        ),
    )
    assert_that(content, contains_string("Test location update webhook"))
    assert_that(content, contains_string("Allow domesti-bot to request device location via API key"))
    assert_that(content, contains_string("Per-user request cooldown"))
    assert_that(content, contains_string("Per-device request cooldown"))
    assert_that(content, contains_string("domesti-bot instance"))
    assert_that(content, contains_string("http://192.168.1.10:8003"))
    assert_that(content, not_(contains_string('id="domesti-api-key-toggle"')))
    assert_that(content, contains_string("js-domesti-paired-at"))
    assert_that(content, not_(contains_string("Recent activity (last 5)")))
    assert_that(content, not_(contains_string("Save domesti-bot settings")))


def test_admin_panel_toggle_via_api(admin_client: APIClient) -> None:
    admin_client.post("/api/admin/domesti-bot/pair/", _pair_payload(), format="json")
    response = admin_client.patch(
        "/api/admin/domesti-bot/config/",
        {"location_updates_enabled": False},
        format="json",
    )
    assert_that(response.status_code, equal_to(status.HTTP_200_OK))
    config = DomestiBotConfig.get_solo()
    assert_that(bool(config.location_updates_enabled), is_(False))
