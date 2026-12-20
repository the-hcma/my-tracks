"""domesti-bot on-demand reportLocation requests via relay API key."""

from __future__ import annotations

import logging
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any, cast

from asgiref.sync import async_to_sync
from django.contrib.auth.models import User
from django.db import connection
from django.db.models import F
from django.db.transaction import atomic as db_atomic
from django.db.utils import OperationalError
from django.utils import timezone
from rest_framework import status

from app.apps import get_mqtt_broker
from app.domesti_bot import format_location_timestamp_iso
from app.domesti_location_request_lock import domesti_location_request_lock
from app.models import Device, DomestiBotConfig
from app.mqtt.commands import CommandPublisher

logger = logging.getLogger(__name__)
_SQLITE_LOCK_BUSY_TIMEOUT_MS = 100
_SQLITE_LOCK_RETRY_BUDGET_S = 5.0
_SQLITE_LOCK_RETRY_DELAY_S = 0.05
_SQLITE_LOCK_RETRY_MAX_ATTEMPTS = 60

# Per-user cooldown (default 30 s, operator-tunable in Admin Panel): applies to POST
# .../users/{id}/request-location/ (all owned devices). Limits how often domesti-bot can
# fan out reportLocation to every device for one user; echoed in admin config GET and 202s.
LOCATION_REQUEST_USER_COOLDOWN_SECONDS_DEFAULT = 30

# Per-device cooldown (default 2 s, operator-tunable in Admin Panel): applies to POST
# .../users/{id}/devices/{device_id}/request-location/. Lets domesti-bot poll individual
# devices without hammering the same phone; echoed in admin config GET and 202 responses.
LOCATION_REQUEST_DEVICE_COOLDOWN_SECONDS_DEFAULT = 2

# Shorter per-user cooldown for geofence approach monitoring (batch user endpoint only).
LOCATION_REQUEST_APPROACH_MONITORING_USER_COOLDOWN_SECONDS = 5

VALID_LOCATION_REQUEST_REASONS = frozenset(
    {
        "accuracy_streak",
        "deferred_edge",
        "boundary_proximity",
        "stale_watchdog",
        "approach_monitoring",
    }
)


@dataclass(frozen=True)
class LocationRequestResult:
    """Successful single-device reportLocation request metadata."""

    user_id: str
    device_id: str
    requested_at: datetime
    cooldown_until: datetime
    reason: str


@dataclass(frozen=True)
class LocationRequestBatchResult:
    """Successful all-devices reportLocation request metadata."""

    user_id: str
    device_ids: list[str]
    requested_at: datetime
    cooldown_until: datetime
    reason: str


class LocationRequestError(Exception):
    """Raised when a domesti-bot location request cannot be fulfilled."""

    def __init__(
        self,
        detail: str,
        *,
        status_code: int,
        extra: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(detail)
        self.detail = detail
        self.status_code = status_code
        self.extra = extra or {}


def batch_mqtt_device_ids_ready(mqtt_device_ids: list[str]) -> list[str]:
    """Return batch devices whose unrecorded fallback cooldown is not active."""
    return [
        mqtt_device_id
        for mqtt_device_id in mqtt_device_ids
        if _unrecorded_device_cooldown_until(mqtt_device_id) is None
    ]


def location_request_rate_limits(config: DomestiBotConfig) -> dict[str, Any]:
    """Rate-limit metadata for domesti-bot (admin config GET, pair, and 202 responses)."""
    return {
        "user_cooldown_seconds": user_cooldown_seconds(config),
        "device_cooldown_seconds": device_cooldown_seconds(config),
        "user_cooldown_seconds_by_reason": user_cooldown_seconds_by_reason(config),
    }


def user_cooldown_seconds_by_reason(config: DomestiBotConfig) -> dict[str, int]:
    """Per-reason overrides for the batch user request-location endpoint."""
    del config
    return {
        "approach_monitoring": LOCATION_REQUEST_APPROACH_MONITORING_USER_COOLDOWN_SECONDS,
    }


def user_cooldown_seconds_for_reason(config: DomestiBotConfig, reason: str) -> int:
    """Minimum seconds since the last batch request before ``reason`` may run again."""
    by_reason = user_cooldown_seconds_by_reason(config)
    return by_reason.get(reason, user_cooldown_seconds(config))


def user_cooldown_seconds(config: DomestiBotConfig) -> int:
    """Configured per-user minimum interval between all-device reportLocation requests."""
    return cast(int, config.location_request_user_cooldown_seconds)


def device_cooldown_seconds(config: DomestiBotConfig) -> int:
    """Configured per-device minimum interval between reportLocation requests."""
    return cast(int, config.location_request_device_cooldown_seconds)


def mqtt_device_id_for_device(device: Device) -> str:
    """Build the MQTT topic device id for an owned device."""
    mqtt_user = device.mqtt_user or device.owner.username
    return f"{mqtt_user}/{device.device_id}"


def owned_devices_for_user(user: User) -> list[Device]:
    """Return all owned devices for ``user``, newest location activity first."""
    return list(
        Device.objects.filter(owner=user).order_by(
            F("last_location_at").desc(nulls_last=True),
            "-last_seen",
        )
    )


def device_for_user(user: User, device_id: str) -> Device | None:
    """Return an owned device by bare ``device_id`` (strips ``mqtt_user/`` prefix if present)."""
    bare_device_id = device_id.strip()
    if "/" in bare_device_id:
        _, bare_device_id = bare_device_id.split("/", 1)
    return Device.objects.filter(owner=user, device_id=bare_device_id).first()


def cooldown_until_for_user(
    config: DomestiBotConfig,
    user_id: str,
    *,
    reason: str,
) -> datetime | None:
    """Return active per-user cooldown end time for ``reason``, if any."""
    last_by_user = cast(dict[str, str], config.last_location_request_at_by_user or {})
    last_raw = last_by_user.get(user_id)
    if not last_raw:
        return None
    try:
        last_requested = datetime.fromisoformat(last_raw.replace("Z", "+00:00"))
    except ValueError:
        return None
    if timezone.is_naive(last_requested):
        last_requested = timezone.make_aware(last_requested, UTC)
    cooldown_seconds = user_cooldown_seconds_for_reason(config, reason)
    cooldown_end = last_requested + timedelta(seconds=cooldown_seconds)
    now = timezone.now()
    if cooldown_end <= now:
        return None
    return cooldown_end


def cooldown_until_for_device(config: DomestiBotConfig, mqtt_device_id: str) -> datetime | None:
    """Return active per-device cooldown end time, if any."""
    last_by_device = cast(dict[str, str], config.last_location_request_at_by_device or {})
    last_raw = last_by_device.get(mqtt_device_id)
    db_cooldown: datetime | None = None
    if last_raw:
        try:
            last_requested = datetime.fromisoformat(last_raw.replace("Z", "+00:00"))
        except ValueError:
            last_requested = None
        if last_requested is not None:
            if timezone.is_naive(last_requested):
                last_requested = timezone.make_aware(last_requested, UTC)
            cooldown_end = last_requested + timedelta(seconds=device_cooldown_seconds(config))
            if cooldown_end > timezone.now():
                db_cooldown = cooldown_end
    fallback = _unrecorded_device_cooldown_until(mqtt_device_id)
    if db_cooldown is None:
        return fallback
    if fallback is None or fallback <= db_cooldown:
        return db_cooldown
    return fallback


def record_location_request(config: DomestiBotConfig, *, user_id: str, requested_at: datetime) -> None:
    """Persist the latest per-user request timestamp."""
    last_by_user = dict(cast(dict[str, str], config.last_location_request_at_by_user or {}))
    last_by_user[user_id] = format_location_timestamp_iso(requested_at)
    config.last_location_request_at_by_user = last_by_user
    config.save(update_fields=["last_location_request_at_by_user", "updated_at"])


def record_device_location_request(
    config: DomestiBotConfig,
    *,
    mqtt_device_id: str,
    requested_at: datetime,
) -> None:
    """Persist the latest per-device request timestamp."""
    last_by_device = dict(cast(dict[str, str], config.last_location_request_at_by_device or {}))
    last_by_device[mqtt_device_id] = format_location_timestamp_iso(requested_at)
    config.last_location_request_at_by_device = last_by_device
    config.save(update_fields=["last_location_request_at_by_device", "updated_at"])


def clear_location_request(
    config: DomestiBotConfig,
    *,
    user_id: str,
    requested_at: datetime,
) -> None:
    """Remove a per-user reservation when publish fails (only if still ours)."""
    last_by_user = dict(cast(dict[str, str], config.last_location_request_at_by_user or {}))
    current = last_by_user.get(user_id)
    if current is None:
        return
    if current != format_location_timestamp_iso(requested_at):
        return
    del last_by_user[user_id]
    config.last_location_request_at_by_user = last_by_user
    config.save(update_fields=["last_location_request_at_by_user", "updated_at"])


def clear_device_location_request(
    config: DomestiBotConfig,
    *,
    mqtt_device_id: str,
    requested_at: datetime,
) -> None:
    """Remove a per-device reservation when publish fails (only if still ours)."""
    last_by_device = dict(cast(dict[str, str], config.last_location_request_at_by_device or {}))
    current = last_by_device.get(mqtt_device_id)
    if current is None:
        return
    if current != format_location_timestamp_iso(requested_at):
        return
    del last_by_device[mqtt_device_id]
    config.last_location_request_at_by_device = last_by_device
    config.save(update_fields=["last_location_request_at_by_device", "updated_at"])


class _UnrecordedDeviceCooldownState:
    """Device cooldowns kept in memory when a post-publish timestamp save failed."""

    def __init__(self) -> None:
        self.mqtt_device_id_to_cooldown_until: dict[str, datetime] = {}


_unrecorded_device_cooldowns = _UnrecordedDeviceCooldownState()


def _batch_device_still_owned(user_id: str, mqtt_device_id: str) -> bool:
    """Return whether ``user_id`` still owns the device named by this MQTT topic."""

    def read_ownership() -> bool:
        user = User.objects.filter(username=user_id, is_active=True).first()
        if user is None:
            return False
        device = device_for_user(user, mqtt_device_id)
        return device is not None and mqtt_device_id_for_device(device) == mqtt_device_id

    return _retry_on_sqlite_lock(read_ownership)


def _clear_unrecorded_device_cooldown(mqtt_device_id: str) -> None:
    """Drop an in-memory device cooldown after the timestamp is stored."""
    with domesti_location_request_lock():
        _unrecorded_device_cooldowns.mqtt_device_id_to_cooldown_until.pop(mqtt_device_id, None)


def _remember_unrecorded_device_cooldown(config: DomestiBotConfig, *, mqtt_device_id: str) -> None:
    """Keep a device cooldown when the post-publish timestamp could not be saved."""
    cooldown_until = timezone.now() + timedelta(seconds=device_cooldown_seconds(config))
    with domesti_location_request_lock():
        _unrecorded_device_cooldowns.mqtt_device_id_to_cooldown_until[mqtt_device_id] = cooldown_until


def _unrecorded_batch_cooldown_extra(devices: list[Device]) -> dict[str, Any]:
    """Return the latest unrecorded fallback expiry for a rejected batch."""
    latest: datetime | None = None
    for device in devices:
        cooldown_until = _unrecorded_device_cooldown_until(mqtt_device_id_for_device(device))
        if cooldown_until is None:
            continue
        if latest is None or cooldown_until > latest:
            latest = cooldown_until
    if latest is None:
        return {}
    return {"cooldown_until": format_location_timestamp_iso(latest)}


def _unrecorded_device_cooldown_until(mqtt_device_id: str) -> datetime | None:
    """Return an in-memory device cooldown that is still active."""
    with domesti_location_request_lock():
        cooldown_until = _unrecorded_device_cooldowns.mqtt_device_id_to_cooldown_until.get(mqtt_device_id)
        if cooldown_until is None:
            return None
        if cooldown_until <= timezone.now():
            del _unrecorded_device_cooldowns.mqtt_device_id_to_cooldown_until[mqtt_device_id]
            return None
        return cooldown_until


def _retry_on_sqlite_lock[ResultT](operation: Callable[[], ResultT]) -> ResultT:
    """Run ``operation``, retrying SQLite lock errors outside the request lock.

    Callers acquire the request lock inside ``operation``. A lock error releases
    that lock before the backoff, so another request can proceed while this one
    waits to try again. Each attempt keeps the short SQLite busy timeout, and
    the retries continue for up to five seconds so a file-backed writer that
    would have finished inside the previous connection timeout can still
    complete.
    """
    deadline = time.monotonic() + _SQLITE_LOCK_RETRY_BUDGET_S
    last_lock_error: OperationalError | None = None
    for attempt in range(1, _SQLITE_LOCK_RETRY_MAX_ATTEMPTS + 1):
        if attempt > 1 and time.monotonic() >= deadline:
            if last_lock_error is None:
                raise RuntimeError("SQLite lock retry finished without a result")
            raise last_lock_error
        try:
            return operation()
        except OperationalError as exc:
            remaining_s = deadline - time.monotonic()
            if not _sqlite_database_locked(exc) or attempt == _SQLITE_LOCK_RETRY_MAX_ATTEMPTS or remaining_s <= 0:
                raise
            last_lock_error = exc
            time.sleep(min(_SQLITE_LOCK_RETRY_DELAY_S * attempt, remaining_s))
    raise RuntimeError("SQLite lock retry finished without a result")


def _set_sqlite_busy_timeout_ms(timeout_ms: int) -> None:
    """Set this connection's SQLite busy timeout in milliseconds."""
    with connection.cursor() as cursor:
        cursor.execute(f"PRAGMA busy_timeout = {int(timeout_ms)}")


def _sqlite_busy_timeout_ms() -> int:
    """Return this connection's SQLite busy timeout in milliseconds."""
    with connection.cursor() as cursor:
        cursor.execute("PRAGMA busy_timeout")
        row = cursor.fetchone()
    if row is None:
        msg = "Expected PRAGMA busy_timeout to return a row, got none"
        raise RuntimeError(msg)
    return int(row[0])


def _sqlite_database_locked(exc: OperationalError) -> bool:
    """Return whether ``exc`` is SQLite lock contention."""
    message = str(exc).lower()
    return "database is locked" in message or "database table is locked" in message


@contextmanager
def _locked_domesti_config(config: DomestiBotConfig) -> Iterator[DomestiBotConfig]:
    previous_timeout_ms: int | None = None
    if connection.vendor == "sqlite":
        # File-backed SQLite waits for the busy timeout when another writer holds
        # the lock. Keep that wait short so a caller holding the request lock
        # cannot block other request-location calls for the connection default.
        previous_timeout_ms = _sqlite_busy_timeout_ms()
        _set_sqlite_busy_timeout_ms(_SQLITE_LOCK_BUSY_TIMEOUT_MS)
    try:
        with db_atomic():  # type: ignore[reportGeneralTypeIssues]
            if connection.vendor == "sqlite":
                # Django starts SQLite transactions with deferred BEGIN. A SELECT then
                # holds only a read lock, and a concurrent writer can make the later
                # save fail with database is locked. Reserve the writer lock first.
                DomestiBotConfig.objects.filter(pk=config.pk).update(updated_at=F("updated_at"))
            yield DomestiBotConfig.objects.select_for_update().get(pk=config.pk)
    finally:
        if previous_timeout_ms is not None:
            _set_sqlite_busy_timeout_ms(previous_timeout_ms)


def _command_publisher() -> CommandPublisher:
    broker = get_mqtt_broker()
    if broker is not None and broker.is_running and broker.amqtt_broker is not None:
        return CommandPublisher(mqtt_client=broker.amqtt_broker)
    return CommandPublisher()


def _validate_reason(reason: str) -> None:
    if reason not in VALID_LOCATION_REQUEST_REASONS:
        msg = f"Expected reason in {sorted(VALID_LOCATION_REQUEST_REASONS)}, got {reason!r}"
        raise LocationRequestError(msg, status_code=status.HTTP_400_BAD_REQUEST)


def _active_user(user_id: str) -> User:
    cleaned_user_id = user_id.strip()
    user = User.objects.filter(username=cleaned_user_id, is_active=True).first()
    if user is None:
        raise LocationRequestError(
            f"Unknown or inactive user_id: {cleaned_user_id}",
            status_code=status.HTTP_404_NOT_FOUND,
        )
    return user


def _reserve_user_cooldown(
    config: DomestiBotConfig,
    *,
    user_id: str,
    reason: str,
) -> datetime:
    with _locked_domesti_config(config) as locked_config:
        active_cooldown = cooldown_until_for_user(locked_config, user_id, reason=reason)
        if active_cooldown is not None:
            extra: dict[str, Any] = {
                "cooldown_until": format_location_timestamp_iso(active_cooldown),
            }
            extra.update(location_request_rate_limits(locked_config))
            raise LocationRequestError(
                "Location request cooldown active",
                status_code=status.HTTP_409_CONFLICT,
                extra=extra,
            )
        requested_at = timezone.now()
        record_location_request(locked_config, user_id=user_id, requested_at=requested_at)
        return requested_at


def _reserve_device_cooldown(
    config: DomestiBotConfig,
    *,
    mqtt_device_id: str,
) -> datetime:
    with _locked_domesti_config(config) as locked_config:
        active_cooldown = cooldown_until_for_device(locked_config, mqtt_device_id)
        if active_cooldown is not None:
            raise LocationRequestError(
                "Device location request cooldown active",
                status_code=status.HTTP_409_CONFLICT,
                extra={"cooldown_until": format_location_timestamp_iso(active_cooldown)},
            )
        requested_at = timezone.now()
        record_device_location_request(
            locked_config,
            mqtt_device_id=mqtt_device_id,
            requested_at=requested_at,
        )
        return requested_at


def _publish_report_location(*, user_id: str, mqtt_device_id: str, reason: str) -> None:
    publisher = _command_publisher()
    try:
        success = async_to_sync(publisher.request_location)(
            mqtt_device_id,
            owner=user_id,
        )
    except RuntimeError as exc:
        detail = str(exc)
        if detail == "No MQTT client configured":
            detail = "MQTT broker unavailable"
        raise LocationRequestError(
            detail,
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
        ) from exc

    if not success:
        raise LocationRequestError(
            "Failed to publish reportLocation command",
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
        )

    _, bare_device_id = mqtt_device_id.split("/", 1)
    logger.info(
        "[domesti-bot] reportLocation request user=%s reason=%s device=%s",
        user_id,
        reason,
        bare_device_id,
    )


def _record_published_device_timestamp(
    config: DomestiBotConfig,
    *,
    mqtt_device_id: str,
) -> None:
    """Record a device timestamp after publish, retrying SQLite lock errors.

    The command is already on the wire, so a retry must not publish again.
    Shared-cache SQLite reports a table lock immediately, so each retry waits
    outside the request lock before trying the recording transaction again.
    """

    def record() -> None:
        with domesti_location_request_lock():
            # The job loaded config before the publish. Re-read the row so this
            # save cannot overwrite a device timestamp written during the publish.
            with _locked_domesti_config(config) as locked_config:
                record_device_location_request(
                    locked_config,
                    mqtt_device_id=mqtt_device_id,
                    requested_at=timezone.now(),
                )
        _clear_unrecorded_device_cooldown(mqtt_device_id)

    _retry_on_sqlite_lock(record)


def request_all_devices_location(
    config: DomestiBotConfig,
    *,
    user_id: str,
    reason: str,
    rule_id: str | None = None,
    geofence_id: str | None = None,
    mqtt_device_ids: list[str] | None = None,
) -> LocationRequestBatchResult:
    """Queue reportLocation on every device owned by ``user_id``.

    When ``mqtt_device_ids`` is set, publish only those accepted devices.
    A device whose unrecorded fallback cooldown is active again is skipped.
    """
    del rule_id, geofence_id
    accepted_mqtt_device_ids = mqtt_device_ids

    # Hold the request lock for database work only. MQTT publish stays outside it
    # so a slow publish cannot block other request-location HTTP calls.
    def reserve() -> tuple[str, list[str], datetime]:
        with domesti_location_request_lock():
            _validate_reason(reason)
            user = _active_user(user_id)
            cleaned_user_id = str(user.username)

            devices = owned_devices_for_user(user)
            if not devices:
                raise LocationRequestError(
                    f"No owned devices for user_id: {cleaned_user_id}",
                    status_code=status.HTTP_404_NOT_FOUND,
                )

            owned_mqtt_device_ids = [mqtt_device_id_for_device(device) for device in devices]
            if accepted_mqtt_device_ids is None:
                ready_mqtt_device_ids = batch_mqtt_device_ids_ready(owned_mqtt_device_ids)
            else:
                owned_mqtt_device_id_set = set(owned_mqtt_device_ids)
                ready_mqtt_device_ids = [
                    mqtt_device_id
                    for mqtt_device_id in accepted_mqtt_device_ids
                    if mqtt_device_id in owned_mqtt_device_id_set
                    and _unrecorded_device_cooldown_until(mqtt_device_id) is None
                ]
            if not ready_mqtt_device_ids:
                extra = _unrecorded_batch_cooldown_extra(devices)
                extra.update(location_request_rate_limits(config))
                raise LocationRequestError(
                    "Device location request cooldown active",
                    status_code=status.HTTP_409_CONFLICT,
                    extra=extra,
                )
            requested_at = _reserve_user_cooldown(config, user_id=cleaned_user_id, reason=reason)
            return cleaned_user_id, ready_mqtt_device_ids, requested_at

    cleaned_user_id, mqtt_device_ids, requested_at = _retry_on_sqlite_lock(reserve)
    timestamp_save_exhausted = False
    published_device_ids: list[str] = []

    try:
        for mqtt_device_id in mqtt_device_ids:
            if not _batch_device_still_owned(cleaned_user_id, mqtt_device_id):
                logger.warning(
                    "[domesti-bot] skipping location request; device is no longer owned user=%s device=%s",
                    cleaned_user_id,
                    mqtt_device_id,
                )
                continue
            _publish_report_location(
                user_id=cleaned_user_id,
                mqtt_device_id=mqtt_device_id,
                reason=reason,
            )
            published_device_ids.append(mqtt_device_id)
            try:
                _record_published_device_timestamp(config, mqtt_device_id=mqtt_device_id)
            except OperationalError as exc:
                if not _sqlite_database_locked(exc):
                    raise
                # The command is already on the wire. Keep publishing the rest
                # of the batch, leave the user reservation in place, and hold a
                # device cooldown so a single-device request cannot repeat it.
                timestamp_save_exhausted = True
                _remember_unrecorded_device_cooldown(config, mqtt_device_id=mqtt_device_id)
                logger.warning(
                    "[domesti-bot] device timestamp not recorded after publish user=%s device=%s",
                    cleaned_user_id,
                    mqtt_device_id,
                )
    except LocationRequestError:
        if not timestamp_save_exhausted:

            def clear_reservation() -> None:
                with domesti_location_request_lock():
                    with _locked_domesti_config(config) as locked_config:
                        clear_location_request(
                            locked_config,
                            user_id=cleaned_user_id,
                            requested_at=requested_at,
                        )

            _retry_on_sqlite_lock(clear_reservation)
        raise

    if not published_device_ids:

        def clear_empty_batch() -> None:
            with domesti_location_request_lock():
                with _locked_domesti_config(config) as locked_config:
                    clear_location_request(
                        locked_config,
                        user_id=cleaned_user_id,
                        requested_at=requested_at,
                    )

        _retry_on_sqlite_lock(clear_empty_batch)
        raise LocationRequestError(
            f"No owned devices for user_id: {cleaned_user_id}",
            status_code=status.HTTP_404_NOT_FOUND,
        )

    cooldown_until = requested_at + timedelta(seconds=user_cooldown_seconds_for_reason(config, reason))
    return LocationRequestBatchResult(
        user_id=cleaned_user_id,
        device_ids=published_device_ids,
        requested_at=requested_at,
        cooldown_until=cooldown_until,
        reason=reason,
    )


def request_single_device_location(
    config: DomestiBotConfig,
    *,
    user_id: str,
    device_id: str,
    reason: str,
    rule_id: str | None = None,
    geofence_id: str | None = None,
) -> LocationRequestResult:
    """Queue reportLocation for one owned device."""
    del rule_id, geofence_id

    def reserve() -> tuple[str, str, datetime]:
        with domesti_location_request_lock():
            _validate_reason(reason)
            user = _active_user(user_id)
            cleaned_user_id = str(user.username)

            device = device_for_user(user, device_id)
            if device is None:
                raise LocationRequestError(
                    f"Unknown device for user_id: {cleaned_user_id}",
                    status_code=status.HTTP_404_NOT_FOUND,
                )

            mqtt_device_id = mqtt_device_id_for_device(device)
            requested_at = _reserve_device_cooldown(config, mqtt_device_id=mqtt_device_id)
            return cleaned_user_id, mqtt_device_id, requested_at

    cleaned_user_id, mqtt_device_id, requested_at = _retry_on_sqlite_lock(reserve)
    try:
        _publish_report_location(
            user_id=cleaned_user_id,
            mqtt_device_id=mqtt_device_id,
            reason=reason,
        )
    except LocationRequestError:

        def clear_reservation() -> None:
            with domesti_location_request_lock():
                with _locked_domesti_config(config) as locked_config:
                    clear_device_location_request(
                        locked_config,
                        mqtt_device_id=mqtt_device_id,
                        requested_at=requested_at,
                    )

        _retry_on_sqlite_lock(clear_reservation)
        raise

    cooldown_until = requested_at + timedelta(seconds=device_cooldown_seconds(config))
    return LocationRequestResult(
        user_id=cleaned_user_id,
        device_id=mqtt_device_id,
        requested_at=requested_at,
        cooldown_until=cooldown_until,
        reason=reason,
    )


def serialize_location_request_result(
    result: LocationRequestResult,
    *,
    config: DomestiBotConfig,
) -> dict[str, Any]:
    """JSON body for a successful single-device request-location response."""
    body: dict[str, Any] = {
        "user_id": result.user_id,
        "device_id": result.device_id,
        "requested_at": format_location_timestamp_iso(result.requested_at),
        "cooldown_until": format_location_timestamp_iso(result.cooldown_until),
        "reason": result.reason,
    }
    body.update(location_request_rate_limits(config))
    return body


def serialize_location_request_batch_result(
    result: LocationRequestBatchResult,
    *,
    config: DomestiBotConfig,
) -> dict[str, Any]:
    """JSON body for a successful all-devices request-location response."""
    body: dict[str, Any] = {
        "user_id": result.user_id,
        "device_ids": result.device_ids,
        "requested_at": format_location_timestamp_iso(result.requested_at),
        "cooldown_until": format_location_timestamp_iso(result.cooldown_until),
        "reason": result.reason,
    }
    body.update(location_request_rate_limits(config))
    return body
