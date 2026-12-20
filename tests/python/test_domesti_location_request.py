"""Tests for domesti-bot request-location machine API."""

from __future__ import annotations

import os
import subprocess
import sys
import threading
from collections.abc import Iterator
from datetime import timedelta
from typing import Any, cast
from unittest.mock import MagicMock, patch

import pytest
import time_machine
from django.contrib.auth.models import User
from django.db import connection, connections
from django.db.models.query import QuerySet
from django.db.utils import OperationalError
from django.utils import timezone
from hamcrest import (
    assert_that,
    contains_string,
    equal_to,
    has_entries,
    has_key,
    has_length,
    none,
    not_none,
)
from rest_framework import status
from rest_framework.test import APIClient

from app.domesti_bot import append_webhook_log_entry, pair_domesti_bot, record_relayed_location
from app.domesti_bot_auth import DOMESTI_API_KEY_HEADER
from app.domesti_location_request import (
    _SQLITE_LOCK_BUSY_TIMEOUT_MS,
    LOCATION_REQUEST_APPROACH_MONITORING_USER_COOLDOWN_SECONDS,
    LOCATION_REQUEST_USER_COOLDOWN_SECONDS_DEFAULT,
    LocationRequestError,
    _locked_domesti_config,
    _unrecorded_device_cooldowns,
    clear_device_location_request,
    clear_location_request,
    record_device_location_request,
    record_location_request,
    request_all_devices_location,
    request_single_device_location,
)
from app.domesti_location_request_lock import sqlite_domesti_location_request_lock
from app.domesti_location_request_queue import (
    domesti_location_request_lock,
    drain_location_request_queue,
)
from app.domesti_relay import relay_location_to_domesti_bot
from app.location_latest import note_location_created
from app.models import (
    Device,
    DomestiBotConfig,
    Location,
    OwnTracksMessage,
    Transition,
    TransitionAction,
    Waypoint,
)
from app.mqtt.plugin import (
    save_location_to_db,
    save_lwt_to_db,
    save_transition_to_db,
    save_waypoints_to_db,
)
from app.sqlite_lock_retry import SQLITE_LOCK_BUSY_TIMEOUT_MS, _sqlite_busy_timeout_ms, retry_on_sqlite_lock

ALL_DEVICES_URL = "/api/domesti-bot/users/{user_id}/request-location/"
DEVICE_URL = "/api/domesti-bot/users/{user_id}/devices/{device_id}/request-location/"


@pytest.fixture
def tracked_user(db: Any) -> User:
    return User.objects.create_user(username="kristen")


@pytest.fixture(autouse=True)
def _reset_unrecorded_device_cooldowns() -> Iterator[None]:
    _unrecorded_device_cooldowns.mqtt_device_id_to_cooldown_until.clear()
    yield
    _unrecorded_device_cooldowns.mqtt_device_id_to_cooldown_until.clear()


@pytest.fixture
def api_client() -> APIClient:
    return APIClient()


def _assert_second_request_waits_while_worker_holds(
    api_client: APIClient,
    *,
    first_url: str,
    second_url: str,
    entered: threading.Event,
    release: threading.Event,
) -> None:
    """Require the second POST to block until the worker releases the request lock."""
    second_blocked_on_lock = threading.Event()
    second_finished = threading.Event()
    second_outcome = threading.Event()
    second_status: list[int] = []
    second_error: list[BaseException] = []
    request_lock = domesti_location_request_lock()

    class _ObservedRequestLock:
        def __enter__(self) -> None:
            if request_lock.acquire(blocking=False):
                return
            second_blocked_on_lock.set()
            second_outcome.set()
            request_lock.acquire()

        def __exit__(self, *_args: object) -> None:
            request_lock.release()

    def post_second_request() -> None:
        try:
            response = APIClient().post(
                second_url,
                _request_body(reason="stale_watchdog"),
                format="json",
                headers=_auth_headers(),
            )
            second_status.append(response.status_code)
        except BaseException as exc:
            second_error.append(exc)
        finally:
            second_finished.set()
            second_outcome.set()

    second_thread = threading.Thread(target=post_second_request)
    try:
        first = api_client.post(
            first_url,
            _request_body(reason="stale_watchdog"),
            format="json",
            headers=_auth_headers(),
        )
        assert_that(first.status_code, equal_to(status.HTTP_202_ACCEPTED))
        assert_that(entered.wait(timeout=2.0), equal_to(True))
        with patch(
            "app.domesti_bot_api.domesti_location_request_lock",
            return_value=_ObservedRequestLock(),
        ):
            second_thread.start()
            assert_that(second_outcome.wait(timeout=2.0), equal_to(True))
            assert_that(second_blocked_on_lock.is_set(), equal_to(True))
            assert_that(second_finished.is_set(), equal_to(False))
            release.set()
            second_thread.join(timeout=2.0)
    finally:
        release.set()
        if second_thread.ident is not None:
            second_thread.join(timeout=2.0)
    drain_location_request_queue()

    assert_that(second_thread.is_alive(), equal_to(False))
    assert_that(second_error, equal_to([]))
    assert_that(second_status, equal_to([status.HTTP_202_ACCEPTED]))


def _create_request_users() -> None:
    hcma = User.objects.create_user(username="hcma")
    kristen = User.objects.create_user(username="kristen")
    for user, device_id in ((hcma, "pixel7pro"), (kristen, "pixel7")):
        Device.objects.create(
            owner=user,
            device_id=device_id,
            mqtt_user=user.username,
        )


def _pair_and_enable_remote_request() -> None:
    config = DomestiBotConfig.get_solo()
    pair_domesti_bot(
        config,
        api_key="domesti-secret-key",
        user_location_test_url="http://192.168.1.10:8003/v1/webhooks/presence/test",
        user_location_update_url="http://192.168.1.10:8003/v1/webhooks/presence",
        domesti_base_url="http://192.168.1.10:8003",
    )
    config.remote_request_location_enabled = True
    config.save(update_fields=["remote_request_location_enabled", "updated_at"])


def _auth_headers(api_key: str = "domesti-secret-key") -> dict[str, str]:
    return {DOMESTI_API_KEY_HEADER: api_key}


def _request_body(**overrides: Any) -> dict[str, str]:
    body = {"reason": "accuracy_streak"}
    body.update(overrides)
    return body


def test_request_location_requires_relay_key(api_client: APIClient, db: Any) -> None:
    _pair_and_enable_remote_request()

    response = api_client.post(
        ALL_DEVICES_URL.format(user_id="kristen"),
        _request_body(),
        format="json",
    )
    assert_that(response.status_code, equal_to(status.HTTP_403_FORBIDDEN))
    assert_that(response.json()["detail"], equal_to("Invalid or missing domesti-bot API key"))


def test_request_location_rejects_invalid_relay_key(api_client: APIClient, db: Any) -> None:
    _pair_and_enable_remote_request()

    response = api_client.post(
        ALL_DEVICES_URL.format(user_id="kristen"),
        _request_body(),
        format="json",
        headers=_auth_headers("wrong-key"),
    )
    assert_that(response.status_code, equal_to(status.HTTP_403_FORBIDDEN))


@pytest.mark.parametrize(
    "bad_key",
    ["clé-secrète", "domesti-secret-key\u2603", "x" * 5000],
    ids=["latin1-accents", "non-latin1-suffix", "oversized"],
)
def test_request_location_rejects_unusual_relay_key_with_403(
    api_client: APIClient, db: Any, bad_key: str
) -> None:
    _pair_and_enable_remote_request()

    response = api_client.post(
        ALL_DEVICES_URL.format(user_id="kristen"),
        _request_body(),
        format="json",
        headers=_auth_headers(bad_key),
    )
    assert_that(response.status_code, equal_to(status.HTTP_403_FORBIDDEN))
    assert_that(response.json()["detail"], equal_to("Invalid or missing domesti-bot API key"))


def test_request_location_accepts_non_ascii_stored_key(
    api_client: APIClient,
    db: Any,
    tracked_user: User,
) -> None:
    config = DomestiBotConfig.get_solo()
    pair_domesti_bot(
        config,
        api_key="clé-secrète",
        user_location_test_url="http://192.168.1.10:8003/v1/webhooks/presence/test",
        user_location_update_url="http://192.168.1.10:8003/v1/webhooks/presence",
        domesti_base_url="http://192.168.1.10:8003",
    )
    config.remote_request_location_enabled = True
    config.save(update_fields=["remote_request_location_enabled", "updated_at"])
    Device.objects.create(
        owner=tracked_user,
        device_id="pixel7pro",
        mqtt_user=tracked_user.username,
    )

    mock_request_location = MagicMock(return_value=True)
    with patch("app.domesti_location_request.async_to_sync", return_value=mock_request_location):
        response = api_client.post(
            ALL_DEVICES_URL.format(user_id=tracked_user.username),
            _request_body(),
            format="json",
            headers=_auth_headers("clé-secrète"),
        )

    assert_that(response.status_code, equal_to(status.HTTP_202_ACCEPTED))


def test_request_location_rejects_when_capability_disabled(api_client: APIClient, db: Any) -> None:
    config = DomestiBotConfig.get_solo()
    pair_domesti_bot(
        config,
        api_key="domesti-secret-key",
        user_location_test_url="http://192.168.1.10:8003/v1/webhooks/presence/test",
        user_location_update_url="http://192.168.1.10:8003/v1/webhooks/presence",
        domesti_base_url="http://192.168.1.10:8003",
    )

    response = api_client.post(
        ALL_DEVICES_URL.format(user_id="kristen"),
        _request_body(),
        format="json",
        headers=_auth_headers(),
    )
    assert_that(response.status_code, equal_to(status.HTTP_403_FORBIDDEN))
    assert_that(
        response.json()["detail"],
        equal_to("Remote request-location via API key is disabled"),
    )


def test_request_location_rejects_when_unpaired(api_client: APIClient, db: Any) -> None:
    response = api_client.post(
        ALL_DEVICES_URL.format(user_id="kristen"),
        _request_body(),
        format="json",
        headers=_auth_headers("unused"),
    )
    assert_that(response.status_code, equal_to(status.HTTP_403_FORBIDDEN))
    assert_that(response.json()["detail"], equal_to("Not paired"))


def test_admin_export_rejects_relay_key(api_client: APIClient, db: Any) -> None:
    _pair_and_enable_remote_request()

    response = api_client.get(
        "/api/admin/users-with-devices/",
        headers=_auth_headers(),
    )
    assert_that(response.status_code, equal_to(status.HTTP_403_FORBIDDEN))


def test_request_location_unknown_user(api_client: APIClient, db: Any) -> None:
    _pair_and_enable_remote_request()

    response = api_client.post(
        ALL_DEVICES_URL.format(user_id="missing-user"),
        _request_body(),
        format="json",
        headers=_auth_headers(),
    )
    assert_that(response.status_code, equal_to(status.HTTP_404_NOT_FOUND))
    assert_that(response.json()["detail"], contains_string("missing-user"))


def test_request_location_inactive_user(api_client: APIClient, db: Any) -> None:
    _pair_and_enable_remote_request()
    User.objects.create_user(username="inactive-user", is_active=False)

    response = api_client.post(
        ALL_DEVICES_URL.format(user_id="inactive-user"),
        _request_body(),
        format="json",
        headers=_auth_headers(),
    )
    assert_that(response.status_code, equal_to(status.HTTP_404_NOT_FOUND))
    assert_that(response.json()["detail"], contains_string("inactive-user"))


def test_request_all_devices_no_owned_device(
    api_client: APIClient,
    db: Any,
    tracked_user: User,
) -> None:
    _pair_and_enable_remote_request()

    response = api_client.post(
        ALL_DEVICES_URL.format(user_id=tracked_user.username),
        _request_body(),
        format="json",
        headers=_auth_headers(),
    )
    assert_that(response.status_code, equal_to(status.HTTP_404_NOT_FOUND))
    assert_that(response.json()["detail"], contains_string("No owned devices"))


def test_request_location_invalid_reason(
    api_client: APIClient,
    db: Any,
    tracked_user: User,
) -> None:
    _pair_and_enable_remote_request()
    Device.objects.create(
        owner=tracked_user,
        device_id="pixel7pro",
        mqtt_user=tracked_user.username,
    )

    response = api_client.post(
        ALL_DEVICES_URL.format(user_id=tracked_user.username),
        _request_body(reason="invalid"),
        format="json",
        headers=_auth_headers(),
    )
    assert_that(response.status_code, equal_to(status.HTTP_400_BAD_REQUEST))


def test_request_all_devices_mqtt_unavailable(
    api_client: APIClient,
    db: Any,
    tracked_user: User,
) -> None:
    _pair_and_enable_remote_request()
    Device.objects.create(
        owner=tracked_user,
        device_id="pixel7pro",
        mqtt_user=tracked_user.username,
    )

    with patch(
        "app.domesti_location_request.async_to_sync",
        side_effect=RuntimeError("No MQTT client configured"),
    ):
        response = api_client.post(
            ALL_DEVICES_URL.format(user_id=tracked_user.username),
            _request_body(),
            format="json",
            headers=_auth_headers(),
        )

    assert_that(response.status_code, equal_to(status.HTTP_503_SERVICE_UNAVAILABLE))
    assert_that(response.json()["detail"], equal_to("MQTT broker unavailable"))
    config = DomestiBotConfig.get_solo()
    assert_that(cast(dict[str, str], config.last_location_request_at_by_user), equal_to({}))


def test_request_all_devices_success(
    api_client: APIClient,
    db: Any,
    tracked_user: User,
) -> None:
    _pair_and_enable_remote_request()
    Device.objects.create(
        owner=tracked_user,
        device_id="pixel7pro",
        mqtt_user=tracked_user.username,
    )
    Device.objects.create(
        owner=tracked_user,
        device_id="ipad",
        mqtt_user=tracked_user.username,
    )

    mock_request_location = MagicMock(return_value=True)
    with patch("app.domesti_location_request.async_to_sync", return_value=mock_request_location):
        response = api_client.post(
            ALL_DEVICES_URL.format(user_id=tracked_user.username),
            _request_body(reason="deferred_edge", rule_id="rule-1", geofence_id="home"),
            format="json",
            headers=_auth_headers(),
        )

    assert_that(response.status_code, equal_to(status.HTTP_202_ACCEPTED))
    body = response.json()
    assert_that(body["user_id"], equal_to(tracked_user.username))
    assert_that(body["reason"], equal_to("deferred_edge"))
    assert_that(body["device_ids"], has_length(2))
    assert_that(body, has_key("requested_at"))
    assert_that(body, has_key("cooldown_until"))
    assert_that(body["user_cooldown_seconds"], equal_to(LOCATION_REQUEST_USER_COOLDOWN_SECONDS_DEFAULT))
    assert_that(body["device_cooldown_seconds"], equal_to(2))
    assert_that(
        body["user_cooldown_seconds_by_reason"],
        has_entries({"approach_monitoring": LOCATION_REQUEST_APPROACH_MONITORING_USER_COOLDOWN_SECONDS}),
    )
    assert_that(mock_request_location.call_count, equal_to(2))

    username = str(tracked_user.username)
    config = DomestiBotConfig.get_solo()
    last_by_user = cast(dict[str, str], config.last_location_request_at_by_user)
    assert_that(last_by_user[username], equal_to(body["requested_at"]))


def test_request_single_device_success(
    api_client: APIClient,
    db: Any,
    tracked_user: User,
) -> None:
    _pair_and_enable_remote_request()
    Device.objects.create(
        owner=tracked_user,
        device_id="pixel7pro",
        mqtt_user=tracked_user.username,
    )
    Device.objects.create(
        owner=tracked_user,
        device_id="ipad",
        mqtt_user=tracked_user.username,
    )

    mock_request_location = MagicMock(return_value=True)
    with patch("app.domesti_location_request.async_to_sync", return_value=mock_request_location):
        response = api_client.post(
            DEVICE_URL.format(user_id=tracked_user.username, device_id="ipad"),
            _request_body(reason="boundary_proximity"),
            format="json",
            headers=_auth_headers(),
        )

    assert_that(response.status_code, equal_to(status.HTTP_202_ACCEPTED))
    assert_that(
        response.json(),
        has_entries(
            {
                "user_id": tracked_user.username,
                "device_id": f"{tracked_user.username}/ipad",
                "reason": "boundary_proximity",
                "device_cooldown_seconds": 2,
            }
        ),
    )
    mock_request_location.assert_called_once()


def test_request_single_device_unknown_device(
    api_client: APIClient,
    db: Any,
    tracked_user: User,
) -> None:
    _pair_and_enable_remote_request()
    Device.objects.create(
        owner=tracked_user,
        device_id="pixel7pro",
        mqtt_user=tracked_user.username,
    )

    response = api_client.post(
        DEVICE_URL.format(user_id=tracked_user.username, device_id="missing"),
        _request_body(),
        format="json",
        headers=_auth_headers(),
    )
    assert_that(response.status_code, equal_to(status.HTTP_404_NOT_FOUND))
    assert_that(response.json()["detail"], contains_string("Unknown device"))


def test_request_device_enforces_cooldown(
    api_client: APIClient,
    db: Any,
    tracked_user: User,
) -> None:
    _pair_and_enable_remote_request()
    Device.objects.create(
        owner=tracked_user,
        device_id="pixel7pro",
        mqtt_user=tracked_user.username,
    )

    requested_at = timezone.now()
    mqtt_device_id = f"{tracked_user.username}/pixel7pro"
    config = DomestiBotConfig.get_solo()
    config.last_location_request_at_by_device = {
        mqtt_device_id: requested_at.isoformat().replace("+00:00", "Z"),
    }
    config.save(update_fields=["last_location_request_at_by_device", "updated_at"])

    response = api_client.post(
        DEVICE_URL.format(user_id=tracked_user.username, device_id="pixel7pro"),
        _request_body(),
        format="json",
        headers=_auth_headers(),
    )

    assert_that(response.status_code, equal_to(status.HTTP_409_CONFLICT))
    body = response.json()
    assert_that(body["detail"], equal_to("Device location request cooldown active"))
    assert_that(body, has_key("cooldown_until"))


def test_request_all_devices_enforces_user_cooldown(
    api_client: APIClient,
    db: Any,
    tracked_user: User,
) -> None:
    _pair_and_enable_remote_request()
    Device.objects.create(
        owner=tracked_user,
        device_id="pixel7pro",
        mqtt_user=tracked_user.username,
    )

    requested_at = timezone.now()
    config = DomestiBotConfig.get_solo()
    config.last_location_request_at_by_user = {
        tracked_user.username: requested_at.isoformat().replace("+00:00", "Z"),
    }
    config.save(update_fields=["last_location_request_at_by_user", "updated_at"])

    response = api_client.post(
        ALL_DEVICES_URL.format(user_id=tracked_user.username),
        _request_body(),
        format="json",
        headers=_auth_headers(),
    )

    assert_that(response.status_code, equal_to(status.HTTP_409_CONFLICT))
    body = response.json()
    assert_that(body["detail"], equal_to("Location request cooldown active"))
    assert_that(body, has_key("cooldown_until"))
    assert_that(body["user_cooldown_seconds"], equal_to(LOCATION_REQUEST_USER_COOLDOWN_SECONDS_DEFAULT))
    assert_that(
        body["user_cooldown_seconds_by_reason"],
        has_entries({"approach_monitoring": LOCATION_REQUEST_APPROACH_MONITORING_USER_COOLDOWN_SECONDS}),
    )


@pytest.mark.parametrize("reason", ["stale_watchdog", "approach_monitoring"])
def test_monitoring_reasons_accepted(
    api_client: APIClient,
    db: Any,
    tracked_user: User,
    reason: str,
) -> None:
    _pair_and_enable_remote_request()
    Device.objects.create(
        owner=tracked_user,
        device_id="pixel7pro",
        mqtt_user=tracked_user.username,
    )

    with patch("app.domesti_location_request.async_to_sync", return_value=MagicMock(return_value=True)):
        response = api_client.post(
            ALL_DEVICES_URL.format(user_id=tracked_user.username),
            _request_body(reason=reason),
            format="json",
            headers=_auth_headers(),
        )

    assert_that(response.status_code, equal_to(status.HTTP_202_ACCEPTED))
    assert_that(response.json()["reason"], equal_to(reason))


def test_approach_monitoring_allows_shorter_user_cooldown(
    api_client: APIClient,
    db: Any,
    tracked_user: User,
) -> None:
    _pair_and_enable_remote_request()
    Device.objects.create(
        owner=tracked_user,
        device_id="pixel7pro",
        mqtt_user=tracked_user.username,
    )

    requested_at = timezone.now() - timedelta(seconds=10)
    config = DomestiBotConfig.get_solo()
    config.last_location_request_at_by_user = {
        tracked_user.username: requested_at.isoformat().replace("+00:00", "Z"),
    }
    config.save(update_fields=["last_location_request_at_by_user", "updated_at"])

    with patch("app.domesti_location_request.async_to_sync", return_value=MagicMock(return_value=True)):
        blocked = api_client.post(
            ALL_DEVICES_URL.format(user_id=tracked_user.username),
            _request_body(reason="stale_watchdog"),
            format="json",
            headers=_auth_headers(),
        )
        allowed = api_client.post(
            ALL_DEVICES_URL.format(user_id=tracked_user.username),
            _request_body(reason="approach_monitoring"),
            format="json",
            headers=_auth_headers(),
        )

    assert_that(blocked.status_code, equal_to(status.HTTP_409_CONFLICT))
    assert_that(allowed.status_code, equal_to(status.HTTP_202_ACCEPTED))


def test_user_cooldown_default_is_thirty_seconds() -> None:
    assert_that(LOCATION_REQUEST_USER_COOLDOWN_SECONDS_DEFAULT, equal_to(30))


@pytest.fixture
def background_location_request_worker() -> Iterator[None]:
    """Use the in-memory worker thread instead of inline processing."""
    from app.domesti_location_request_queue import (
        drain_location_request_queue,
        set_inline_processing,
        start_location_request_worker,
        stop_location_request_worker,
    )

    set_inline_processing(False)
    start_location_request_worker()
    try:
        yield
    finally:
        try:
            drain_location_request_queue()
        finally:
            stop_location_request_worker()
            set_inline_processing(True)


@pytest.mark.django_db(transaction=True)
def test_async_queue_returns_before_worker_finishes(
    api_client: APIClient,
    db: Any,
    tracked_user: User,
    background_location_request_worker: None,
) -> None:
    from app.domesti_location_request_queue import drain_location_request_queue

    _pair_and_enable_remote_request()
    Device.objects.create(
        owner=tracked_user,
        device_id="pixel7pro",
        mqtt_user=tracked_user.username,
    )

    publish_gate = threading.Event()

    def blocked_publish(*_args: object, **_kwargs: object) -> bool:
        publish_gate.wait(timeout=1.0)
        return True

    mock_request_location = MagicMock(side_effect=blocked_publish)
    with patch("app.domesti_location_request.async_to_sync", return_value=mock_request_location):
        response = api_client.post(
            ALL_DEVICES_URL.format(user_id=tracked_user.username),
            _request_body(reason="stale_watchdog"),
            format="json",
            headers=_auth_headers(),
        )

        assert_that(response.status_code, equal_to(status.HTTP_202_ACCEPTED))
        assert_that(mock_request_location.call_count, equal_to(0))
        publish_gate.set()
        drain_location_request_queue()
        assert_that(mock_request_location.call_count, equal_to(1))


@pytest.mark.django_db(transaction=True)
def test_async_queue_processes_multiple_users_sequentially(
    api_client: APIClient,
    db: Any,
    background_location_request_worker: None,
) -> None:
    from app.domesti_location_request_queue import drain_location_request_queue

    _pair_and_enable_remote_request()
    hcma = User.objects.create_user(username="hcma")
    kristen = User.objects.create_user(username="kristen")
    for user, device_id in ((hcma, "pixel7pro"), (kristen, "pixel7")):
        Device.objects.create(
            owner=user,
            device_id=device_id,
            mqtt_user=user.username,
        )

    mock_request_location = MagicMock(return_value=True)
    with patch("app.domesti_location_request.async_to_sync", return_value=mock_request_location):
        for user_id in ("hcma", "kristen"):
            response = api_client.post(
                ALL_DEVICES_URL.format(user_id=user_id),
                _request_body(reason="stale_watchdog"),
                format="json",
                headers=_auth_headers(),
            )
            assert_that(response.status_code, equal_to(status.HTTP_202_ACCEPTED))

        drain_location_request_queue()
        assert_that(mock_request_location.call_count, equal_to(2))

    config = DomestiBotConfig.get_solo()
    last_by_user = cast(dict[str, str], config.last_location_request_at_by_user)
    assert_that(last_by_user, has_key("hcma"))
    assert_that(last_by_user, has_key("kristen"))


@pytest.mark.django_db(transaction=True)
def test_async_queue_second_request_waits_for_worker_config_write(
    api_client: APIClient,
    db: Any,
    background_location_request_worker: None,
) -> None:
    _pair_and_enable_remote_request()
    _create_request_users()
    entered_write = threading.Event()
    release_write = threading.Event()

    def blocked_record(
        config: DomestiBotConfig,
        *,
        user_id: str,
        requested_at: Any,
    ) -> None:
        record_location_request(config, user_id=user_id, requested_at=requested_at)
        entered_write.set()
        release_write.wait()

    mock_request_location = MagicMock(return_value=True)
    with (
        patch("app.domesti_location_request.async_to_sync", return_value=mock_request_location),
        patch(
            "app.domesti_location_request.record_location_request",
            side_effect=blocked_record,
        ),
    ):
        _assert_second_request_waits_while_worker_holds(
            api_client,
            first_url=ALL_DEVICES_URL.format(user_id="hcma"),
            second_url=ALL_DEVICES_URL.format(user_id="kristen"),
            entered=entered_write,
            release=release_write,
        )


@pytest.mark.django_db(transaction=True)
def test_async_queue_second_device_request_waits_for_worker_config_write(
    api_client: APIClient,
    db: Any,
    background_location_request_worker: None,
) -> None:
    _pair_and_enable_remote_request()
    _create_request_users()
    entered_write = threading.Event()
    release_write = threading.Event()

    def blocked_record(
        config: DomestiBotConfig,
        *,
        mqtt_device_id: str,
        requested_at: Any,
    ) -> None:
        record_device_location_request(
            config,
            mqtt_device_id=mqtt_device_id,
            requested_at=requested_at,
        )
        entered_write.set()
        release_write.wait()

    mock_request_location = MagicMock(return_value=True)
    with (
        patch("app.domesti_location_request.async_to_sync", return_value=mock_request_location),
        patch(
            "app.domesti_location_request.record_device_location_request",
            side_effect=blocked_record,
        ),
    ):
        _assert_second_request_waits_while_worker_holds(
            api_client,
            first_url=DEVICE_URL.format(user_id="hcma", device_id="pixel7pro"),
            second_url=DEVICE_URL.format(user_id="kristen", device_id="pixel7"),
            entered=entered_write,
            release=release_write,
        )


@pytest.mark.django_db(transaction=True)
def test_async_queue_second_device_request_returns_while_worker_publishes(
    api_client: APIClient,
    db: Any,
    background_location_request_worker: None,
) -> None:
    _pair_and_enable_remote_request()
    _create_request_users()

    publish_entered = threading.Event()
    release_publish = threading.Event()
    second_finished = threading.Event()
    second_status: list[int] = []
    second_error: list[BaseException] = []

    def blocked_publish(*_args: object, **_kwargs: object) -> bool:
        publish_entered.set()
        release_publish.wait()
        return True

    def post_second_request() -> None:
        try:
            response = APIClient().post(
                DEVICE_URL.format(user_id="kristen", device_id="pixel7"),
                _request_body(reason="stale_watchdog"),
                format="json",
                headers=_auth_headers(),
            )
            second_status.append(response.status_code)
        except BaseException as exc:
            second_error.append(exc)
        finally:
            second_finished.set()

    mock_request_location = MagicMock(side_effect=blocked_publish)
    with patch("app.domesti_location_request.async_to_sync", return_value=mock_request_location):
        second_thread = threading.Thread(target=post_second_request)
        try:
            first = api_client.post(
                DEVICE_URL.format(user_id="hcma", device_id="pixel7pro"),
                _request_body(reason="stale_watchdog"),
                format="json",
                headers=_auth_headers(),
            )
            assert_that(first.status_code, equal_to(status.HTTP_202_ACCEPTED))
            assert_that(publish_entered.wait(timeout=2.0), equal_to(True))
            second_thread.start()
            assert_that(second_finished.wait(timeout=2.0), equal_to(True))
            assert_that(release_publish.is_set(), equal_to(False))
            assert_that(second_error, equal_to([]))
            assert_that(second_status, equal_to([status.HTTP_202_ACCEPTED]))
        finally:
            release_publish.set()
            if second_thread.ident is not None:
                second_thread.join(timeout=2.0)
        drain_location_request_queue()

    assert_that(second_thread.is_alive(), equal_to(False))
    assert_that(mock_request_location.call_count, equal_to(2))


@pytest.mark.django_db(transaction=True)
def test_async_queue_second_request_returns_while_worker_publishes(
    api_client: APIClient,
    db: Any,
    background_location_request_worker: None,
) -> None:
    _pair_and_enable_remote_request()
    _create_request_users()

    publish_entered = threading.Event()
    release_publish = threading.Event()
    second_finished = threading.Event()
    second_status: list[int] = []
    second_error: list[BaseException] = []

    def blocked_publish(*_args: object, **_kwargs: object) -> bool:
        publish_entered.set()
        release_publish.wait()
        return True

    def post_second_request() -> None:
        try:
            response = APIClient().post(
                ALL_DEVICES_URL.format(user_id="kristen"),
                _request_body(reason="stale_watchdog"),
                format="json",
                headers=_auth_headers(),
            )
            second_status.append(response.status_code)
        except BaseException as exc:
            second_error.append(exc)
        finally:
            second_finished.set()

    mock_request_location = MagicMock(side_effect=blocked_publish)
    with patch("app.domesti_location_request.async_to_sync", return_value=mock_request_location):
        second_thread = threading.Thread(target=post_second_request)
        try:
            first = api_client.post(
                ALL_DEVICES_URL.format(user_id="hcma"),
                _request_body(reason="stale_watchdog"),
                format="json",
                headers=_auth_headers(),
            )
            assert_that(first.status_code, equal_to(status.HTTP_202_ACCEPTED))
            assert_that(publish_entered.wait(timeout=2.0), equal_to(True))
            second_thread.start()
            assert_that(second_finished.wait(timeout=2.0), equal_to(True))
            assert_that(release_publish.is_set(), equal_to(False))
            assert_that(second_error, equal_to([]))
            assert_that(second_status, equal_to([status.HTTP_202_ACCEPTED]))
        finally:
            release_publish.set()
            if second_thread.ident is not None:
                second_thread.join(timeout=2.0)
        drain_location_request_queue()

    assert_that(second_thread.is_alive(), equal_to(False))
    assert_that(mock_request_location.call_count, equal_to(2))


@pytest.mark.django_db(transaction=True)
def test_async_queue_second_device_request_waits_for_worker_config_read(
    api_client: APIClient,
    db: Any,
    background_location_request_worker: None,
) -> None:
    _pair_and_enable_remote_request()
    _create_request_users()
    entered_read = threading.Event()
    release_read = threading.Event()
    real_get_solo = DomestiBotConfig.get_solo

    def blocked_get_solo(*_args: object) -> DomestiBotConfig:
        # get_solo is patched on the class, so HTTP callers see it too. Block only
        # the location-request worker; the request thread must finish its own read.
        if threading.current_thread().name == "domesti-location-request":
            entered_read.set()
            release_read.wait()
        return real_get_solo()

    mock_request_location = MagicMock(return_value=True)
    with (
        patch("app.domesti_location_request.async_to_sync", return_value=mock_request_location),
        patch(
            "app.domesti_location_request_queue.DomestiBotConfig.get_solo",
            side_effect=blocked_get_solo,
        ),
    ):
        _assert_second_request_waits_while_worker_holds(
            api_client,
            first_url=DEVICE_URL.format(user_id="hcma", device_id="pixel7pro"),
            second_url=DEVICE_URL.format(user_id="kristen", device_id="pixel7"),
            entered=entered_read,
            release=release_read,
        )


@pytest.mark.django_db(transaction=True)
def test_async_queue_second_request_waits_for_batch_device_write(
    api_client: APIClient,
    db: Any,
    background_location_request_worker: None,
) -> None:
    _pair_and_enable_remote_request()
    _create_request_users()
    entered_write = threading.Event()
    release_write = threading.Event()

    def blocked_record(
        config: DomestiBotConfig,
        *,
        mqtt_device_id: str,
        requested_at: Any,
    ) -> None:
        record_device_location_request(
            config,
            mqtt_device_id=mqtt_device_id,
            requested_at=requested_at,
        )
        entered_write.set()
        release_write.wait()

    mock_request_location = MagicMock(return_value=True)
    with (
        patch("app.domesti_location_request.async_to_sync", return_value=mock_request_location),
        patch(
            "app.domesti_location_request.record_device_location_request",
            side_effect=blocked_record,
        ),
    ):
        _assert_second_request_waits_while_worker_holds(
            api_client,
            first_url=ALL_DEVICES_URL.format(user_id="hcma"),
            second_url=ALL_DEVICES_URL.format(user_id="kristen"),
            entered=entered_write,
            release=release_write,
        )


@pytest.mark.django_db(transaction=True)
def test_async_queue_second_request_waits_for_failed_publish_clear(
    api_client: APIClient,
    db: Any,
    background_location_request_worker: None,
) -> None:
    _pair_and_enable_remote_request()
    _create_request_users()
    entered_clear = threading.Event()
    release_clear = threading.Event()

    def blocked_clear(
        config: DomestiBotConfig,
        *,
        user_id: str,
        requested_at: Any,
    ) -> None:
        clear_location_request(config, user_id=user_id, requested_at=requested_at)
        entered_clear.set()
        release_clear.wait()

    mock_request_location = MagicMock(return_value=False)
    with (
        patch("app.domesti_location_request.async_to_sync", return_value=mock_request_location),
        patch(
            "app.domesti_location_request.clear_location_request",
            side_effect=blocked_clear,
        ),
    ):
        _assert_second_request_waits_while_worker_holds(
            api_client,
            first_url=ALL_DEVICES_URL.format(user_id="hcma"),
            second_url=ALL_DEVICES_URL.format(user_id="kristen"),
            entered=entered_clear,
            release=release_clear,
        )


@pytest.mark.django_db(transaction=True)
def test_async_queue_second_device_request_waits_for_failed_publish_clear(
    api_client: APIClient,
    db: Any,
    background_location_request_worker: None,
) -> None:
    _pair_and_enable_remote_request()
    _create_request_users()
    entered_clear = threading.Event()
    release_clear = threading.Event()

    def blocked_clear(
        config: DomestiBotConfig,
        *,
        mqtt_device_id: str,
        requested_at: Any,
    ) -> None:
        clear_device_location_request(
            config,
            mqtt_device_id=mqtt_device_id,
            requested_at=requested_at,
        )
        entered_clear.set()
        release_clear.wait()

    mock_request_location = MagicMock(return_value=False)
    with (
        patch("app.domesti_location_request.async_to_sync", return_value=mock_request_location),
        patch(
            "app.domesti_location_request.clear_device_location_request",
            side_effect=blocked_clear,
        ),
    ):
        _assert_second_request_waits_while_worker_holds(
            api_client,
            first_url=DEVICE_URL.format(user_id="hcma", device_id="pixel7pro"),
            second_url=DEVICE_URL.format(user_id="kristen", device_id="pixel7"),
            entered=entered_clear,
            release=release_clear,
        )


@pytest.mark.django_db(transaction=True)
def test_async_queue_second_request_waits_for_worker_config_read(
    api_client: APIClient,
    db: Any,
    background_location_request_worker: None,
) -> None:
    _pair_and_enable_remote_request()
    _create_request_users()
    entered_read = threading.Event()
    release_read = threading.Event()
    real_get_solo = DomestiBotConfig.get_solo

    def blocked_get_solo(*_args: object) -> DomestiBotConfig:
        # get_solo is patched on the class, so HTTP callers see it too. Block only
        # the location-request worker; the request thread must finish its own read.
        if threading.current_thread().name == "domesti-location-request":
            entered_read.set()
            release_read.wait()
        return real_get_solo()

    mock_request_location = MagicMock(return_value=True)
    with (
        patch("app.domesti_location_request.async_to_sync", return_value=mock_request_location),
        patch(
            "app.domesti_location_request_queue.DomestiBotConfig.get_solo",
            side_effect=blocked_get_solo,
        ),
    ):
        _assert_second_request_waits_while_worker_holds(
            api_client,
            first_url=ALL_DEVICES_URL.format(user_id="hcma"),
            second_url=ALL_DEVICES_URL.format(user_id="kristen"),
            entered=entered_read,
            release=release_read,
        )


@pytest.mark.django_db(transaction=True)
def test_async_queue_honors_pending_user_cooldown_before_worker_persists(
    api_client: APIClient,
    db: Any,
    tracked_user: User,
    background_location_request_worker: None,
) -> None:
    from app.domesti_location_request_queue import drain_location_request_queue

    _pair_and_enable_remote_request()
    Device.objects.create(
        owner=tracked_user,
        device_id="pixel7pro",
        mqtt_user=tracked_user.username,
    )

    publish_gate = threading.Event()

    def blocked_publish(*_args: object, **_kwargs: object) -> bool:
        publish_gate.wait(timeout=1.0)
        return True

    mock_request_location = MagicMock(side_effect=blocked_publish)
    with patch("app.domesti_location_request.async_to_sync", return_value=mock_request_location):
        first = api_client.post(
            ALL_DEVICES_URL.format(user_id=tracked_user.username),
            _request_body(reason="stale_watchdog"),
            format="json",
            headers=_auth_headers(),
        )
        second = api_client.post(
            ALL_DEVICES_URL.format(user_id=tracked_user.username),
            _request_body(reason="stale_watchdog"),
            format="json",
            headers=_auth_headers(),
        )

        assert_that(first.status_code, equal_to(status.HTTP_202_ACCEPTED))
        assert_that(second.status_code, equal_to(status.HTTP_409_CONFLICT))
        assert_that(second.json()["detail"], equal_to("Location request cooldown active"))

        publish_gate.set()
        drain_location_request_queue()
        assert_that(mock_request_location.call_count, equal_to(1))


@pytest.mark.django_db(transaction=True)
def test_batch_record_preserves_device_timestamp_written_during_publish(
    db: Any,
    tracked_user: User,
) -> None:
    _pair_and_enable_remote_request()
    now = timezone.now()
    Device.objects.create(
        owner=tracked_user,
        device_id="pixel7pro",
        mqtt_user=tracked_user.username,
        last_seen=now,
    )
    Device.objects.create(
        owner=tracked_user,
        device_id="ipad",
        mqtt_user=tracked_user.username,
        last_seen=now - timedelta(seconds=1),
    )

    first_publish_entered = threading.Event()
    release_first_publish = threading.Event()
    allow_batch_second_publish = threading.Event()
    second_publish_entered = threading.Event()
    release_second_publish = threading.Event()
    first_mqtt_device_id: list[str] = []
    batch_error: list[BaseException] = []

    def blocked_publish(mqtt_device_id: str, owner: str = "") -> bool:
        del owner
        if not first_publish_entered.is_set():
            first_mqtt_device_id.append(mqtt_device_id)
            first_publish_entered.set()
            release_first_publish.wait()
            return True
        if not allow_batch_second_publish.is_set():
            return True
        second_publish_entered.set()
        release_second_publish.wait()
        return True

    def run_batch() -> None:
        try:
            request_all_devices_location(
                DomestiBotConfig.get_solo(),
                user_id=str(tracked_user.username),
                reason="stale_watchdog",
            )
        except BaseException as exc:
            batch_error.append(exc)

    mock_request_location = MagicMock(side_effect=blocked_publish)
    batch_thread = threading.Thread(target=run_batch)
    with patch("app.domesti_location_request.async_to_sync", return_value=mock_request_location):
        try:
            batch_thread.start()
            assert_that(first_publish_entered.wait(timeout=2.0), equal_to(True))
            assert_that(first_mqtt_device_id, has_length(1))
            other_device_id = "ipad" if first_mqtt_device_id[0].endswith("/pixel7pro") else "pixel7pro"
            request_single_device_location(
                DomestiBotConfig.get_solo(),
                user_id=str(tracked_user.username),
                device_id=other_device_id,
                reason="stale_watchdog",
            )
            other_mqtt_id = f"{tracked_user.username}/{other_device_id}"
            saved = DomestiBotConfig.get_solo()
            other_timestamp = cast(dict[str, str], saved.last_location_request_at_by_device)[other_mqtt_id]
            allow_batch_second_publish.set()
            release_first_publish.set()
            assert_that(second_publish_entered.wait(timeout=2.0), equal_to(True))
            refreshed = DomestiBotConfig.get_solo()
            last_by_device = cast(dict[str, str], refreshed.last_location_request_at_by_device)
            assert_that(last_by_device, has_key(other_mqtt_id))
            assert_that(last_by_device[other_mqtt_id], equal_to(other_timestamp))
        finally:
            allow_batch_second_publish.set()
            release_first_publish.set()
            release_second_publish.set()
            if batch_thread.ident is not None:
                batch_thread.join(timeout=2.0)

    assert_that(batch_thread.is_alive(), equal_to(False))
    assert_that(batch_error, equal_to([]))


@pytest.mark.django_db(transaction=True)
def test_locked_config_reserves_sqlite_writer_before_read(
    db: Any,
    tracked_user: User,
) -> None:
    if connection.vendor != "sqlite":
        pytest.skip("SQLite writer reservation applies only to SQLite")
    device = Device.objects.create(
        owner=tracked_user,
        device_id="pixel7pro",
        mqtt_user=tracked_user.username,
    )
    config = DomestiBotConfig.get_solo()
    entered = threading.Event()
    release = threading.Event()
    holder_error: list[BaseException] = []

    def hold_lock() -> None:
        try:
            with _locked_domesti_config(config):
                entered.set()
                release.wait()
        except BaseException as exc:
            holder_error.append(exc)
            entered.set()
        finally:
            connections.close_all()

    holder = threading.Thread(target=hold_lock)
    holder.start()
    try:
        assert_that(entered.wait(timeout=2.0), equal_to(True))
        assert_that(holder_error, equal_to([]))
        lock_error: OperationalError | None = None
        try:
            device.device_id = "pixel7pro-b"
            device.save(update_fields=["device_id"])
        except OperationalError as exc:
            lock_error = exc
        assert_that(lock_error, not_none())
        assert_that(str(lock_error).lower(), contains_string("locked"))
    finally:
        release.set()
        if holder.ident is not None:
            holder.join(timeout=2.0)

    assert_that(holder.is_alive(), equal_to(False))
    assert_that(holder_error, equal_to([]))


@pytest.mark.django_db(transaction=True)
def test_batch_retries_device_timestamp_after_sqlite_lock(
    db: Any,
    tracked_user: User,
) -> None:
    _pair_and_enable_remote_request()
    now = timezone.now()
    Device.objects.create(
        owner=tracked_user,
        device_id="pixel7pro",
        mqtt_user=tracked_user.username,
        last_seen=now,
    )
    Device.objects.create(
        owner=tracked_user,
        device_id="ipad",
        mqtt_user=tracked_user.username,
        last_seen=now - timedelta(seconds=1),
    )
    record_calls = {"count": 0}

    def flaky_record(
        config: DomestiBotConfig,
        *,
        mqtt_device_id: str,
        requested_at: Any,
    ) -> None:
        record_calls["count"] += 1
        if record_calls["count"] == 1:
            raise OperationalError("database is locked")
        record_device_location_request(
            config,
            mqtt_device_id=mqtt_device_id,
            requested_at=requested_at,
        )

    mock_request_location = MagicMock(return_value=True)
    with (
        patch("app.domesti_location_request.async_to_sync", return_value=mock_request_location),
        patch("app.domesti_location_request.record_device_location_request", side_effect=flaky_record),
    ):
        result = request_all_devices_location(
            DomestiBotConfig.get_solo(),
            user_id=str(tracked_user.username),
            reason="stale_watchdog",
        )

    assert_that(mock_request_location.call_count, equal_to(2))
    assert_that(record_calls["count"], equal_to(3))
    assert_that(result.device_ids, has_length(2))
    saved = cast(dict[str, str], DomestiBotConfig.get_solo().last_location_request_at_by_device)
    assert_that(saved, has_key(f"{tracked_user.username}/pixel7pro"))
    assert_that(saved, has_key(f"{tracked_user.username}/ipad"))
    user_saved = cast(dict[str, str], DomestiBotConfig.get_solo().last_location_request_at_by_user)
    assert_that(user_saved, has_key(str(tracked_user.username)))


@pytest.mark.django_db(transaction=True)
def test_batch_retries_timestamp_after_real_sqlite_contention(
    db: Any,
    tracked_user: User,
) -> None:
    if connection.vendor != "sqlite":
        pytest.skip("SQLite lock contention applies only to SQLite")
    _pair_and_enable_remote_request()
    now = timezone.now()
    Device.objects.create(
        owner=tracked_user,
        device_id="pixel7pro",
        mqtt_user=tracked_user.username,
        last_seen=now,
    )
    Device.objects.create(
        owner=tracked_user,
        device_id="ipad",
        mqtt_user=tracked_user.username,
        last_seen=now - timedelta(seconds=1),
    )
    config = DomestiBotConfig.get_solo()
    first_published = threading.Event()
    holder_entered = threading.Event()
    holder_released = threading.Event()
    release_holder = threading.Event()
    holder_error: list[BaseException] = []
    backoff_released = {"value": False}

    def hold_lock() -> None:
        try:
            if not first_published.wait(timeout=2.0):
                raise TimeoutError("first publish did not start")
            with _locked_domesti_config(config):
                holder_entered.set()
                release_holder.wait()
        except BaseException as exc:
            holder_error.append(exc)
            holder_entered.set()
        finally:
            holder_released.set()
            connections.close_all()

    def publish_after_holder(*_args: Any, **_kwargs: Any) -> bool:
        if not first_published.is_set():
            first_published.set()
            assert_that(holder_entered.wait(timeout=2.0), equal_to(True))
            assert_that(holder_error, equal_to([]))
        return True

    def release_holder_on_backoff(delay_s: float) -> None:
        del delay_s
        backoff_released["value"] = True
        release_holder.set()
        assert_that(holder_released.wait(timeout=2.0), equal_to(True))

    mock_request_location = MagicMock(side_effect=publish_after_holder)
    holder = threading.Thread(target=hold_lock)
    holder.start()
    try:
        with (
            patch("app.domesti_location_request.async_to_sync", return_value=mock_request_location),
            patch("app.domesti_location_request.time.sleep", side_effect=release_holder_on_backoff),
        ):
            result = request_all_devices_location(
                DomestiBotConfig.get_solo(),
                user_id=str(tracked_user.username),
                reason="stale_watchdog",
            )
    finally:
        release_holder.set()
        if holder.ident is not None:
            holder.join(timeout=2.0)

    assert_that(holder.is_alive(), equal_to(False))
    assert_that(holder_error, equal_to([]))
    assert_that(backoff_released["value"], equal_to(True))
    assert_that(mock_request_location.call_count, equal_to(2))
    assert_that(result.device_ids, has_length(2))
    saved = cast(dict[str, str], DomestiBotConfig.get_solo().last_location_request_at_by_device)
    assert_that(saved, has_key(f"{tracked_user.username}/pixel7pro"))
    assert_that(saved, has_key(f"{tracked_user.username}/ipad"))


@pytest.mark.django_db(transaction=True)
def test_batch_does_not_retry_non_lock_database_error(
    db: Any,
    tracked_user: User,
) -> None:
    _pair_and_enable_remote_request()
    now = timezone.now()
    Device.objects.create(
        owner=tracked_user,
        device_id="pixel7pro",
        mqtt_user=tracked_user.username,
        last_seen=now,
    )
    Device.objects.create(
        owner=tracked_user,
        device_id="ipad",
        mqtt_user=tracked_user.username,
        last_seen=now - timedelta(seconds=1),
    )

    def broken_record(
        config: DomestiBotConfig,
        *,
        mqtt_device_id: str,
        requested_at: Any,
    ) -> None:
        del config, mqtt_device_id, requested_at
        raise OperationalError("disk I/O error")

    mock_request_location = MagicMock(return_value=True)
    with (
        patch("app.domesti_location_request.async_to_sync", return_value=mock_request_location),
        patch("app.domesti_location_request.record_device_location_request", side_effect=broken_record),
    ):
        raised: OperationalError | None = None
        try:
            request_all_devices_location(
                DomestiBotConfig.get_solo(),
                user_id=str(tracked_user.username),
                reason="stale_watchdog",
            )
        except OperationalError as exc:
            raised = exc

    assert_that(raised, not_none())
    assert_that(str(raised), contains_string("disk I/O error"))
    assert_that(mock_request_location.call_count, equal_to(1))


@pytest.mark.django_db(transaction=True)
def test_locked_config_shortens_sqlite_busy_timeout(
    db: Any,
) -> None:
    if connection.vendor != "sqlite":
        pytest.skip("SQLite busy timeout applies only to SQLite")
    config = DomestiBotConfig.get_solo()
    previous_timeout_ms = _sqlite_busy_timeout_ms()
    with _locked_domesti_config(config):
        during_timeout_ms = _sqlite_busy_timeout_ms()
    restored_timeout_ms = _sqlite_busy_timeout_ms()

    assert_that(during_timeout_ms, equal_to(_SQLITE_LOCK_BUSY_TIMEOUT_MS))
    assert_that(restored_timeout_ms, equal_to(previous_timeout_ms))


@pytest.mark.django_db(transaction=True)
def test_batch_retries_reservation_after_sqlite_contention(
    db: Any,
    tracked_user: User,
) -> None:
    if connection.vendor != "sqlite":
        pytest.skip("SQLite lock contention applies only to SQLite")
    _pair_and_enable_remote_request()
    now = timezone.now()
    Device.objects.create(
        owner=tracked_user,
        device_id="pixel7pro",
        mqtt_user=tracked_user.username,
        last_seen=now,
    )
    Device.objects.create(
        owner=tracked_user,
        device_id="ipad",
        mqtt_user=tracked_user.username,
        last_seen=now - timedelta(seconds=1),
    )
    config = DomestiBotConfig.get_solo()
    holder_entered = threading.Event()
    holder_released = threading.Event()
    release_holder = threading.Event()
    holder_error: list[BaseException] = []
    lock_released_during_backoff = {"value": False}

    def hold_lock() -> None:
        try:
            with _locked_domesti_config(config):
                holder_entered.set()
                release_holder.wait()
        except BaseException as exc:
            holder_error.append(exc)
            holder_entered.set()
        finally:
            holder_released.set()
            connections.close_all()

    def release_holder_on_backoff(delay_s: float) -> None:
        del delay_s
        probe_done = threading.Event()

        def probe_lock() -> None:
            lock = domesti_location_request_lock()
            acquired = lock.acquire(blocking=False)
            lock_released_during_backoff["value"] = acquired
            if acquired:
                lock.release()
            probe_done.set()

        probe = threading.Thread(target=probe_lock)
        probe.start()
        assert_that(probe_done.wait(timeout=2.0), equal_to(True))
        probe.join(timeout=2.0)
        release_holder.set()
        assert_that(holder_released.wait(timeout=2.0), equal_to(True))

    holder = threading.Thread(target=hold_lock)
    holder.start()
    try:
        assert_that(holder_entered.wait(timeout=2.0), equal_to(True))
        assert_that(holder_error, equal_to([]))
        mock_request_location = MagicMock(return_value=True)
        with (
            patch("app.domesti_location_request.async_to_sync", return_value=mock_request_location),
            patch("app.domesti_location_request.time.sleep", side_effect=release_holder_on_backoff),
        ):
            result = request_all_devices_location(
                config,
                user_id=str(tracked_user.username),
                reason="stale_watchdog",
            )
    finally:
        release_holder.set()
        if holder.ident is not None:
            holder.join(timeout=2.0)

    assert_that(holder.is_alive(), equal_to(False))
    assert_that(holder_error, equal_to([]))
    assert_that(lock_released_during_backoff["value"], equal_to(True))
    assert_that(mock_request_location.call_count, equal_to(2))
    assert_that(result.device_ids, has_length(2))
    saved = cast(dict[str, str], DomestiBotConfig.get_solo().last_location_request_at_by_user)
    assert_that(saved, has_key(str(tracked_user.username)))


@pytest.mark.django_db(transaction=True)
def test_save_location_retries_while_config_writer_held(
    db: Any,
    tracked_user: User,
) -> None:
    if connection.vendor != "sqlite":
        pytest.skip("SQLite lock contention applies only to SQLite")
    Device.objects.create(
        owner=tracked_user,
        device_id="pixel7pro",
        mqtt_user=tracked_user.username,
    )
    config = DomestiBotConfig.get_solo()
    holder_entered = threading.Event()
    holder_released = threading.Event()
    release_holder = threading.Event()
    holder_error: list[BaseException] = []
    backoff_released = {"value": False}
    save_result: list[dict[str, Any] | None] = []
    save_error: list[BaseException] = []

    def hold_lock() -> None:
        try:
            with _locked_domesti_config(config):
                holder_entered.set()
                release_holder.wait()
        except BaseException as exc:
            holder_error.append(exc)
            holder_entered.set()
        finally:
            holder_released.set()
            connections.close_all()

    def release_holder_on_backoff(delay_s: float) -> None:
        del delay_s
        backoff_released["value"] = True
        release_holder.set()
        assert_that(holder_released.wait(timeout=2.0), equal_to(True))

    def save_location() -> None:
        try:
            save_result.append(
                save_location_to_db(
                    {
                        "device": "pixel7pro",
                        "latitude": 40.7128,
                        "longitude": -74.006,
                        "timestamp": timezone.now(),
                        "mqtt_user": tracked_user.username,
                    }
                )
            )
        except BaseException as exc:
            save_error.append(exc)
        finally:
            connections.close_all()

    holder = threading.Thread(target=hold_lock)
    holder.start()
    saver = threading.Thread(target=save_location)
    try:
        assert_that(holder_entered.wait(timeout=2.0), equal_to(True))
        assert_that(holder_error, equal_to([]))
        with patch("app.sqlite_lock_retry.time.sleep", side_effect=release_holder_on_backoff):
            saver.start()
            saver.join(timeout=2.0)
    finally:
        release_holder.set()
        if holder.ident is not None:
            holder.join(timeout=2.0)
        if saver.ident is not None:
            saver.join(timeout=2.0)

    assert_that(holder.is_alive(), equal_to(False))
    assert_that(saver.is_alive(), equal_to(False))
    assert_that(holder_error, equal_to([]))
    assert_that(save_error, equal_to([]))
    assert_that(backoff_released["value"], equal_to(True))
    assert_that(save_result, has_length(1))
    assert_that(save_result[0], not_none())
    assert_that(Location.objects.filter(device__device_id="pixel7pro").count(), equal_to(1))


@pytest.mark.django_db
def test_save_location_retry_rolls_back_insert_after_lock(
    db: Any,
    tracked_user: User,
) -> None:
    device = Device.objects.create(
        owner=tracked_user,
        device_id="pixel7pro",
        mqtt_user=tracked_user.username,
    )
    note_calls = {"count": 0}

    def fail_first_latest_update(location: Location) -> None:
        note_calls["count"] += 1
        if note_calls["count"] == 1:
            raise OperationalError("database table is locked")
        note_location_created(location)

    with (
        patch("app.location_latest.note_location_created", side_effect=fail_first_latest_update),
        patch("app.sqlite_lock_retry.time.sleep"),
    ):
        result = save_location_to_db(
            {
                "device": "pixel7pro",
                "latitude": 40.7128,
                "longitude": -74.006,
                "timestamp": timezone.now(),
                "mqtt_user": tracked_user.username,
            }
        )

    assert_that(result, not_none())
    assert_that(note_calls["count"], equal_to(2))
    assert_that(Location.objects.filter(device=device).count(), equal_to(1))


@pytest.mark.django_db
def test_save_location_retry_does_not_follow_replacement_device(
    db: Any,
    tracked_user: User,
) -> None:
    original = Device.objects.create(
        owner=tracked_user,
        device_id="pixel7pro",
        mqtt_user=tracked_user.username,
    )
    original_pk = original.pk
    other_user = User.objects.create_user(username="other-owner")
    update_calls = {"count": 0}
    real_update = QuerySet.update

    def fail_first_device_update(queryset: QuerySet[Any], **kwargs: Any) -> int:
        if queryset.model is Device and "last_location_at" in kwargs and update_calls["count"] == 0:
            update_calls["count"] = 1
            raise OperationalError("database table is locked")
        return real_update(queryset, **kwargs)

    def replace_device_on_backoff(delay_s: float) -> None:
        del delay_s
        Device.objects.filter(pk=original_pk).delete()
        Device.objects.create(
            owner=other_user,
            device_id="pixel7pro",
            mqtt_user=other_user.username,
        )

    with (
        patch.object(QuerySet, "update", fail_first_device_update),
        patch("app.sqlite_lock_retry.time.sleep", side_effect=replace_device_on_backoff),
    ):
        result = save_location_to_db(
            {
                "device": "pixel7pro",
                "latitude": 40.7128,
                "longitude": -74.006,
                "timestamp": timezone.now(),
                "mqtt_user": tracked_user.username,
            }
        )

    replacement = Device.objects.get(owner=other_user, device_id="pixel7pro")
    assert_that(result, equal_to(None))
    assert_that(update_calls["count"], equal_to(1))
    assert_that(Device.objects.filter(pk=original_pk).count(), equal_to(0))
    assert_that(Location.objects.filter(device=replacement).count(), equal_to(0))
    assert_that(Location.objects.count(), equal_to(0))


@pytest.mark.django_db
def test_save_location_retry_recreates_device_after_rolled_back_create(
    db: Any,
    tracked_user: User,
) -> None:
    update_calls = {"count": 0}
    real_update = QuerySet.update

    def fail_first_device_update(queryset: QuerySet[Any], **kwargs: Any) -> int:
        if queryset.model is Device and "last_location_at" in kwargs and update_calls["count"] == 0:
            update_calls["count"] = 1
            raise OperationalError("database table is locked")
        return real_update(queryset, **kwargs)

    with (
        patch.object(QuerySet, "update", fail_first_device_update),
        patch("app.sqlite_lock_retry.time.sleep"),
    ):
        result = save_location_to_db(
            {
                "device": "pixel7pro",
                "latitude": 40.7128,
                "longitude": -74.006,
                "timestamp": timezone.now(),
                "mqtt_user": tracked_user.username,
            }
        )

    device = Device.objects.get(device_id="pixel7pro")
    assert_that(result, not_none())
    assert_that(update_calls["count"], equal_to(1))
    assert_that(device.owner_id, equal_to(tracked_user.pk))
    assert_that(Location.objects.filter(device=device).count(), equal_to(1))


@pytest.mark.django_db
def test_save_location_retry_rejects_deleted_existing_device(
    db: Any,
    tracked_user: User,
) -> None:
    device = Device.objects.create(
        owner=tracked_user,
        device_id="pixel7pro",
        mqtt_user=tracked_user.username,
    )
    device_pk = device.pk
    update_calls = {"count": 0}
    real_update = QuerySet.update

    def fail_first_device_update(queryset: QuerySet[Any], **kwargs: Any) -> int:
        if queryset.model is Device and "last_location_at" in kwargs and update_calls["count"] == 0:
            update_calls["count"] = 1
            raise OperationalError("database table is locked")
        return real_update(queryset, **kwargs)

    def delete_device_on_backoff(delay_s: float) -> None:
        del delay_s
        Device.objects.filter(pk=device_pk).delete()

    with (
        patch.object(QuerySet, "update", fail_first_device_update),
        patch("app.sqlite_lock_retry.time.sleep", side_effect=delete_device_on_backoff),
    ):
        result = save_location_to_db(
            {
                "device": "pixel7pro",
                "latitude": 40.7128,
                "longitude": -74.006,
                "timestamp": timezone.now(),
                "mqtt_user": tracked_user.username,
            }
        )

    assert_that(result, equal_to(None))
    assert_that(Device.objects.filter(device_id="pixel7pro").count(), equal_to(0))
    assert_that(Location.objects.count(), equal_to(0))


@pytest.mark.django_db
def test_save_location_retry_rejects_owner_assigned_during_backoff(
    db: Any,
    tracked_user: User,
) -> None:
    device = Device.objects.create(
        device_id="pixel7pro",
        mqtt_user="",
    )
    other_user = User.objects.create_user(username="other-owner")
    update_calls = {"count": 0}
    real_update = QuerySet.update

    def fail_first_device_update(queryset: QuerySet[Any], **kwargs: Any) -> int:
        if queryset.model is Device and "last_location_at" in kwargs and update_calls["count"] == 0:
            update_calls["count"] = 1
            raise OperationalError("database table is locked")
        return real_update(queryset, **kwargs)

    def assign_other_owner_on_backoff(delay_s: float) -> None:
        del delay_s
        Device.objects.filter(pk=device.pk).update(owner=other_user)

    with (
        patch.object(QuerySet, "update", fail_first_device_update),
        patch("app.sqlite_lock_retry.time.sleep", side_effect=assign_other_owner_on_backoff),
    ):
        result = save_location_to_db(
            {
                "device": "pixel7pro",
                "latitude": 40.7128,
                "longitude": -74.006,
                "timestamp": timezone.now(),
                "mqtt_user": tracked_user.username,
            }
        )

    device.refresh_from_db()
    assert_that(result, equal_to(None))
    assert_that(device.owner_id, equal_to(other_user.pk))
    assert_that(Location.objects.filter(device=device).count(), equal_to(0))


@pytest.mark.django_db
def test_save_location_retry_rejects_replacement_after_rolled_back_create(
    db: Any,
    tracked_user: User,
) -> None:
    other_user = User.objects.create_user(username="other-owner")
    update_calls = {"count": 0}
    real_update = QuerySet.update

    def fail_first_device_update(queryset: QuerySet[Any], **kwargs: Any) -> int:
        if queryset.model is Device and "last_location_at" in kwargs and update_calls["count"] == 0:
            update_calls["count"] = 1
            raise OperationalError("database table is locked")
        return real_update(queryset, **kwargs)

    def create_other_owner_device_on_backoff(delay_s: float) -> None:
        del delay_s
        Device.objects.create(
            owner=other_user,
            device_id="pixel7pro",
            mqtt_user=other_user.username,
        )

    with (
        patch.object(QuerySet, "update", fail_first_device_update),
        patch("app.sqlite_lock_retry.time.sleep", side_effect=create_other_owner_device_on_backoff),
    ):
        result = save_location_to_db(
            {
                "device": "pixel7pro",
                "latitude": 40.7128,
                "longitude": -74.006,
                "timestamp": timezone.now(),
                "mqtt_user": tracked_user.username,
            }
        )

    replacement = Device.objects.get(device_id="pixel7pro")
    assert_that(result, equal_to(None))
    assert_that(replacement.owner_id, equal_to(other_user.pk))
    assert_that(Location.objects.count(), equal_to(0))


@pytest.mark.django_db(transaction=True)
def test_batch_continues_when_device_timestamp_lock_retries_exhaust(
    db: Any,
    tracked_user: User,
) -> None:
    _pair_and_enable_remote_request()
    now = timezone.now()
    Device.objects.create(
        owner=tracked_user,
        device_id="pixel7pro",
        mqtt_user=tracked_user.username,
        last_seen=now,
    )
    Device.objects.create(
        owner=tracked_user,
        device_id="ipad",
        mqtt_user=tracked_user.username,
        last_seen=now - timedelta(seconds=1),
    )

    def locked_timestamp(
        config: DomestiBotConfig,
        *,
        mqtt_device_id: str,
    ) -> None:
        del config, mqtt_device_id
        raise OperationalError("database is locked")

    mock_request_location = MagicMock(return_value=True)
    with (
        patch("app.domesti_location_request.async_to_sync", return_value=mock_request_location),
        patch(
            "app.domesti_location_request._record_published_device_timestamp",
            side_effect=locked_timestamp,
        ),
    ):
        result = request_all_devices_location(
            DomestiBotConfig.get_solo(),
            user_id=str(tracked_user.username),
            reason="stale_watchdog",
        )

    assert_that(mock_request_location.call_count, equal_to(2))
    assert_that(result.device_ids, has_length(2))
    saved = cast(dict[str, str], DomestiBotConfig.get_solo().last_location_request_at_by_user)
    assert_that(saved, has_key(str(tracked_user.username)))


@pytest.mark.django_db(transaction=True)
def test_missing_batch_timestamp_blocks_single_device_republish(
    db: Any,
    tracked_user: User,
) -> None:
    _pair_and_enable_remote_request()
    now = timezone.now()
    Device.objects.create(
        owner=tracked_user,
        device_id="pixel7pro",
        mqtt_user=tracked_user.username,
        last_seen=now,
    )
    config = DomestiBotConfig.get_solo()
    config.location_request_device_cooldown_seconds = 30
    config.save(update_fields=["location_request_device_cooldown_seconds", "updated_at"])

    def locked_timestamp(
        config: DomestiBotConfig,
        *,
        mqtt_device_id: str,
    ) -> None:
        del config, mqtt_device_id
        raise OperationalError("database is locked")

    mock_request_location = MagicMock(return_value=True)
    with (
        patch("app.domesti_location_request.async_to_sync", return_value=mock_request_location),
        patch(
            "app.domesti_location_request._record_published_device_timestamp",
            side_effect=locked_timestamp,
        ),
    ):
        request_all_devices_location(
            DomestiBotConfig.get_solo(),
            user_id=str(tracked_user.username),
            reason="stale_watchdog",
        )
        raised: LocationRequestError | None = None
        try:
            request_single_device_location(
                DomestiBotConfig.get_solo(),
                user_id=str(tracked_user.username),
                device_id="pixel7pro",
                reason="stale_watchdog",
            )
        except LocationRequestError as exc:
            raised = exc

    assert_that(mock_request_location.call_count, equal_to(1))
    assert_that(raised, not_none())
    assert_that(raised.status_code if raised is not None else None, equal_to(status.HTTP_409_CONFLICT))


@pytest.mark.django_db(transaction=True)
def test_batch_keeps_user_reservation_when_timestamp_exhausts_and_publish_fails(
    db: Any,
    tracked_user: User,
) -> None:
    _pair_and_enable_remote_request()
    now = timezone.now()
    Device.objects.create(
        owner=tracked_user,
        device_id="pixel7pro",
        mqtt_user=tracked_user.username,
        last_seen=now,
    )
    Device.objects.create(
        owner=tracked_user,
        device_id="ipad",
        mqtt_user=tracked_user.username,
        last_seen=now - timedelta(seconds=1),
    )
    publish_calls = {"count": 0}

    def publish_then_fail(*_args: Any, **_kwargs: Any) -> bool:
        publish_calls["count"] += 1
        return publish_calls["count"] == 1

    def locked_timestamp(
        config: DomestiBotConfig,
        *,
        mqtt_device_id: str,
    ) -> None:
        del config, mqtt_device_id
        raise OperationalError("database is locked")

    mock_request_location = MagicMock(side_effect=publish_then_fail)
    with (
        patch("app.domesti_location_request.async_to_sync", return_value=mock_request_location),
        patch(
            "app.domesti_location_request._record_published_device_timestamp",
            side_effect=locked_timestamp,
        ),
    ):
        raised: LocationRequestError | None = None
        try:
            request_all_devices_location(
                DomestiBotConfig.get_solo(),
                user_id=str(tracked_user.username),
                reason="stale_watchdog",
            )
        except LocationRequestError as exc:
            raised = exc

    saved = cast(dict[str, str], DomestiBotConfig.get_solo().last_location_request_at_by_user)
    assert_that(raised, not_none())
    assert_that(publish_calls["count"], equal_to(2))
    assert_that(saved, has_key(str(tracked_user.username)))


@pytest.mark.django_db
def test_save_location_retry_rejects_same_owner_replacement(
    db: Any,
    tracked_user: User,
) -> None:
    original = Device.objects.create(
        owner=tracked_user,
        device_id="pixel7pro",
        mqtt_user=tracked_user.username,
    )
    original_pk = original.pk
    update_calls = {"count": 0}
    real_update = QuerySet.update

    def fail_first_device_update(queryset: QuerySet[Any], **kwargs: Any) -> int:
        if queryset.model is Device and "last_location_at" in kwargs and update_calls["count"] == 0:
            update_calls["count"] = 1
            raise OperationalError("database table is locked")
        return real_update(queryset, **kwargs)

    def replace_device_on_backoff(delay_s: float) -> None:
        del delay_s
        Device.objects.filter(pk=original_pk).delete()
        Device.objects.create(
            owner=tracked_user,
            device_id="pixel7pro",
            mqtt_user=tracked_user.username,
        )

    with (
        patch.object(QuerySet, "update", fail_first_device_update),
        patch("app.sqlite_lock_retry.time.sleep", side_effect=replace_device_on_backoff),
    ):
        result = save_location_to_db(
            {
                "device": "pixel7pro",
                "latitude": 40.7128,
                "longitude": -74.006,
                "timestamp": timezone.now(),
                "mqtt_user": tracked_user.username,
            }
        )

    replacement = Device.objects.get(owner=tracked_user, device_id="pixel7pro")
    assert_that(result, equal_to(None))
    assert_that(replacement.pk == original_pk, equal_to(False))
    assert_that(Location.objects.count(), equal_to(0))


@pytest.mark.django_db
def test_save_location_retry_rejects_unowned_replacement(
    db: Any,
) -> None:
    original = Device.objects.create(device_id="pixel7pro", mqtt_user="")
    original_pk = original.pk
    update_calls = {"count": 0}
    real_update = QuerySet.update

    def fail_first_device_update(queryset: QuerySet[Any], **kwargs: Any) -> int:
        if queryset.model is Device and "last_location_at" in kwargs and update_calls["count"] == 0:
            update_calls["count"] = 1
            raise OperationalError("database table is locked")
        return real_update(queryset, **kwargs)

    def replace_device_on_backoff(delay_s: float) -> None:
        del delay_s
        Device.objects.filter(pk=original_pk).delete()
        Device.objects.create(device_id="pixel7pro", mqtt_user="")

    with (
        patch.object(QuerySet, "update", fail_first_device_update),
        patch("app.sqlite_lock_retry.time.sleep", side_effect=replace_device_on_backoff),
    ):
        result = save_location_to_db(
            {
                "device": "pixel7pro",
                "latitude": 40.7128,
                "longitude": -74.006,
                "timestamp": timezone.now(),
                "mqtt_user": "",
            }
        )

    assert_that(result, equal_to(None))
    assert_that(Device.objects.filter(device_id="pixel7pro").count(), equal_to(1))
    assert_that(Location.objects.count(), equal_to(0))


@pytest.mark.django_db
def test_save_location_retry_ignores_reused_device_primary_key(
    db: Any,
    tracked_user: User,
) -> None:
    if connection.vendor != "sqlite":
        pytest.skip("SQLite primary-key reuse applies only to SQLite")
    update_calls = {"count": 0}
    created_pks: list[int] = []
    reused_pks: list[int] = []
    real_update = QuerySet.update

    def fail_first_device_update(queryset: QuerySet[Any], **kwargs: Any) -> int:
        if queryset.model is Device and "last_location_at" in kwargs and update_calls["count"] == 0:
            update_calls["count"] = 1
            created_pks.extend(queryset.values_list("pk", flat=True))
            raise OperationalError("database table is locked")
        return real_update(queryset, **kwargs)

    def reuse_primary_key_on_backoff(delay_s: float) -> None:
        del delay_s
        other = Device.objects.create(device_id="ipad", mqtt_user="")
        reused_pks.append(other.pk)

    with (
        patch.object(QuerySet, "update", fail_first_device_update),
        patch("app.sqlite_lock_retry.time.sleep", side_effect=reuse_primary_key_on_backoff),
    ):
        result = save_location_to_db(
            {
                "device": "pixel7pro",
                "latitude": 40.7128,
                "longitude": -74.006,
                "timestamp": timezone.now(),
                "mqtt_user": tracked_user.username,
            }
        )

    pixel = Device.objects.get(device_id="pixel7pro")
    ipad = Device.objects.get(device_id="ipad")
    assert_that(result, not_none())
    assert_that(created_pks, has_length(1))
    assert_that(reused_pks, equal_to(created_pks))
    assert_that(ipad.pk, equal_to(created_pks[0]))
    assert_that(pixel.pk == ipad.pk, equal_to(False))
    assert_that(Location.objects.filter(device=ipad).count(), equal_to(0))
    assert_that(Location.objects.filter(device=pixel).count(), equal_to(1))


@pytest.mark.django_db(transaction=True)
def test_request_location_waits_while_location_save_holds_device_write(
    api_client: APIClient,
    db: Any,
    tracked_user: User,
) -> None:
    if connection.vendor != "sqlite":
        pytest.skip("SQLite lock contention applies only to SQLite")
    _pair_and_enable_remote_request()
    Device.objects.create(
        owner=tracked_user,
        device_id="pixel7pro",
        mqtt_user=tracked_user.username,
        last_seen=timezone.now(),
    )
    entered = threading.Event()
    release = threading.Event()
    save_result: list[dict[str, Any] | None] = []
    save_error: list[BaseException] = []
    post_blocked_on_lock = threading.Event()
    post_finished = threading.Event()
    post_outcome = threading.Event()
    post_status: list[int] = []
    post_error: list[BaseException] = []
    request_lock = domesti_location_request_lock()

    class _ObservedRequestLock:
        def __enter__(self) -> None:
            if request_lock.acquire(blocking=False):
                return
            post_blocked_on_lock.set()
            post_outcome.set()
            request_lock.acquire()

        def __exit__(self, *_args: object) -> None:
            request_lock.release()

    def hold_latest_location(location: Location) -> None:
        entered.set()
        release.wait()
        note_location_created(location)

    def save_location() -> None:
        try:
            save_result.append(
                save_location_to_db(
                    {
                        "device": "pixel7pro",
                        "latitude": 40.7128,
                        "longitude": -74.006,
                        "timestamp": timezone.now(),
                        "mqtt_user": tracked_user.username,
                    }
                )
            )
        except BaseException as exc:
            save_error.append(exc)
        finally:
            connections.close_all()

    def post_request() -> None:
        try:
            response = APIClient().post(
                ALL_DEVICES_URL.format(user_id=tracked_user.username),
                _request_body(reason="stale_watchdog"),
                format="json",
                headers=_auth_headers(),
            )
            post_status.append(response.status_code)
        except BaseException as exc:
            post_error.append(exc)
        finally:
            post_finished.set()
            post_outcome.set()

    saver = threading.Thread(target=save_location)
    poster = threading.Thread(target=post_request)
    try:
        with (
            patch("app.location_latest.note_location_created", side_effect=hold_latest_location),
            patch("app.domesti_location_request.async_to_sync", return_value=MagicMock(return_value=True)),
            patch(
                "app.domesti_bot_api.domesti_location_request_lock",
                return_value=_ObservedRequestLock(),
            ),
        ):
            saver.start()
            assert_that(entered.wait(timeout=2.0), equal_to(True))
            poster.start()
            assert_that(post_outcome.wait(timeout=2.0), equal_to(True))
            assert_that(post_blocked_on_lock.is_set(), equal_to(True))
            assert_that(post_finished.is_set(), equal_to(False))
            release.set()
            poster.join(timeout=2.0)
            saver.join(timeout=2.0)
    finally:
        release.set()
        if saver.ident is not None:
            saver.join(timeout=2.0)
        if poster.ident is not None:
            poster.join(timeout=2.0)

    assert_that(saver.is_alive(), equal_to(False))
    assert_that(poster.is_alive(), equal_to(False))
    assert_that(save_error, equal_to([]))
    assert_that(post_error, equal_to([]))
    assert_that(save_result, has_length(1))
    assert_that(save_result[0], not_none())
    assert_that(post_status, equal_to([status.HTTP_202_ACCEPTED]))


def _hold_config_writer(
    config: DomestiBotConfig,
    holder_entered: threading.Event,
    release_holder: threading.Event,
    holder_released: threading.Event,
    holder_error: list[BaseException],
) -> None:
    try:
        with _locked_domesti_config(config):
            holder_entered.set()
            release_holder.wait()
    except BaseException as exc:
        holder_error.append(exc)
        holder_entered.set()
    finally:
        holder_released.set()
        connections.close_all()


def _release_holder_on_backoff(
    release_holder: threading.Event,
    holder_released: threading.Event,
    backoff_released: dict[str, bool],
) -> None:
    backoff_released["value"] = True
    release_holder.set()
    assert_that(holder_released.wait(timeout=2.0), equal_to(True))


@pytest.mark.django_db(transaction=True)
def test_lwt_save_retries_after_config_writer_lock(db: Any, tracked_user: User) -> None:
    if connection.vendor != "sqlite":
        pytest.skip("SQLite lock contention applies only to SQLite")
    device = Device.objects.create(
        owner=tracked_user,
        device_id="pixel7pro",
        mqtt_user=tracked_user.username,
        is_online=True,
        last_seen=timezone.now(),
    )
    config = DomestiBotConfig.get_solo()
    holder_entered = threading.Event()
    release_holder = threading.Event()
    holder_released = threading.Event()
    holder_error: list[BaseException] = []
    backoff_released = {"value": False}
    holder = threading.Thread(
        target=_hold_config_writer,
        args=(config, holder_entered, release_holder, holder_released, holder_error),
    )
    holder.start()
    try:
        assert_that(holder_entered.wait(timeout=2.0), equal_to(True))
        assert_that(holder_error, equal_to([]))
        with patch(
            "app.sqlite_lock_retry.time.sleep",
            side_effect=lambda _delay: _release_holder_on_backoff(release_holder, holder_released, backoff_released),
        ):
            result = save_lwt_to_db(
                {
                    "device": "pixel7pro",
                    "event": "offline",
                    "connected_at": None,
                    "disconnected_at": timezone.now(),
                }
            )
    finally:
        release_holder.set()
        if holder.ident is not None:
            holder.join(timeout=2.0)

    device.refresh_from_db()
    assert_that(holder.is_alive(), equal_to(False))
    assert_that(holder_error, equal_to([]))
    assert_that(backoff_released["value"], equal_to(True))
    assert_that(result, not_none())
    assert_that(device.is_online, equal_to(False))
    assert_that(OwnTracksMessage.objects.filter(device=device, message_type="lwt").count(), equal_to(1))


@pytest.mark.django_db(transaction=True)
def test_transition_save_retries_after_config_writer_lock(db: Any, tracked_user: User) -> None:
    if connection.vendor != "sqlite":
        pytest.skip("SQLite lock contention applies only to SQLite")
    device = Device.objects.create(
        owner=tracked_user,
        device_id="pixel7pro",
        mqtt_user=tracked_user.username,
        last_seen=timezone.now(),
    )
    waypoint = Waypoint.objects.create(
        user=tracked_user,
        label="Home",
        latitude="40.7128",
        longitude="-74.0060",
        radius=100,
        rid="rid-home",
    )
    TransitionAction.objects.create(
        user=tracked_user,
        waypoint=waypoint,
        event="enter",
        email_address="alerts@example.com",
    )
    config = DomestiBotConfig.get_solo()
    holder_entered = threading.Event()
    release_holder = threading.Event()
    holder_released = threading.Event()
    holder_error: list[BaseException] = []
    backoff_released = {"value": False}
    holder = threading.Thread(
        target=_hold_config_writer,
        args=(config, holder_entered, release_holder, holder_released, holder_error),
    )
    holder.start()
    try:
        assert_that(holder_entered.wait(timeout=2.0), equal_to(True))
        assert_that(holder_error, equal_to([]))
        with (
            patch(
                "app.sqlite_lock_retry.time.sleep",
                side_effect=lambda _delay: _release_holder_on_backoff(
                    release_holder,
                    holder_released,
                    backoff_released,
                ),
            ),
            patch("app.mqtt.plugin.send_transition_email") as mock_send,
        ):
            result = save_transition_to_db(
                {
                    "device": "pixel7pro",
                    "event": "enter",
                    "region_id": "rid-home",
                    "description": "Home",
                    "timestamp": timezone.now(),
                    "latitude": 40.7128,
                    "longitude": -74.006,
                    "accuracy": 10,
                }
            )
    finally:
        release_holder.set()
        if holder.ident is not None:
            holder.join(timeout=2.0)

    assert_that(holder.is_alive(), equal_to(False))
    assert_that(holder_error, equal_to([]))
    assert_that(backoff_released["value"], equal_to(True))
    assert_that(result, not_none())
    assert_that(Transition.objects.filter(device=device).count(), equal_to(1))
    assert_that(mock_send.call_count, equal_to(1))


@pytest.mark.django_db(transaction=True)
def test_waypoint_save_retries_after_config_writer_lock(db: Any, tracked_user: User) -> None:
    if connection.vendor != "sqlite":
        pytest.skip("SQLite lock contention applies only to SQLite")
    Device.objects.create(
        owner=tracked_user,
        device_id="pixel7pro",
        mqtt_user=tracked_user.username,
        last_seen=timezone.now(),
    )
    config = DomestiBotConfig.get_solo()
    holder_entered = threading.Event()
    release_holder = threading.Event()
    holder_released = threading.Event()
    holder_error: list[BaseException] = []
    backoff_released = {"value": False}
    holder = threading.Thread(
        target=_hold_config_writer,
        args=(config, holder_entered, release_holder, holder_released, holder_error),
    )
    holder.start()
    try:
        assert_that(holder_entered.wait(timeout=2.0), equal_to(True))
        assert_that(holder_error, equal_to([]))
        with patch(
            "app.sqlite_lock_retry.time.sleep",
            side_effect=lambda _delay: _release_holder_on_backoff(release_holder, holder_released, backoff_released),
        ):
            created = save_waypoints_to_db(
                {
                    "device": "pixel7pro",
                    "waypoints": [{"desc": "Home", "lat": 40.7128, "lon": -74.006, "rad": 100}],
                }
            )
    finally:
        release_holder.set()
        if holder.ident is not None:
            holder.join(timeout=2.0)

    assert_that(holder.is_alive(), equal_to(False))
    assert_that(holder_error, equal_to([]))
    assert_that(backoff_released["value"], equal_to(True))
    assert_that(created, equal_to(1))
    assert_that(Waypoint.objects.filter(user=tracked_user, label="Home").count(), equal_to(1))


@pytest.mark.django_db(transaction=True)
def test_live_relay_retries_config_read_after_writer_lock(db: Any, tracked_user: User) -> None:
    if connection.vendor != "sqlite":
        pytest.skip("SQLite lock contention applies only to SQLite")
    _pair_and_enable_remote_request()
    paired = DomestiBotConfig.get_solo()
    paired.location_updates_enabled = True
    paired.save(update_fields=["location_updates_enabled", "updated_at"])
    device = Device.objects.create(
        owner=tracked_user,
        device_id="pixel7pro",
        mqtt_user=tracked_user.username,
        last_seen=timezone.now(),
    )
    location = Location.objects.create(
        device=device,
        latitude="40.712800",
        longitude="-74.006000",
        timestamp=timezone.now(),
        accuracy=12,
        received_via="mqtt",
    )
    location = Location.objects.select_related("device", "device__owner").get(pk=location.pk)
    config = DomestiBotConfig.get_solo()
    holder_entered = threading.Event()
    release_holder = threading.Event()
    holder_released = threading.Event()
    holder_error: list[BaseException] = []
    backoff_released = {"value": False}
    holder = threading.Thread(
        target=_hold_config_writer,
        args=(config, holder_entered, release_holder, holder_released, holder_error),
    )
    holder.start()
    try:
        assert_that(holder_entered.wait(timeout=2.0), equal_to(True))
        assert_that(holder_error, equal_to([]))
        with (
            patch(
                "app.sqlite_lock_retry.time.sleep",
                side_effect=lambda _delay: _release_holder_on_backoff(
                    release_holder,
                    holder_released,
                    backoff_released,
                ),
            ),
            patch(
                "app.domesti_relay.send_location_webhook",
                return_value={"success": True},
            ) as mock_send,
        ):
            relay_location_to_domesti_bot(location)
    finally:
        release_holder.set()
        if holder.ident is not None:
            holder.join(timeout=2.0)

    assert_that(holder.is_alive(), equal_to(False))
    assert_that(holder_error, equal_to([]))
    assert_that(backoff_released["value"], equal_to(True))
    assert_that(mock_send.call_count, equal_to(1))
    saved = cast(dict[str, str], DomestiBotConfig.get_solo().last_relayed_location_by_user)
    assert_that(saved, has_key(str(tracked_user.username)))


@pytest.mark.django_db
def test_lwt_save_does_not_retry_non_lock_database_error(db: Any, tracked_user: User) -> None:
    Device.objects.create(
        owner=tracked_user,
        device_id="pixel7pro",
        mqtt_user=tracked_user.username,
        is_online=True,
        last_seen=timezone.now(),
    )
    with (
        patch.object(Device.objects, "filter", side_effect=OperationalError("disk I/O error")),
        patch("app.sqlite_lock_retry.time.sleep") as mock_sleep,
    ):
        result = save_lwt_to_db(
            {
                "device": "pixel7pro",
                "event": "offline",
                "connected_at": None,
                "disconnected_at": timezone.now(),
            }
        )

    assert_that(result, equal_to(None))
    assert_that(mock_sleep.call_count, equal_to(0))


@pytest.mark.django_db(transaction=True)
def test_http_location_post_retries_while_config_writer_held(db: Any) -> None:
    if connection.vendor != "sqlite":
        pytest.skip("SQLite lock contention applies only to SQLite")
    config = DomestiBotConfig.get_solo()
    holder_entered = threading.Event()
    release_holder = threading.Event()
    holder_released = threading.Event()
    holder_error: list[BaseException] = []
    backoff_released = {"value": False}
    holder = threading.Thread(
        target=_hold_config_writer,
        args=(config, holder_entered, release_holder, holder_released, holder_error),
    )
    holder.start()
    try:
        assert_that(holder_entered.wait(timeout=2.0), equal_to(True))
        assert_that(holder_error, equal_to([]))
        with patch(
            "app.sqlite_lock_retry.time.sleep",
            side_effect=lambda _delay: _release_holder_on_backoff(release_holder, holder_released, backoff_released),
        ):
            response = APIClient().post(
                "/api/locations/",
                {
                    "_type": "location",
                    "tid": "pixel7pro",
                    "lat": 40.7128,
                    "lon": -74.006,
                    "tst": int(timezone.now().timestamp()),
                    "acc": 12,
                },
                format="json",
            )
    finally:
        release_holder.set()
        if holder.ident is not None:
            holder.join(timeout=2.0)

    assert_that(holder.is_alive(), equal_to(False))
    assert_that(holder_error, equal_to([]))
    assert_that(backoff_released["value"], equal_to(True))
    assert_that(response.status_code, equal_to(status.HTTP_200_OK))
    assert_that(Device.objects.filter(device_id="pixel7pro").count(), equal_to(1))
    assert_that(Location.objects.filter(device__device_id="pixel7pro").count(), equal_to(1))


@pytest.mark.django_db(transaction=True)
def test_http_non_location_post_retries_while_config_writer_held(db: Any) -> None:
    if connection.vendor != "sqlite":
        pytest.skip("SQLite lock contention applies only to SQLite")
    config = DomestiBotConfig.get_solo()
    holder_entered = threading.Event()
    release_holder = threading.Event()
    holder_released = threading.Event()
    holder_error: list[BaseException] = []
    backoff_released = {"value": False}
    holder = threading.Thread(
        target=_hold_config_writer,
        args=(config, holder_entered, release_holder, holder_released, holder_error),
    )
    holder.start()
    try:
        assert_that(holder_entered.wait(timeout=2.0), equal_to(True))
        assert_that(holder_error, equal_to([]))
        with patch(
            "app.sqlite_lock_retry.time.sleep",
            side_effect=lambda _delay: _release_holder_on_backoff(release_holder, holder_released, backoff_released),
        ):
            response = APIClient().post(
                "/api/locations/",
                {"_type": "lwt", "tid": "pixel7pro", "event": "disconnect"},
                format="json",
            )
    finally:
        release_holder.set()
        if holder.ident is not None:
            holder.join(timeout=2.0)

    assert_that(holder.is_alive(), equal_to(False))
    assert_that(holder_error, equal_to([]))
    assert_that(backoff_released["value"], equal_to(True))
    assert_that(response.status_code, equal_to(status.HTTP_200_OK))
    assert_that(Device.objects.filter(device_id="pixel7pro").count(), equal_to(1))
    assert_that(OwnTracksMessage.objects.filter(message_type="lwt").count(), equal_to(1))


def test_location_request_lock_imports_without_cycle() -> None:
    script = """
import sys
sys.argv = ["manage.py", "check"]
import django
django.setup()

def drop_app_modules() -> None:
    for name in list(sys.modules):
        if name == "app" or name.startswith("app."):
            del sys.modules[name]

for importer in ("app.apps", "app.domesti_location_request", "app.mqtt.plugin"):
    drop_app_modules()
    __import__(importer)
print("imports-ok")
"""
    completed = subprocess.run(
        [sys.executable, "-c", script],
        check=False,
        capture_output=True,
        text=True,
        env={
            **{key: value for key, value in os.environ.items() if key != "PYTEST_XDIST_WORKER"},
            "DJANGO_SETTINGS_MODULE": "config.settings",
        },
    )
    assert_that(completed.returncode, equal_to(0))
    assert_that(completed.stdout, contains_string("imports-ok"))


def _other_thread_can_take_request_lock() -> bool:
    request_lock = domesti_location_request_lock()
    acquired = {"value": False}

    def try_lock() -> None:
        got = request_lock.acquire(blocking=False)
        acquired["value"] = got
        if got:
            request_lock.release()

    worker = threading.Thread(target=try_lock)
    worker.start()
    worker.join(timeout=2.0)
    return acquired["value"]


def test_sqlite_request_lock_is_skipped_when_database_is_not_sqlite() -> None:
    with (
        patch("app.domesti_location_request_lock.connection.vendor", "postgresql"),
        sqlite_domesti_location_request_lock(),
    ):
        assert_that(_other_thread_can_take_request_lock(), equal_to(True))


def test_sqlite_request_lock_is_taken_on_sqlite() -> None:
    if connection.vendor != "sqlite":
        pytest.skip("SQLite request lock applies only to SQLite")
    with sqlite_domesti_location_request_lock():
        assert_that(_other_thread_can_take_request_lock(), equal_to(False))


@pytest.mark.django_db
def test_lwt_retry_rejects_replacement_device(db: Any, tracked_user: User) -> None:
    original = Device.objects.create(
        owner=tracked_user,
        device_id="pixel7pro",
        mqtt_user=tracked_user.username,
        is_online=True,
        last_seen=timezone.now(),
    )
    original_pk = original.pk
    other_user = User.objects.create_user(username="other-owner")
    update_calls = {"count": 0}
    real_update = QuerySet.update

    def fail_first_device_update(queryset: QuerySet[Any], **kwargs: Any) -> int:
        if queryset.model is Device and kwargs.get("is_online") is False and update_calls["count"] == 0:
            update_calls["count"] = 1
            raise OperationalError("database table is locked")
        return real_update(queryset, **kwargs)

    def replace_device_on_backoff(delay_s: float) -> None:
        del delay_s
        Device.objects.filter(pk=original_pk).delete()
        Device.objects.create(
            owner=other_user,
            device_id="pixel7pro",
            mqtt_user=other_user.username,
            is_online=True,
            last_seen=timezone.now(),
        )

    with (
        patch.object(QuerySet, "update", fail_first_device_update),
        patch("app.sqlite_lock_retry.time.sleep", side_effect=replace_device_on_backoff),
    ):
        result = save_lwt_to_db(
            {
                "device": "pixel7pro",
                "event": "offline",
                "connected_at": None,
                "disconnected_at": timezone.now(),
            }
        )

    replacement = Device.objects.get(owner=other_user, device_id="pixel7pro")
    assert_that(result, equal_to(None))
    assert_that(replacement.is_online, equal_to(True))
    assert_that(OwnTracksMessage.objects.filter(message_type="lwt").count(), equal_to(0))


@pytest.mark.django_db
def test_transition_retry_rejects_owner_change(db: Any, tracked_user: User) -> None:
    device = Device.objects.create(
        owner=tracked_user,
        device_id="pixel7pro",
        mqtt_user=tracked_user.username,
        last_seen=timezone.now(),
    )
    other_user = User.objects.create_user(username="other-owner")
    create_calls = {"count": 0}
    real_create = Transition.objects.create

    def fail_first_transition_create(**kwargs: Any) -> Transition:
        if create_calls["count"] == 0:
            create_calls["count"] = 1
            raise OperationalError("database table is locked")
        return real_create(**kwargs)

    def assign_other_owner_on_backoff(delay_s: float) -> None:
        del delay_s
        Device.objects.filter(pk=device.pk).update(owner=other_user)

    with (
        patch.object(Transition.objects, "create", side_effect=fail_first_transition_create),
        patch("app.sqlite_lock_retry.time.sleep", side_effect=assign_other_owner_on_backoff),
        patch("app.mqtt.plugin.send_transition_email") as mock_send,
    ):
        result = save_transition_to_db(
            {
                "device": "pixel7pro",
                "event": "enter",
                "region_id": "rid-home",
                "description": "Home",
                "timestamp": timezone.now(),
            }
        )

    device.refresh_from_db()
    assert_that(result, equal_to(None))
    assert_that(device.owner_id, equal_to(other_user.pk))
    assert_that(Transition.objects.count(), equal_to(0))
    assert_that(mock_send.call_count, equal_to(0))


@pytest.mark.django_db
def test_waypoint_retry_rejects_replacement_device(db: Any, tracked_user: User) -> None:
    original = Device.objects.create(
        owner=tracked_user,
        device_id="pixel7pro",
        mqtt_user=tracked_user.username,
        last_seen=timezone.now(),
    )
    original_pk = original.pk
    other_user = User.objects.create_user(username="other-owner")
    create_calls = {"count": 0}
    real_get_or_create = Waypoint.objects.get_or_create

    def fail_first_waypoint_upsert(**kwargs: Any) -> tuple[Waypoint, bool]:
        if create_calls["count"] == 0:
            create_calls["count"] = 1
            raise OperationalError("database table is locked")
        return real_get_or_create(**kwargs)

    def replace_device_on_backoff(delay_s: float) -> None:
        del delay_s
        Device.objects.filter(pk=original_pk).delete()
        Device.objects.create(
            owner=other_user,
            device_id="pixel7pro",
            mqtt_user=other_user.username,
            last_seen=timezone.now(),
        )

    with (
        patch.object(Waypoint.objects, "get_or_create", side_effect=fail_first_waypoint_upsert),
        patch("app.sqlite_lock_retry.time.sleep", side_effect=replace_device_on_backoff),
    ):
        created = save_waypoints_to_db(
            {
                "device": "pixel7pro",
                "waypoints": [{"desc": "Home", "lat": 40.7128, "lon": -74.006, "rad": 100}],
            }
        )

    assert_that(created, equal_to(0))
    assert_that(Waypoint.objects.filter(user=other_user).count(), equal_to(0))
    assert_that(Waypoint.objects.filter(user=tracked_user).count(), equal_to(0))


@pytest.mark.django_db
def test_stale_lwt_retry_does_not_reverse_newer_online_status(db: Any, tracked_user: User) -> None:
    device = Device.objects.create(
        owner=tracked_user,
        device_id="pixel7pro",
        mqtt_user=tracked_user.username,
        is_online=True,
        last_seen=timezone.now(),
    )
    update_calls = {"count": 0}
    real_update = QuerySet.update

    def fail_first_offline_update(queryset: QuerySet[Any], **kwargs: Any) -> int:
        if queryset.model is Device and kwargs.get("is_online") is False and update_calls["count"] == 0:
            update_calls["count"] = 1
            raise OperationalError("database table is locked")
        return real_update(queryset, **kwargs)

    def commit_newer_location_on_backoff(delay_s: float) -> None:
        del delay_s
        newer_at = timezone.now() + timedelta(seconds=30)
        Device.objects.filter(pk=device.pk).update(
            is_online=True,
            last_seen=newer_at,
            last_location_at=newer_at,
        )

    with (
        patch.object(QuerySet, "update", fail_first_offline_update),
        patch("app.sqlite_lock_retry.time.sleep", side_effect=commit_newer_location_on_backoff),
    ):
        result = save_lwt_to_db(
            {
                "device": "pixel7pro",
                "event": "offline",
                "connected_at": None,
                "disconnected_at": timezone.now(),
            }
        )

    device.refresh_from_db()
    assert_that(result, equal_to(None))
    assert_that(device.is_online, equal_to(True))
    assert_that(OwnTracksMessage.objects.filter(device=device, message_type="lwt").count(), equal_to(0))


@pytest.mark.django_db
def test_stale_location_retry_does_not_reverse_newer_offline_status(
    db: Any,
    tracked_user: User,
) -> None:
    device = Device.objects.create(
        owner=tracked_user,
        device_id="pixel7pro",
        mqtt_user=tracked_user.username,
        is_online=True,
        last_seen=timezone.now(),
    )
    update_calls = {"count": 0}
    real_update = QuerySet.update

    def fail_first_location_update(queryset: QuerySet[Any], **kwargs: Any) -> int:
        if queryset.model is Device and "last_location_at" in kwargs and update_calls["count"] == 0:
            update_calls["count"] = 1
            raise OperationalError("database table is locked")
        return real_update(queryset, **kwargs)

    def commit_newer_lwt_on_backoff(delay_s: float) -> None:
        del delay_s
        newer_at = timezone.now() + timedelta(seconds=30)
        Device.objects.filter(pk=device.pk).update(
            is_online=False,
            last_lwt_at=newer_at,
            last_seen=newer_at,
        )
        OwnTracksMessage.objects.create(
            device=device,
            message_type="lwt",
            payload={
                "activity_at": newer_at.isoformat(),
                "event": "disconnect",
            },
        )

    with (
        patch.object(QuerySet, "update", fail_first_location_update),
        patch("app.sqlite_lock_retry.time.sleep", side_effect=commit_newer_lwt_on_backoff),
    ):
        result = save_location_to_db(
            {
                "device": "pixel7pro",
                "latitude": 40.7128,
                "longitude": -74.006,
                "timestamp": timezone.now(),
                "mqtt_user": tracked_user.username,
            }
        )

    device.refresh_from_db()
    assert_that(result, not_none())
    assert_that(device.is_online, equal_to(False))
    assert_that(Location.objects.filter(device=device).count(), equal_to(1))


@pytest.mark.django_db
def test_stale_location_retry_does_not_rewind_newer_location(db: Any, tracked_user: User) -> None:
    device = Device.objects.create(
        owner=tracked_user,
        device_id="pixel7pro",
        mqtt_user=tracked_user.username,
        is_online=True,
        last_seen=timezone.now(),
    )
    update_calls = {"count": 0}
    real_update = QuerySet.update
    newer_at = timezone.now() + timedelta(seconds=30)

    def fail_first_location_update(queryset: QuerySet[Any], **kwargs: Any) -> int:
        if queryset.model is Device and "last_location_at" in kwargs and update_calls["count"] == 0:
            update_calls["count"] = 1
            raise OperationalError("database table is locked")
        return real_update(queryset, **kwargs)

    def commit_newer_location_on_backoff(delay_s: float) -> None:
        del delay_s
        Device.objects.filter(pk=device.pk).update(
            is_online=True,
            last_seen=newer_at,
            last_location_at=newer_at,
        )

    with (
        patch.object(QuerySet, "update", fail_first_location_update),
        patch("app.sqlite_lock_retry.time.sleep", side_effect=commit_newer_location_on_backoff),
    ):
        result = save_location_to_db(
            {
                "device": "pixel7pro",
                "latitude": 40.7128,
                "longitude": -74.006,
                "timestamp": timezone.now(),
                "mqtt_user": tracked_user.username,
            }
        )

    device.refresh_from_db()
    assert_that(result, not_none())
    assert_that(device.is_online, equal_to(True))
    assert_that(device.last_seen, equal_to(newer_at))
    assert_that(device.last_location_at, equal_to(newer_at))
    assert_that(Location.objects.filter(device=device).count(), equal_to(1))


@pytest.mark.django_db
def test_location_retry_keeps_newer_offline_after_adopted_replacement(
    db: Any,
    tracked_user: User,
) -> None:
    update_calls = {"count": 0}
    real_update = QuerySet.update
    newer_at = timezone.now() + timedelta(seconds=30)

    def fail_first_location_update(queryset: QuerySet[Any], **kwargs: Any) -> int:
        if queryset.model is Device and "last_location_at" in kwargs and update_calls["count"] == 0:
            update_calls["count"] = 1
            raise OperationalError("database table is locked")
        return real_update(queryset, **kwargs)

    def commit_replacement_and_lwt_on_backoff(delay_s: float) -> None:
        del delay_s
        device = Device.objects.create(
            owner=tracked_user,
            device_id="pixel7pro",
            mqtt_user=tracked_user.username,
            is_online=False,
        )
        Device.objects.filter(pk=device.pk).update(
            is_online=False,
            last_lwt_at=newer_at,
            last_seen=newer_at,
        )
        OwnTracksMessage.objects.create(
            device=device,
            message_type="lwt",
            payload={"activity_at": newer_at.isoformat(), "event": "disconnect"},
        )

    with (
        patch.object(QuerySet, "update", fail_first_location_update),
        patch("app.sqlite_lock_retry.time.sleep", side_effect=commit_replacement_and_lwt_on_backoff),
    ):
        result = save_location_to_db(
            {
                "device": "pixel7pro",
                "latitude": 40.7128,
                "longitude": -74.006,
                "timestamp": timezone.now(),
                "mqtt_user": tracked_user.username,
            }
        )

    device = Device.objects.get(device_id="pixel7pro", owner=tracked_user)
    assert_that(result, not_none())
    assert_that(device.is_online, equal_to(False))
    assert_that(device.last_seen, equal_to(newer_at))
    assert_that(device.last_location_at, not_none())
    assert_that(Location.objects.filter(device=device).count(), equal_to(1))


@pytest.mark.django_db
def test_stale_lwt_retry_does_not_rewind_newer_lwt(db: Any, tracked_user: User) -> None:
    device = Device.objects.create(
        owner=tracked_user,
        device_id="pixel7pro",
        mqtt_user=tracked_user.username,
        is_online=True,
        last_seen=timezone.now(),
    )
    update_calls = {"count": 0}
    real_update = QuerySet.update
    newer_at = timezone.now() + timedelta(seconds=30)

    def fail_first_offline_update(queryset: QuerySet[Any], **kwargs: Any) -> int:
        if queryset.model is Device and kwargs.get("is_online") is False and update_calls["count"] == 0:
            update_calls["count"] = 1
            raise OperationalError("database table is locked")
        return real_update(queryset, **kwargs)

    def commit_newer_lwt_on_backoff(delay_s: float) -> None:
        del delay_s
        Device.objects.filter(pk=device.pk).update(
            is_online=False,
            last_lwt_at=newer_at,
            last_seen=newer_at,
        )
        OwnTracksMessage.objects.create(
            device=device,
            message_type="lwt",
            payload={"activity_at": newer_at.isoformat(), "event": "disconnect"},
        )

    with (
        patch.object(QuerySet, "update", fail_first_offline_update),
        patch("app.sqlite_lock_retry.time.sleep", side_effect=commit_newer_lwt_on_backoff),
    ):
        result = save_lwt_to_db(
            {
                "device": "pixel7pro",
                "event": "offline",
                "connected_at": None,
                "disconnected_at": timezone.now(),
            }
        )

    device.refresh_from_db()
    assert_that(result, equal_to(None))
    assert_that(device.is_online, equal_to(False))
    assert_that(device.last_seen, equal_to(newer_at))
    assert_that(OwnTracksMessage.objects.filter(device=device, message_type="lwt").count(), equal_to(1))


@pytest.mark.django_db
def test_transition_notification_lookup_error_keeps_saved_result(db: Any, tracked_user: User) -> None:
    device = Device.objects.create(
        owner=tracked_user,
        device_id="pixel7pro",
        mqtt_user=tracked_user.username,
        last_seen=timezone.now(),
    )
    with patch.object(
        TransitionAction.objects,
        "filter",
        side_effect=OperationalError("disk I/O error"),
    ):
        result = save_transition_to_db(
            {
                "device": "pixel7pro",
                "event": "enter",
                "region_id": "rid-home",
                "description": "Home",
                "timestamp": timezone.now(),
            }
        )

    assert_that(result, not_none())
    assert_that(Transition.objects.filter(device=device).count(), equal_to(1))


@pytest.mark.django_db
def test_transition_notification_lookup_retries_sqlite_lock(db: Any, tracked_user: User) -> None:
    device = Device.objects.create(
        owner=tracked_user,
        device_id="pixel7pro",
        mqtt_user=tracked_user.username,
        last_seen=timezone.now(),
    )
    waypoint = Waypoint.objects.create(
        user=tracked_user,
        label="Home",
        latitude="40.7128",
        longitude="-74.0060",
        radius=100,
        rid="rid-home",
    )
    TransitionAction.objects.create(
        user=tracked_user,
        waypoint=waypoint,
        event="enter",
        email_address="alerts@example.com",
    )
    filter_calls = {"count": 0}
    real_filter = TransitionAction.objects.filter

    def fail_first_action_lookup(*args: Any, **kwargs: Any) -> Any:
        filter_calls["count"] += 1
        if filter_calls["count"] == 1:
            raise OperationalError("database table is locked")
        return real_filter(*args, **kwargs)

    with (
        patch.object(TransitionAction.objects, "filter", side_effect=fail_first_action_lookup),
        patch("app.sqlite_lock_retry.time.sleep"),
        patch("app.mqtt.plugin.send_transition_email") as mock_send,
    ):
        result = save_transition_to_db(
            {
                "device": "pixel7pro",
                "event": "enter",
                "region_id": "rid-home",
                "description": "Home",
                "timestamp": timezone.now(),
                "latitude": 40.7128,
                "longitude": -74.006,
                "accuracy": 10,
            }
        )

    assert_that(result, not_none())
    assert_that(filter_calls["count"], equal_to(2))
    assert_that(Transition.objects.filter(device=device).count(), equal_to(1))
    assert_that(mock_send.call_count, equal_to(1))


@pytest.mark.django_db
def test_append_webhook_log_entry_takes_sqlite_request_lock(db: Any) -> None:
    if connection.vendor != "sqlite":
        pytest.skip("SQLite request lock applies only to SQLite")
    config = DomestiBotConfig.get_solo()
    held = {"value": False}
    real_save = DomestiBotConfig.save

    def save_and_check(instance: DomestiBotConfig, *args: Any, **kwargs: Any) -> None:
        held["value"] = not _other_thread_can_take_request_lock()
        real_save(instance, *args, **kwargs)

    with patch.object(DomestiBotConfig, "save", save_and_check):
        append_webhook_log_entry(config, {"source": "lock-check"})

    assert_that(held["value"], equal_to(True))


@pytest.mark.django_db
def test_record_relayed_location_takes_sqlite_request_lock(db: Any) -> None:
    if connection.vendor != "sqlite":
        pytest.skip("SQLite request lock applies only to SQLite")
    config = DomestiBotConfig.get_solo()
    held = {"value": False}
    real_save = DomestiBotConfig.save

    def save_and_check(instance: DomestiBotConfig, *args: Any, **kwargs: Any) -> None:
        held["value"] = not _other_thread_can_take_request_lock()
        real_save(instance, *args, **kwargs)

    with patch.object(DomestiBotConfig, "save", save_and_check):
        record_relayed_location(config, user_id="alice", fingerprint="alice-fp")

    assert_that(held["value"], equal_to(True))


@pytest.mark.django_db
def test_http_non_location_post_shortens_sqlite_busy_timeout(db: Any) -> None:
    if connection.vendor != "sqlite":
        pytest.skip("SQLite busy timeout applies only to SQLite")
    previous_timeout_ms = _sqlite_busy_timeout_ms()
    seen = {"during": -1}
    real_create = OwnTracksMessage.objects.create

    def create_and_read_timeout(**kwargs: Any) -> OwnTracksMessage:
        seen["during"] = _sqlite_busy_timeout_ms()
        return real_create(**kwargs)

    with patch.object(OwnTracksMessage.objects, "create", side_effect=create_and_read_timeout):
        response = APIClient().post(
            "/api/locations/",
            {"_type": "status", "event": "heartbeat"},
            format="json",
        )

    assert_that(response.status_code, equal_to(status.HTTP_200_OK))
    assert_that(seen["during"], equal_to(SQLITE_LOCK_BUSY_TIMEOUT_MS))
    assert_that(_sqlite_busy_timeout_ms(), equal_to(previous_timeout_ms))


@pytest.mark.django_db
def test_http_location_retry_rejects_replacement_device(db: Any, tracked_user: User) -> None:
    original = Device.objects.create(
        owner=tracked_user,
        device_id="pixel7pro",
        mqtt_user=tracked_user.username,
        last_seen=timezone.now(),
    )
    original_pk = original.pk
    other_user = User.objects.create_user(username="other-owner")
    create_calls = {"count": 0}
    real_create = Location.objects.create

    def fail_first_location_create(**kwargs: Any) -> Location:
        if create_calls["count"] == 0:
            create_calls["count"] = 1
            raise OperationalError("database table is locked")
        return real_create(**kwargs)

    def replace_device_on_backoff(delay_s: float) -> None:
        del delay_s
        Device.objects.filter(pk=original_pk).delete()
        Device.objects.create(
            owner=other_user,
            device_id="pixel7pro",
            mqtt_user=other_user.username,
            last_seen=timezone.now(),
        )

    with (
        patch.object(Location.objects, "create", side_effect=fail_first_location_create),
        patch("app.sqlite_lock_retry.time.sleep", side_effect=replace_device_on_backoff),
    ):
        response = APIClient().post(
            "/api/locations/",
            {
                "_type": "location",
                "tid": "pixel7pro",
                "lat": 40.7128,
                "lon": -74.006,
                "tst": int(timezone.now().timestamp()),
                "acc": 12,
            },
            format="json",
        )

    replacement = Device.objects.get(owner=other_user, device_id="pixel7pro")
    assert_that(response.status_code, equal_to(status.HTTP_400_BAD_REQUEST))
    assert_that(Location.objects.filter(device=replacement).count(), equal_to(0))
    assert_that(Location.objects.count(), equal_to(0))


@pytest.mark.django_db
def test_http_non_location_retry_rejects_replacement_device(db: Any, tracked_user: User) -> None:
    original = Device.objects.create(
        owner=tracked_user,
        device_id="pixel7pro",
        mqtt_user=tracked_user.username,
        last_seen=timezone.now(),
    )
    original_pk = original.pk
    other_user = User.objects.create_user(username="other-owner")
    create_calls = {"count": 0}
    real_create = OwnTracksMessage.objects.create

    def fail_first_message_create(**kwargs: Any) -> OwnTracksMessage:
        if create_calls["count"] == 0:
            create_calls["count"] = 1
            raise OperationalError("database table is locked")
        return real_create(**kwargs)

    def replace_device_on_backoff(delay_s: float) -> None:
        del delay_s
        Device.objects.filter(pk=original_pk).delete()
        Device.objects.create(
            owner=other_user,
            device_id="pixel7pro",
            mqtt_user=other_user.username,
            last_seen=timezone.now(),
        )

    with (
        patch.object(OwnTracksMessage.objects, "create", side_effect=fail_first_message_create),
        patch("app.sqlite_lock_retry.time.sleep", side_effect=replace_device_on_backoff),
    ):
        response = APIClient().post(
            "/api/locations/",
            {"_type": "lwt", "tid": "pixel7pro", "event": "disconnect"},
            format="json",
        )

    replacement = Device.objects.get(owner=other_user, device_id="pixel7pro")
    assert_that(response.status_code, equal_to(status.HTTP_400_BAD_REQUEST))
    assert_that(OwnTracksMessage.objects.filter(device=replacement).count(), equal_to(0))
    assert_that(OwnTracksMessage.objects.count(), equal_to(0))


@pytest.mark.django_db
def test_location_retry_advances_last_location_at_after_newer_lwt(db: Any, tracked_user: User) -> None:
    previous_location_at = timezone.now() - timedelta(minutes=5)
    device = Device.objects.create(
        owner=tracked_user,
        device_id="pixel7pro",
        mqtt_user=tracked_user.username,
        is_online=True,
        last_seen=timezone.now(),
        last_location_at=previous_location_at,
    )
    update_calls = {"count": 0}
    real_update = QuerySet.update

    def fail_first_location_update(queryset: QuerySet[Any], **kwargs: Any) -> int:
        if queryset.model is Device and "last_location_at" in kwargs and update_calls["count"] == 0:
            update_calls["count"] = 1
            raise OperationalError("database table is locked")
        return real_update(queryset, **kwargs)

    def commit_newer_lwt_on_backoff(delay_s: float) -> None:
        del delay_s
        newer_at = timezone.now() + timedelta(seconds=30)
        Device.objects.filter(pk=device.pk).update(
            is_online=False,
            last_lwt_at=newer_at,
            last_seen=newer_at,
        )
        OwnTracksMessage.objects.create(
            device=device,
            message_type="lwt",
            payload={
                "activity_at": newer_at.isoformat(),
                "event": "disconnect",
            },
        )

    with (
        patch.object(QuerySet, "update", fail_first_location_update),
        patch("app.sqlite_lock_retry.time.sleep", side_effect=commit_newer_lwt_on_backoff),
    ):
        result = save_location_to_db(
            {
                "device": "pixel7pro",
                "latitude": 40.7128,
                "longitude": -74.006,
                "timestamp": timezone.now(),
                "mqtt_user": tracked_user.username,
            }
        )

    device.refresh_from_db()
    assert_that(result, not_none())
    assert_that(device.is_online, equal_to(False))
    assert_that(device.last_location_at, not_none())
    assert_that(device.last_location_at > previous_location_at, equal_to(True))
    assert_that(Location.objects.filter(device=device).count(), equal_to(1))


@pytest.mark.django_db
def test_lwt_retry_still_stores_after_non_mqtt_device_save(db: Any, tracked_user: User) -> None:
    device = Device.objects.create(
        owner=tracked_user,
        device_id="pixel7pro",
        mqtt_user=tracked_user.username,
        is_online=True,
        last_seen=timezone.now(),
    )
    update_calls = {"count": 0}
    real_update = QuerySet.update

    def fail_first_offline_update(queryset: QuerySet[Any], **kwargs: Any) -> int:
        if queryset.model is Device and kwargs.get("is_online") is False and update_calls["count"] == 0:
            update_calls["count"] = 1
            raise OperationalError("database table is locked")
        return real_update(queryset, **kwargs)

    previous_last_seen = device.last_seen

    def rename_device_on_backoff(delay_s: float) -> None:
        del delay_s
        device.refresh_from_db()
        device.name = "renamed"
        device.save(update_fields=["name", "last_seen"])

    with (
        patch.object(QuerySet, "update", fail_first_offline_update),
        patch("app.sqlite_lock_retry.time.sleep", side_effect=rename_device_on_backoff),
    ):
        result = save_lwt_to_db(
            {
                "device": "pixel7pro",
                "event": "offline",
                "connected_at": None,
                "disconnected_at": timezone.now(),
            }
        )

    device.refresh_from_db()
    assert_that(result, not_none())
    assert_that(device.is_online, equal_to(False))
    assert_that(device.name, equal_to("renamed"))
    assert_that(device.last_seen > previous_last_seen, equal_to(True))
    assert_that(OwnTracksMessage.objects.filter(device=device, message_type="lwt").count(), equal_to(1))


@pytest.mark.django_db
def test_http_location_post_skips_request_lock_when_database_is_not_sqlite(db: Any) -> None:
    held = {"value": False}
    real_create = Location.objects.create

    def create_and_check(**kwargs: Any) -> Location:
        held["value"] = not _other_thread_can_take_request_lock()
        return real_create(**kwargs)

    with (
        patch("app.domesti_location_request_lock.connection.vendor", "postgresql"),
        patch.object(Location.objects, "create", side_effect=create_and_check),
    ):
        response = APIClient().post(
            "/api/locations/",
            {
                "_type": "location",
                "tid": "pixel7pro",
                "lat": 40.7128,
                "lon": -74.006,
                "tst": int(timezone.now().timestamp()),
                "acc": 12,
            },
            format="json",
        )

    assert_that(response.status_code, equal_to(status.HTTP_200_OK))
    assert_that(held["value"], equal_to(False))


def test_sqlite_lock_retry_stops_when_backoff_exhausts_deadline() -> None:
    calls = {"count": 0}
    clock = {"now": 100.0}

    def always_locked() -> None:
        calls["count"] += 1
        raise OperationalError("database table is locked")

    def monotonic() -> float:
        return clock["now"]

    def exhaust_budget(delay_s: float) -> None:
        del delay_s
        clock["now"] = 106.0

    with (
        patch("app.sqlite_lock_retry.time.monotonic", side_effect=monotonic),
        patch("app.sqlite_lock_retry.time.sleep", side_effect=exhaust_budget),
        pytest.raises(OperationalError, match="database table is locked"),
    ):
        retry_on_sqlite_lock(always_locked)

    assert_that(calls["count"], equal_to(1))


@pytest.mark.django_db
def test_mqtt_persist_shortens_sqlite_busy_timeout(db: Any, tracked_user: User) -> None:
    if connection.vendor != "sqlite":
        pytest.skip("SQLite busy timeout applies only to SQLite")
    Device.objects.create(
        owner=tracked_user,
        device_id="pixel7pro",
        mqtt_user=tracked_user.username,
        is_online=True,
        last_seen=timezone.now(),
    )
    previous_timeout_ms = _sqlite_busy_timeout_ms()
    seen: dict[str, int] = {}
    real_location_create = Location.objects.create
    real_message_create = OwnTracksMessage.objects.create
    real_transition_create = Transition.objects.create
    real_waypoint_get_or_create = Waypoint.objects.get_or_create

    def location_create(**kwargs: Any) -> Location:
        seen["location"] = _sqlite_busy_timeout_ms()
        return real_location_create(**kwargs)

    def message_create(**kwargs: Any) -> OwnTracksMessage:
        seen["lwt"] = _sqlite_busy_timeout_ms()
        return real_message_create(**kwargs)

    def transition_create(**kwargs: Any) -> Transition:
        seen["transition"] = _sqlite_busy_timeout_ms()
        return real_transition_create(**kwargs)

    def waypoint_get_or_create(**kwargs: Any) -> tuple[Waypoint, bool]:
        seen["waypoints"] = _sqlite_busy_timeout_ms()
        return real_waypoint_get_or_create(**kwargs)

    with (
        patch.object(Location.objects, "create", side_effect=location_create),
        patch.object(OwnTracksMessage.objects, "create", side_effect=message_create),
        patch.object(Transition.objects, "create", side_effect=transition_create),
        patch.object(Waypoint.objects, "get_or_create", side_effect=waypoint_get_or_create),
    ):
        location_result = save_location_to_db(
            {
                "device": "pixel7pro",
                "latitude": 40.7128,
                "longitude": -74.006,
                "timestamp": timezone.now(),
                "mqtt_user": tracked_user.username,
            }
        )
        lwt_result = save_lwt_to_db(
            {
                "device": "pixel7pro",
                "event": "offline",
                "connected_at": None,
                "disconnected_at": timezone.now(),
            }
        )
        transition_result = save_transition_to_db(
            {
                "device": "pixel7pro",
                "event": "enter",
                "region_id": "rid-home",
                "description": "Home",
                "timestamp": timezone.now(),
                "latitude": 40.7128,
                "longitude": -74.006,
                "accuracy": 10,
            }
        )
        waypoint_count = save_waypoints_to_db(
            {
                "device": "pixel7pro",
                "waypoints": [{"desc": "Home", "lat": 40.7128, "lon": -74.006, "rad": 100}],
            }
        )

    assert_that(location_result, not_none())
    assert_that(lwt_result, not_none())
    assert_that(transition_result, not_none())
    assert_that(waypoint_count, equal_to(1))
    assert_that(seen["location"], equal_to(SQLITE_LOCK_BUSY_TIMEOUT_MS))
    assert_that(seen["lwt"], equal_to(SQLITE_LOCK_BUSY_TIMEOUT_MS))
    assert_that(seen["transition"], equal_to(SQLITE_LOCK_BUSY_TIMEOUT_MS))
    assert_that(seen["waypoints"], equal_to(SQLITE_LOCK_BUSY_TIMEOUT_MS))
    assert_that(_sqlite_busy_timeout_ms(), equal_to(previous_timeout_ms))


@pytest.mark.django_db
def test_http_location_retry_recovers_reused_device_primary_key(db: Any) -> None:
    if connection.vendor != "sqlite":
        pytest.skip("SQLite primary-key reuse applies only to SQLite")
    create_calls = {"count": 0}
    created_pks: list[int] = []
    reused_pks: list[int] = []
    real_create = Location.objects.create

    def fail_first_location_create(**kwargs: Any) -> Location:
        if create_calls["count"] == 0:
            create_calls["count"] = 1
            created_pks.append(Device.objects.get(device_id="pixel7pro").pk)
            raise OperationalError("database table is locked")
        return real_create(**kwargs)

    def reuse_primary_key_on_backoff(delay_s: float) -> None:
        del delay_s
        other = Device.objects.create(device_id="ipad", mqtt_user="")
        reused_pks.append(other.pk)

    with (
        patch.object(Location.objects, "create", side_effect=fail_first_location_create),
        patch("app.sqlite_lock_retry.time.sleep", side_effect=reuse_primary_key_on_backoff),
    ):
        response = APIClient().post(
            "/api/locations/",
            {
                "_type": "location",
                "tid": "pixel7pro",
                "lat": 40.7128,
                "lon": -74.006,
                "tst": int(timezone.now().timestamp()),
                "acc": 12,
            },
            format="json",
        )

    pixel = Device.objects.get(device_id="pixel7pro")
    ipad = Device.objects.get(device_id="ipad")
    assert_that(response.status_code, equal_to(status.HTTP_200_OK))
    assert_that(created_pks, has_length(1))
    assert_that(reused_pks, equal_to(created_pks))
    assert_that(ipad.pk, equal_to(created_pks[0]))
    assert_that(pixel.pk == ipad.pk, equal_to(False))
    assert_that(Location.objects.filter(device=ipad).count(), equal_to(0))
    assert_that(Location.objects.filter(device=pixel).count(), equal_to(1))


@pytest.mark.django_db
def test_http_non_location_retry_recovers_reused_device_primary_key(db: Any) -> None:
    if connection.vendor != "sqlite":
        pytest.skip("SQLite primary-key reuse applies only to SQLite")
    create_calls = {"count": 0}
    created_pks: list[int] = []
    reused_pks: list[int] = []
    real_create = OwnTracksMessage.objects.create

    def fail_first_message_create(**kwargs: Any) -> OwnTracksMessage:
        if create_calls["count"] == 0:
            create_calls["count"] = 1
            created_pks.append(Device.objects.get(device_id="pixel7pro").pk)
            raise OperationalError("database table is locked")
        return real_create(**kwargs)

    def reuse_primary_key_on_backoff(delay_s: float) -> None:
        del delay_s
        other = Device.objects.create(device_id="ipad", mqtt_user="")
        reused_pks.append(other.pk)

    with (
        patch.object(OwnTracksMessage.objects, "create", side_effect=fail_first_message_create),
        patch("app.sqlite_lock_retry.time.sleep", side_effect=reuse_primary_key_on_backoff),
    ):
        response = APIClient().post(
            "/api/locations/",
            {"_type": "lwt", "tid": "pixel7pro", "event": "disconnect"},
            format="json",
        )

    pixel = Device.objects.get(device_id="pixel7pro")
    ipad = Device.objects.get(device_id="ipad")
    assert_that(response.status_code, equal_to(status.HTTP_200_OK))
    assert_that(created_pks, has_length(1))
    assert_that(reused_pks, equal_to(created_pks))
    assert_that(ipad.pk, equal_to(created_pks[0]))
    assert_that(pixel.pk == ipad.pk, equal_to(False))
    assert_that(OwnTracksMessage.objects.filter(device=ipad).count(), equal_to(0))
    assert_that(OwnTracksMessage.objects.filter(device=pixel).count(), equal_to(1))


@pytest.mark.django_db
def test_location_retry_ignores_older_lwt_with_later_received_at(db: Any, tracked_user: User) -> None:
    device = Device.objects.create(
        owner=tracked_user,
        device_id="pixel7pro",
        mqtt_user=tracked_user.username,
        is_online=False,
        last_seen=timezone.now(),
    )
    update_calls = {"count": 0}
    real_update = QuerySet.update

    def fail_first_location_update(queryset: QuerySet[Any], **kwargs: Any) -> int:
        if queryset.model is Device and "last_location_at" in kwargs and update_calls["count"] == 0:
            update_calls["count"] = 1
            raise OperationalError("database table is locked")
        return real_update(queryset, **kwargs)

    def commit_older_lwt_on_backoff(delay_s: float) -> None:
        del delay_s
        older_at = timezone.now() - timedelta(seconds=30)
        Device.objects.filter(pk=device.pk).update(last_lwt_at=older_at)
        OwnTracksMessage.objects.create(
            device=device,
            message_type="lwt",
            payload={
                "activity_at": older_at.isoformat(),
                "event": "disconnect",
            },
        )

    with (
        patch.object(QuerySet, "update", fail_first_location_update),
        patch("app.sqlite_lock_retry.time.sleep", side_effect=commit_older_lwt_on_backoff),
    ):
        result = save_location_to_db(
            {
                "device": "pixel7pro",
                "latitude": 40.7128,
                "longitude": -74.006,
                "timestamp": timezone.now(),
                "mqtt_user": tracked_user.username,
            }
        )

    device.refresh_from_db()
    assert_that(result, not_none())
    assert_that(device.is_online, equal_to(True))


@pytest.mark.django_db
def test_location_retry_ignores_http_lwt_audit_row(db: Any, tracked_user: User) -> None:
    device = Device.objects.create(
        owner=tracked_user,
        device_id="pixel7pro",
        mqtt_user=tracked_user.username,
        is_online=False,
        last_seen=timezone.now(),
    )
    update_calls = {"count": 0}
    real_update = QuerySet.update

    def fail_first_location_update(queryset: QuerySet[Any], **kwargs: Any) -> int:
        if queryset.model is Device and "last_location_at" in kwargs and update_calls["count"] == 0:
            update_calls["count"] = 1
            raise OperationalError("database table is locked")
        return real_update(queryset, **kwargs)

    def commit_http_lwt_audit_on_backoff(delay_s: float) -> None:
        del delay_s
        OwnTracksMessage.objects.create(
            device=device,
            message_type="lwt",
            payload={"event": "disconnect"},
        )

    with (
        patch.object(QuerySet, "update", fail_first_location_update),
        patch("app.sqlite_lock_retry.time.sleep", side_effect=commit_http_lwt_audit_on_backoff),
    ):
        result = save_location_to_db(
            {
                "device": "pixel7pro",
                "latitude": 40.7128,
                "longitude": -74.006,
                "timestamp": timezone.now(),
                "mqtt_user": tracked_user.username,
            }
        )

    device.refresh_from_db()
    assert_that(result, not_none())
    assert_that(device.is_online, equal_to(True))


@pytest.mark.django_db
def test_mqtt_location_retry_keeps_original_received_at(db: Any, tracked_user: User) -> None:
    device = Device.objects.create(
        owner=tracked_user,
        device_id="pixel7pro",
        mqtt_user=tracked_user.username,
        is_online=True,
        last_seen=timezone.now(),
    )
    create_calls = {"count": 0}
    real_create = Location.objects.create
    newer_ids: list[int] = []

    def fail_first_location_create(**kwargs: Any) -> Location:
        if create_calls["count"] == 0:
            create_calls["count"] = 1
            raise OperationalError("database table is locked")
        return real_create(**kwargs)

    def commit_newer_location_on_backoff(delay_s: float) -> None:
        del delay_s
        newer = real_create(
            device=device,
            latitude=41.0,
            longitude=-74.0,
            timestamp=timezone.now(),
            received_via="mqtt",
        )
        newer_ids.append(newer.pk)
        Device.objects.filter(pk=device.pk).update(latest_location_id=newer.pk)

    started_at = timezone.now()
    with (
        patch.object(Location.objects, "create", side_effect=fail_first_location_create),
        patch("app.sqlite_lock_retry.time.sleep", side_effect=commit_newer_location_on_backoff),
    ):
        result = save_location_to_db(
            {
                "device": "pixel7pro",
                "latitude": 40.7128,
                "longitude": -74.006,
                "timestamp": timezone.now(),
                "mqtt_user": tracked_user.username,
            }
        )

    device.refresh_from_db()
    older = Location.objects.exclude(pk=newer_ids[0]).get(device=device)
    newer = Location.objects.get(pk=newer_ids[0])
    assert_that(result, not_none())
    assert_that(older.owntracks_created_at, equal_to(None))
    assert_that(older.received_at >= started_at, equal_to(True))
    assert_that(older.received_at <= newer.received_at, equal_to(True))
    assert_that(device.latest_location_id, equal_to(newer.pk))


@pytest.mark.django_db
def test_http_location_retry_keeps_original_received_at(db: Any) -> None:
    Device.objects.create(device_id="pixel7pro", mqtt_user="")
    create_calls = {"count": 0}
    real_create = Location.objects.create
    newer_ids: list[int] = []

    def fail_first_location_create(**kwargs: Any) -> Location:
        if create_calls["count"] == 0:
            create_calls["count"] = 1
            raise OperationalError("database table is locked")
        return real_create(**kwargs)

    def commit_newer_location_on_backoff(delay_s: float) -> None:
        del delay_s
        device = Device.objects.get(device_id="pixel7pro")
        newer = real_create(
            device=device,
            latitude=41.0,
            longitude=-74.0,
            timestamp=timezone.now(),
            received_via="http",
        )
        newer_ids.append(newer.pk)
        Device.objects.filter(pk=device.pk).update(latest_location_id=newer.pk)

    started_at = timezone.now()
    with (
        patch.object(Location.objects, "create", side_effect=fail_first_location_create),
        patch("app.sqlite_lock_retry.time.sleep", side_effect=commit_newer_location_on_backoff),
    ):
        response = APIClient().post(
            "/api/locations/",
            {
                "_type": "location",
                "tid": "pixel7pro",
                "lat": 40.7128,
                "lon": -74.006,
                "tst": int(timezone.now().timestamp()),
            },
            format="json",
        )

    device = Device.objects.get(device_id="pixel7pro")
    older = Location.objects.exclude(pk=newer_ids[0]).get(device=device)
    newer = Location.objects.get(pk=newer_ids[0])
    assert_that(response.status_code, equal_to(status.HTTP_200_OK))
    assert_that(older.received_at >= started_at, equal_to(True))
    assert_that(older.received_at <= newer.received_at, equal_to(True))
    assert_that(device.latest_location_id, equal_to(newer.pk))


@pytest.mark.django_db
def test_mqtt_persist_locks_device_row(db: Any, tracked_user: User) -> None:
    Device.objects.create(
        owner=tracked_user,
        device_id="pixel7pro",
        mqtt_user=tracked_user.username,
        last_seen=timezone.now(),
    )
    lock_calls: dict[str, Any] = {"count": 0, "of": None}
    real_select_for_update = QuerySet.select_for_update

    def count_device_locks(queryset: QuerySet[Any], *args: Any, **kwargs: Any) -> QuerySet[Any]:
        if queryset.model is Device:
            lock_calls["count"] += 1
            lock_calls["of"] = kwargs.get("of")
        return real_select_for_update(queryset, *args, **kwargs)

    with patch.object(QuerySet, "select_for_update", count_device_locks):
        result = save_location_to_db(
            {
                "device": "pixel7pro",
                "latitude": 40.7128,
                "longitude": -74.006,
                "timestamp": timezone.now(),
                "mqtt_user": tracked_user.username,
            }
        )

    assert_that(result, not_none())
    assert_that(lock_calls["count"] > 0, equal_to(True))
    assert_that(lock_calls["of"], equal_to(("self",)))


@pytest.mark.django_db(transaction=True)
def test_batch_skips_device_with_unrecorded_fallback_cooldown(db: Any, tracked_user: User) -> None:
    _pair_and_enable_remote_request()
    Device.objects.create(
        owner=tracked_user,
        device_id="pixel7pro",
        mqtt_user=tracked_user.username,
        last_seen=timezone.now(),
    )
    config = DomestiBotConfig.get_solo()
    config.location_request_device_cooldown_seconds = 30
    config.save(update_fields=["location_request_device_cooldown_seconds", "updated_at"])

    def locked_timestamp(
        config: DomestiBotConfig,
        *,
        mqtt_device_id: str,
    ) -> None:
        del config, mqtt_device_id
        raise OperationalError("database is locked")

    mock_request_location = MagicMock(return_value=True)
    with (
        patch("app.domesti_location_request.async_to_sync", return_value=mock_request_location),
        patch(
            "app.domesti_location_request._record_published_device_timestamp",
            side_effect=locked_timestamp,
        ),
    ):
        request_all_devices_location(
            DomestiBotConfig.get_solo(),
            user_id=str(tracked_user.username),
            reason="approach_monitoring",
        )

    raised: LocationRequestError | None = None
    with (
        time_machine.travel(timezone.now() + timedelta(seconds=6), tick=False),
        patch("app.domesti_location_request.async_to_sync", return_value=mock_request_location),
    ):
        try:
            request_all_devices_location(
                DomestiBotConfig.get_solo(),
                user_id=str(tracked_user.username),
                reason="approach_monitoring",
            )
        except LocationRequestError as exc:
            raised = exc

    assert_that(mock_request_location.call_count, equal_to(1))
    assert_that(raised, not_none())
    assert_that(raised.status_code if raised is not None else None, equal_to(status.HTTP_409_CONFLICT))
    assert_that(raised.extra if raised is not None else {}, has_key("cooldown_until"))
    assert_that(raised.extra if raised is not None else {}, has_key("user_cooldown_seconds"))


@pytest.mark.django_db
def test_http_lwt_audit_timestamp_does_not_block_mqtt_disconnect(db: Any, tracked_user: User) -> None:
    device = Device.objects.create(
        owner=tracked_user,
        device_id="pixel7pro",
        mqtt_user=tracked_user.username,
        is_online=True,
        last_seen=timezone.now(),
    )
    response = APIClient().post(
        "/api/locations/",
        {
            "_type": "lwt",
            "tid": "pixel7pro",
            "activity_at": "2099-01-01T00:00:00+00:00",
        },
        format="json",
    )
    disconnected_at = timezone.now()
    result = save_lwt_to_db(
        {
            "device": "pixel7pro",
            "event": "offline",
            "connected_at": disconnected_at - timedelta(hours=1),
            "disconnected_at": disconnected_at,
        }
    )

    device.refresh_from_db()
    assert_that(response.status_code, equal_to(status.HTTP_200_OK))
    assert_that(OwnTracksMessage.objects.filter(device=device, message_type="lwt").count(), equal_to(2))
    assert_that(result, not_none())
    assert_that(device.is_online, equal_to(False))
    assert_that(device.last_lwt_at, not_none())


@pytest.mark.django_db
def test_location_retry_rejects_replacement_after_adopting_committed_device(
    db: Any,
    tracked_user: User,
) -> None:
    update_calls = {"count": 0}
    real_update = QuerySet.update
    adopted_ids: list[int] = []

    def fail_first_two_location_updates(queryset: QuerySet[Any], **kwargs: Any) -> int:
        if queryset.model is Device and "last_location_at" in kwargs and update_calls["count"] < 2:
            update_calls["count"] += 1
            raise OperationalError("database table is locked")
        return real_update(queryset, **kwargs)

    def replace_adopted_device_on_backoff(delay_s: float) -> None:
        del delay_s
        if not adopted_ids:
            adopted = Device.objects.create(
                owner=tracked_user,
                device_id="pixel7pro",
                mqtt_user=tracked_user.username,
            )
            adopted_ids.append(adopted.pk)
            return
        Device.objects.filter(pk=adopted_ids[-1]).delete()
        Device.objects.create(device_id="pk-filler")
        replacement = Device.objects.create(
            owner=tracked_user,
            device_id="pixel7pro",
            mqtt_user=tracked_user.username,
        )
        adopted_ids.append(replacement.pk)

    with (
        patch.object(QuerySet, "update", fail_first_two_location_updates),
        patch("app.sqlite_lock_retry.time.sleep", side_effect=replace_adopted_device_on_backoff),
    ):
        result = save_location_to_db(
            {
                "device": "pixel7pro",
                "latitude": 40.7128,
                "longitude": -74.006,
                "timestamp": timezone.now(),
                "mqtt_user": tracked_user.username,
            }
        )

    replacement = Device.objects.get(pk=adopted_ids[-1])
    assert_that(result, equal_to(None))
    assert_that(adopted_ids, has_length(2))
    assert_that(replacement.device_id, equal_to("pixel7pro"))
    assert_that(Location.objects.filter(device_id=replacement.pk).count(), equal_to(0))


@pytest.mark.django_db(transaction=True)
def test_batch_skips_device_reassigned_before_publish(db: Any, tracked_user: User) -> None:
    _pair_and_enable_remote_request()
    now = timezone.now()
    Device.objects.create(
        owner=tracked_user,
        device_id="pixel7pro",
        mqtt_user=tracked_user.username,
        last_location_at=now,
        last_seen=now,
    )
    ipad = Device.objects.create(
        owner=tracked_user,
        device_id="ipad",
        mqtt_user=tracked_user.username,
        last_location_at=now - timedelta(seconds=1),
        last_seen=now - timedelta(seconds=1),
    )
    other_user = User.objects.create_user(username="other-owner")
    published: list[str] = []

    def publish_and_reassign(mqtt_device_id: str, owner: str = "") -> bool:
        del owner
        published.append(mqtt_device_id)
        if mqtt_device_id.endswith("/pixel7pro"):
            Device.objects.filter(pk=ipad.pk).update(owner=other_user, mqtt_user=other_user.username)
        return True

    mock_request_location = MagicMock(side_effect=publish_and_reassign)
    with patch("app.domesti_location_request.async_to_sync", return_value=mock_request_location):
        result = request_all_devices_location(
            DomestiBotConfig.get_solo(),
            user_id=str(tracked_user.username),
            reason="approach_monitoring",
        )

    assert_that(published, equal_to(["kristen/pixel7pro"]))
    assert_that(result.device_ids, equal_to(["kristen/pixel7pro"]))


@pytest.mark.django_db
def test_batch_unrecorded_cooldown_conflict_includes_expiry(
    api_client: APIClient,
    db: Any,
    tracked_user: User,
) -> None:
    _pair_and_enable_remote_request()
    Device.objects.create(
        owner=tracked_user,
        device_id="pixel7pro",
        mqtt_user=tracked_user.username,
    )
    mqtt_device_id = f"{tracked_user.username}/pixel7pro"
    _unrecorded_device_cooldowns.mqtt_device_id_to_cooldown_until[mqtt_device_id] = timezone.now() + timedelta(
        seconds=30,
    )

    response = api_client.post(
        ALL_DEVICES_URL.format(user_id=tracked_user.username),
        _request_body(),
        format="json",
        headers=_auth_headers(),
    )

    assert_that(response.status_code, equal_to(status.HTTP_409_CONFLICT))
    body = response.json()
    assert_that(body["detail"], equal_to("Device location request cooldown active"))
    assert_that(body, has_key("cooldown_until"))
    assert_that(body, has_key("user_cooldown_seconds"))


@pytest.mark.django_db
def test_http_location_post_locks_device_row(db: Any) -> None:
    Device.objects.create(device_id="pixel7pro", mqtt_user="")
    lock_calls: dict[str, Any] = {"count": 0, "of": None}
    real_select_for_update = QuerySet.select_for_update

    def count_device_locks(queryset: QuerySet[Any], *args: Any, **kwargs: Any) -> QuerySet[Any]:
        if queryset.model is Device:
            lock_calls["count"] += 1
            lock_calls["of"] = kwargs.get("of")
        return real_select_for_update(queryset, *args, **kwargs)

    with patch.object(QuerySet, "select_for_update", count_device_locks):
        response = APIClient().post(
            "/api/locations/",
            {
                "_type": "location",
                "tid": "pixel7pro",
                "lat": 40.7128,
                "lon": -74.006,
                "tst": int(timezone.now().timestamp()),
            },
            format="json",
        )

    assert_that(response.status_code, equal_to(status.HTTP_200_OK))
    assert_that(lock_calls["count"] > 0, equal_to(True))
    assert_that(lock_calls["of"], equal_to(("self",)))


@pytest.mark.django_db
def test_http_location_post_rejects_owner_change_before_device_lock(db: Any, tracked_user: User) -> None:
    device = Device.objects.create(
        owner=tracked_user,
        device_id="pixel7pro",
        mqtt_user=tracked_user.username,
    )
    real_select_for_update = QuerySet.select_for_update
    changed = {"done": False}

    def reassign_before_lock(queryset: QuerySet[Any], *args: Any, **kwargs: Any) -> QuerySet[Any]:
        if queryset.model is Device and not changed["done"]:
            changed["done"] = True
            Device.objects.filter(pk=device.pk).update(owner=None)
        return real_select_for_update(queryset, *args, **kwargs)

    with patch.object(QuerySet, "select_for_update", reassign_before_lock):
        response = APIClient().post(
            "/api/locations/",
            {
                "_type": "location",
                "tid": "pixel7pro",
                "lat": 40.7128,
                "lon": -74.006,
                "tst": int(timezone.now().timestamp()),
            },
            format="json",
        )

    assert_that(response.status_code, equal_to(status.HTTP_400_BAD_REQUEST))
    assert_that(Location.objects.count(), equal_to(0))


@pytest.mark.django_db
def test_mqtt_location_lock_rejects_owner_change(db: Any, tracked_user: User) -> None:
    device = Device.objects.create(
        owner=tracked_user,
        device_id="pixel7pro",
        mqtt_user=tracked_user.username,
        last_seen=timezone.now(),
    )
    real_select_for_update = QuerySet.select_for_update
    changed = {"done": False}

    def reassign_before_lock(queryset: QuerySet[Any], *args: Any, **kwargs: Any) -> QuerySet[Any]:
        if queryset.model is Device and not changed["done"]:
            changed["done"] = True
            Device.objects.filter(pk=device.pk).update(owner=None)
        return real_select_for_update(queryset, *args, **kwargs)

    with patch.object(QuerySet, "select_for_update", reassign_before_lock):
        result = save_location_to_db(
            {
                "device": "pixel7pro",
                "latitude": 40.7128,
                "longitude": -74.006,
                "timestamp": timezone.now(),
                "mqtt_user": tracked_user.username,
            }
        )

    assert_that(result, none())
    assert_that(Location.objects.count(), equal_to(0))


@pytest.mark.django_db
def test_stale_location_retry_keeps_newer_mqtt_user(db: Any, tracked_user: User) -> None:
    device = Device.objects.create(
        owner=tracked_user,
        device_id="pixel7pro",
        mqtt_user="old-route",
        is_online=True,
        last_seen=timezone.now(),
    )
    update_calls = {"count": 0}
    real_update = QuerySet.update
    newer_at = timezone.now() + timedelta(seconds=30)

    def fail_first_location_update(queryset: QuerySet[Any], **kwargs: Any) -> int:
        if queryset.model is Device and "last_location_at" in kwargs and update_calls["count"] == 0:
            update_calls["count"] = 1
            raise OperationalError("database table is locked")
        return real_update(queryset, **kwargs)

    def commit_newer_route_on_backoff(delay_s: float) -> None:
        del delay_s
        Device.objects.filter(pk=device.pk).update(
            is_online=True,
            last_seen=newer_at,
            last_location_at=newer_at,
            mqtt_user="new-route",
        )

    with (
        patch.object(QuerySet, "update", fail_first_location_update),
        patch("app.sqlite_lock_retry.time.sleep", side_effect=commit_newer_route_on_backoff),
    ):
        result = save_location_to_db(
            {
                "device": "pixel7pro",
                "latitude": 40.7128,
                "longitude": -74.006,
                "timestamp": timezone.now(),
                "mqtt_user": "old-route",
            }
        )

    device.refresh_from_db()
    assert_that(result, not_none())
    assert_that(device.mqtt_user, equal_to("new-route"))
    assert_that(device.last_location_at, equal_to(newer_at))
    assert_that(Location.objects.filter(device=device).count(), equal_to(1))


@pytest.mark.django_db(transaction=True)
def test_queued_batch_keeps_devices_accepted_in_the_202(
    api_client: APIClient,
    db: Any,
    tracked_user: User,
    background_location_request_worker: None,
) -> None:
    _pair_and_enable_remote_request()
    blocker = User.objects.create_user(username="hcma")
    Device.objects.create(
        owner=blocker,
        device_id="pixel",
        mqtt_user=blocker.username,
    )
    Device.objects.create(
        owner=tracked_user,
        device_id="pixel7pro",
        mqtt_user=tracked_user.username,
    )
    Device.objects.create(
        owner=tracked_user,
        device_id="ipad",
        mqtt_user=tracked_user.username,
    )
    cooled_mqtt_device_id = f"{tracked_user.username}/ipad"
    _unrecorded_device_cooldowns.mqtt_device_id_to_cooldown_until[cooled_mqtt_device_id] = timezone.now() + timedelta(
        seconds=30,
    )
    publish_started = threading.Event()
    publish_gate = threading.Event()
    published: list[str] = []

    def blocked_publish(mqtt_device_id: object, **_kwargs: object) -> bool:
        if isinstance(mqtt_device_id, str):
            published.append(mqtt_device_id)
        publish_started.set()
        publish_gate.wait(timeout=5.0)
        return True

    mock_request_location = MagicMock(side_effect=blocked_publish)
    try:
        with patch("app.domesti_location_request.async_to_sync", return_value=mock_request_location):
            blocker_response = api_client.post(
                ALL_DEVICES_URL.format(user_id=blocker.username),
                _request_body(reason="stale_watchdog"),
                format="json",
                headers=_auth_headers(),
            )
            assert_that(blocker_response.status_code, equal_to(status.HTTP_202_ACCEPTED))
            assert_that(publish_started.wait(timeout=5.0), equal_to(True))
            response = api_client.post(
                ALL_DEVICES_URL.format(user_id=tracked_user.username),
                _request_body(reason="stale_watchdog"),
                format="json",
                headers=_auth_headers(),
            )
            assert_that(response.status_code, equal_to(status.HTTP_202_ACCEPTED))
            assert_that(response.json()["device_ids"], equal_to([f"{tracked_user.username}/pixel7pro"]))
            with time_machine.travel(timezone.now() + timedelta(seconds=31), tick=False):
                publish_gate.set()
                drain_location_request_queue()
    finally:
        publish_gate.set()

    assert_that(published, equal_to(["hcma/pixel", f"{tracked_user.username}/pixel7pro"]))
