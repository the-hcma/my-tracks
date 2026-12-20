"""domesti-bot integration: config helpers, pairing, and webhook log."""

from __future__ import annotations

import base64
import json
import logging
import re
import time
import urllib.error
import urllib.request
from collections.abc import Iterator
from contextlib import AbstractContextManager, contextmanager
from datetime import datetime, timedelta
from datetime import timezone as dt_timezone
from decimal import Decimal
from typing import TYPE_CHECKING, Any, cast
from urllib.parse import urlparse, urlunparse

from django.db import connection, transaction
from django.db.models import F
from django.utils import timezone

from app.domesti_location_request_lock import sqlite_domesti_location_request_lock
from app.domesti_relay_keys import (
    PENDING_PAIRING_TTL_SECONDS,
    PREVIOUS_KEY_GRACE_SECONDS,
    PROTOCOL_VERSION_LEGACY,
    PROTOCOL_VERSION_SPLIT,
    pending_pairing_is_live,
    relay_key_verifier,
    text_equal,
)
from app.location_report import location_reported_at
from app.models import DomestiBotConfig
from app.pki import decrypt_private_key, encrypt_private_key
from app.sqlite_lock_retry import retry_on_sqlite_lock, sqlite_short_busy_timeout

if TYPE_CHECKING:
    from app.models import Location

logger = logging.getLogger(__name__)

WEBHOOK_LOG_MAX = 5
DOMESTI_BOT_REPO_URL = "https://github.com/the-hcma/domesti-bot"
TEST_LOCATION_DEFAULT_LAT = 41.194085
TEST_LOCATION_DEFAULT_LON = -73.888365
WEBHOOK_TIMEOUT_SECONDS = 10


@contextmanager
def _locked_relay_config(config_pk: int) -> Iterator[DomestiBotConfig]:
    """Re-read one config row under a writer reservation for a read-modify-write."""
    with cast("AbstractContextManager[None]", transaction.atomic()):
        if connection.vendor == "sqlite":
            # Deferred BEGIN would otherwise let this read succeed and the later
            # save fail, or let a retry write a snapshot taken before another commit.
            DomestiBotConfig.objects.filter(pk=config_pk).update(updated_at=F("updated_at"))
        yield DomestiBotConfig.objects.select_for_update().get(pk=config_pk)


def _parse_positive_int_patch(raw: Any, field_name: str) -> tuple[int | None, str | None]:
    """Parse a PATCH integer; reject bools (subclass int) and values below 1."""
    if isinstance(raw, bool):
        return None, f"{field_name} must be a positive integer"
    try:
        seconds = int(raw)
    except TypeError, ValueError:
        return None, f"{field_name} must be a positive integer"
    if seconds < 1:
        return None, f"{field_name} must be at least 1"
    return seconds, None


def validate_absolute_http_url(url: str) -> str:
    """Return a trimmed absolute http(s) URL or raise ValueError."""
    cleaned = url.strip()
    parsed = urlparse(cleaned)
    if parsed.scheme not in ("http", "https"):
        msg = "URL must use http or https"
        raise ValueError(msg)
    if not parsed.netloc:
        msg = "URL must be absolute"
        raise ValueError(msg)
    return cleaned


def extract_base_url_from_location_url(location_url: str) -> str:
    """Derive domesti base origin from a user location update URL."""
    parsed = urlparse(location_url)
    return urlunparse((parsed.scheme, parsed.netloc, "", "", "", ""))


def pairing_location_urls_from_data(data: dict[str, Any]) -> tuple[str, str]:
    """Read live/test ingest URLs from a domesti-bot pair request."""
    update_url = str(data.get("user_location_update_url", ""))
    test_url = str(data.get("user_location_test_url", ""))
    return update_url, test_url


def pair_domesti_bot(
    config: DomestiBotConfig,
    *,
    api_key: str,
    user_location_test_url: str,
    user_location_update_url: str,
    domesti_base_url: str = "",
) -> None:
    """Apply pairing payload from domesti-bot and persist."""
    key = api_key.strip()
    if not key:
        msg = "api_key is required"
        raise ValueError(msg)
    location_url = validate_absolute_http_url(user_location_update_url)
    test_url = validate_absolute_http_url(user_location_test_url)
    base = domesti_base_url.strip() or extract_base_url_from_location_url(location_url)
    validate_absolute_http_url(base)

    config.set_api_key(key)
    # A version 1 pairing shares one reversible key for both directions: drop any protocol 2 state.
    config.protocol_version = PROTOCOL_VERSION_LEGACY
    config.outbound_key_verifier = ""
    config.previous_outbound_key_verifier = ""
    config.previous_outbound_key_expires_at = None
    config.pending_pairing = {}
    config.activated_pairing_id = ""
    config.user_location_test_url = test_url
    config.user_location_update_url = location_url
    config.domesti_base_url = base
    config.paired_at = timezone.now()
    config.location_updates_enabled = True
    config.save()


# One limit for the regex and the ``activated_pairing_id`` column (max_length=64), so a staged id can always activate.
PAIRING_ID_MAX_LENGTH = 64
_PAIRING_ID_RE = re.compile(rf"^[A-Za-z0-9_-]{{8,{PAIRING_ID_MAX_LENGTH}}}$")
_PENDING_STR_KEYS = (
    "pairing_id",
    "expires_at",
    "encrypted_api_key",
    "outbound_key_verifier",
    "user_location_test_url",
    "user_location_update_url",
    "domesti_base_url",
)


class PairingIdInUseError(ValueError):
    """A stage reused the id of the pairing that is already active."""


def normalized_pairing_id(raw: Any) -> str:
    """The pairing id if it is well formed, else ``""`` (so malformed ids are simply unknown)."""
    text = str(raw or "").strip()
    return text if _PAIRING_ID_RE.fullmatch(text) else ""


@contextmanager
def locked_domesti_config() -> Iterator[DomestiBotConfig]:
    """The singleton row, re-read inside a transaction (row-locked on PostgreSQL) for read-modify-write.

    SQLite has no row locks; its single writer makes an interleaved writer fail loudly with "database is
    locked" instead of silently overwriting, and the caller retries.
    """
    with cast("AbstractContextManager[None]", transaction.atomic()):
        DomestiBotConfig.get_solo()
        yield DomestiBotConfig.objects.select_for_update().get(pk=1)


def _pending_is_well_formed(pending: Any) -> bool:
    return isinstance(pending, dict) and all(isinstance(pending.get(key), str) for key in _PENDING_STR_KEYS)


def requested_protocol_version(data: dict[str, Any]) -> int:
    """The protocol version a pair request asks for; absent means version 1. Raises ValueError on garbage."""
    raw = data.get("protocol_version")
    if raw is None or raw == "":
        return PROTOCOL_VERSION_LEGACY
    if isinstance(raw, bool):
        msg = "protocol_version must be an integer"
        raise ValueError(msg)
    try:
        requested = int(raw)
    except TypeError, ValueError:
        msg = "protocol_version must be an integer"
        raise ValueError(msg) from None
    if requested < PROTOCOL_VERSION_LEGACY:
        msg = "protocol_version must be at least 1"
        raise ValueError(msg)
    return min(requested, PROTOCOL_VERSION_SPLIT)


def stage_domesti_pairing(config: DomestiBotConfig, *, data: dict[str, Any]) -> dict[str, Any]:
    """Protocol 2 stage: keep the new keys pending and leave the active pairing untouched.

    Returns the response body. Nothing switches until :func:`activate_domesti_pairing`.
    """
    pairing_id = str(data.get("pairing_id", "")).strip()
    if not _PAIRING_ID_RE.fullmatch(pairing_id):
        msg = f"pairing_id is required (8-{PAIRING_ID_MAX_LENGTH} letters, digits, '-' or '_')"
        raise ValueError(msg)
    if config.activated_pairing_id and text_equal(str(config.activated_pairing_id), pairing_id):
        msg = "pairing_id is already the active pairing; stage a new one with a fresh id"
        raise PairingIdInUseError(msg)
    inbound = str(data.get("api_key", "")).strip()
    outbound = str(data.get("outbound_api_key", "")).strip()
    if not inbound or not outbound:
        msg = "api_key and outbound_api_key are required for protocol_version 2"
        raise ValueError(msg)
    if inbound == outbound:
        msg = "api_key and outbound_api_key must differ"
        raise ValueError(msg)
    update_url, test_url = pairing_location_urls_from_data(data)
    location_url = validate_absolute_http_url(update_url)
    test_url = validate_absolute_http_url(test_url)
    base = str(data.get("domesti_base_url", "") or "").strip() or extract_base_url_from_location_url(location_url)
    validate_absolute_http_url(base)

    expires = timezone.now() + timedelta(seconds=PENDING_PAIRING_TTL_SECONDS)
    config.pending_pairing = {
        "pairing_id": pairing_id,
        "expires_at": expires.isoformat(),
        "encrypted_api_key": base64.b64encode(encrypt_api_key(inbound)).decode("ascii"),
        "outbound_key_verifier": relay_key_verifier(outbound),
        "user_location_test_url": test_url,
        "user_location_update_url": location_url,
        "domesti_base_url": base,
    }
    config.save(update_fields=["pending_pairing", "updated_at"])
    return {
        "protocol_version": PROTOCOL_VERSION_SPLIT,
        "pairing_id": pairing_id,
        "status": "staged",
        "expires_at": expires.isoformat(),
    }


def pairing_status(config: DomestiBotConfig, pairing_id: str) -> str:
    """``active``, ``staged``, ``expired`` or ``unknown`` for a pairing id."""
    if pairing_id and text_equal(str(config.activated_pairing_id), pairing_id):
        return "active"
    pending = cast(dict[str, Any], config.pending_pairing or {})
    if pairing_id and _pending_is_well_formed(pending) and text_equal(str(pending["pairing_id"]), pairing_id):
        return "staged" if pending_pairing_is_live(pending) else "expired"
    return "unknown"


def activate_domesti_pairing(pairing_id: str) -> tuple[str, DomestiBotConfig]:
    """Promote the staged pairing atomically. Idempotent per pairing id; returns ``(status, config)``."""
    with locked_domesti_config() as config:
        state = pairing_status(config, pairing_id)
        if state != "staged":
            if state == "expired" or (config.pending_pairing and not _pending_is_well_formed(config.pending_pairing)):
                config.pending_pairing = {}
                config.save(update_fields=["pending_pairing", "updated_at"])
            return state, config
        pending = cast(dict[str, Any], config.pending_pairing)
        now = timezone.now()
        # Keep the key that authenticated domesti-bot until now valid for a short grace (requests in flight).
        previous = ""
        if config.protocol_version >= PROTOCOL_VERSION_SPLIT:
            previous = str(config.outbound_key_verifier)
        else:
            try:
                old_key = config.get_api_key()
            except Exception:  # an undecryptable old key (changed SECRET_KEY) must not block moving to protocol 2
                logger.warning("[domesti-bot] could not read the previous relay key while activating a pairing")
                old_key = None
            previous = relay_key_verifier(old_key) if old_key else ""
        try:
            new_inbound = base64.b64decode(str(pending["encrypted_api_key"]), validate=True)
        except ValueError:
            config.pending_pairing = {}
            config.save(update_fields=["pending_pairing", "updated_at"])
            return "unknown", config
        config.previous_outbound_key_verifier = previous
        config.previous_outbound_key_expires_at = (
            now + timedelta(seconds=PREVIOUS_KEY_GRACE_SECONDS) if previous else None
        )
        config.encrypted_api_key = new_inbound
        config.outbound_key_verifier = str(pending["outbound_key_verifier"])
        config.protocol_version = PROTOCOL_VERSION_SPLIT
        config.user_location_test_url = str(pending["user_location_test_url"])
        config.user_location_update_url = str(pending["user_location_update_url"])
        config.domesti_base_url = str(pending["domesti_base_url"])
        config.paired_at = now
        config.location_updates_enabled = True
        config.activated_pairing_id = pairing_id
        config.pending_pairing = {}
        config.save()
    log_pairing_activity(
        config,
        success=True,
        domesti_base_url=str(config.domesti_base_url),
        user_location_test_url=str(config.user_location_test_url),
        user_location_update_url=str(config.user_location_update_url),
    )
    return "active", config


def abort_domesti_pairing(config: DomestiBotConfig, pairing_id: str) -> str:
    """Discard a staged pairing. ``aborted``, ``unknown`` (nothing to do) or ``active`` (too late)."""
    state = pairing_status(config, pairing_id)
    if state in ("staged", "expired"):
        config.pending_pairing = {}
        config.save(update_fields=["pending_pairing", "updated_at"])
        return "aborted"
    return state


def pending_probe_credentials(config: DomestiBotConfig, pairing_id: str) -> tuple[str, str] | None:
    """``(inbound key, test URL)`` of a live staged pairing, for probing it before activation."""
    if pairing_status(config, pairing_id) != "staged":
        return None
    pending = cast(dict[str, Any], config.pending_pairing)
    try:
        return decrypt_api_key(base64.b64decode(str(pending["encrypted_api_key"]), validate=True)), str(
            pending["user_location_test_url"]
        )
    except Exception:  # an undecryptable staged key cannot be probed; the caller reports it as unusable
        logger.warning("[domesti-bot] could not read the staged relay key for a probe")
        return None


def apply_config_patch(config: DomestiBotConfig, data: dict[str, Any]) -> list[str]:
    """Update editable fields when paired. Returns validation error messages."""
    if not config.is_paired:
        return ["Not paired"]

    errors: list[str] = []
    if "location_updates_enabled" in data:
        config.location_updates_enabled = bool(data["location_updates_enabled"])
    if "remote_request_location_enabled" in data:
        config.remote_request_location_enabled = bool(data["remote_request_location_enabled"])
    if "location_request_device_cooldown_seconds" in data:
        seconds, error = _parse_positive_int_patch(
            data["location_request_device_cooldown_seconds"],
            "location_request_device_cooldown_seconds",
        )
        if error:
            errors.append(error)
        elif seconds is not None:
            config.location_request_device_cooldown_seconds = seconds
    if "location_request_user_cooldown_seconds" in data:
        seconds, error = _parse_positive_int_patch(
            data["location_request_user_cooldown_seconds"],
            "location_request_user_cooldown_seconds",
        )
        if error:
            errors.append(error)
        elif seconds is not None:
            config.location_request_user_cooldown_seconds = seconds

    if not errors:
        config.save()
    return errors


def serialize_domesti_bot_config(config: DomestiBotConfig) -> dict[str, Any]:
    """JSON-serializable config for Admin API and panel."""
    from app.domesti_location_request import location_request_rate_limits

    recent_webhook_log = cast(list[dict[str, Any]], config.recent_webhook_log or [])
    device_cooldown_seconds = cast(int, config.location_request_device_cooldown_seconds)
    user_cooldown_seconds = cast(int, config.location_request_user_cooldown_seconds)
    return {
        "is_paired": config.is_paired,
        "domesti_base_url": config.domesti_base_url,
        "user_location_test_url": config.user_location_test_url,
        "user_location_update_url": config.user_location_update_url,
        "api_key_configured": config.api_key_configured,
        "paired_at": config.paired_at.isoformat() if config.paired_at else None,
        "protocol_version": config.protocol_version,
        "location_updates_enabled": config.location_updates_enabled,
        "remote_request_location_enabled": config.remote_request_location_enabled,
        "location_request_device_cooldown_seconds": device_cooldown_seconds,
        "location_request_user_cooldown_seconds": user_cooldown_seconds,
        "location_request_rate_limits": location_request_rate_limits(config),
        "recent_webhook_log": recent_webhook_log[:WEBHOOK_LOG_MAX],
        "domesti_bot_repo_url": DOMESTI_BOT_REPO_URL,
    }


def serialize_domesti_bot_pair_response(config: DomestiBotConfig) -> dict[str, Any]:
    """JSON body for a successful domesti-bot pair response (limits included for Settings UI)."""
    body = serialize_domesti_bot_config(config)
    return {
        "paired_at": body["paired_at"],
        "user_location_test_url": body["user_location_test_url"],
        "user_location_update_url": body["user_location_update_url"],
        "location_updates_enabled": body["location_updates_enabled"],
        "remote_request_location_enabled": body["remote_request_location_enabled"],
        "api_key_configured": body["api_key_configured"],
        "location_request_device_cooldown_seconds": body["location_request_device_cooldown_seconds"],
        "location_request_user_cooldown_seconds": body["location_request_user_cooldown_seconds"],
        "location_request_rate_limits": body["location_request_rate_limits"],
    }


def location_post_url_for_source(config: DomestiBotConfig, *, source: str) -> str:
    """Return the ingest URL for live GPS relay or manual test posts."""
    if source == "test":
        test_url = config.user_location_test_url.strip()
        if not test_url:
            msg = "user_location_test_url is not configured"
            raise ValueError(msg)
        return test_url
    live_url = config.user_location_update_url.strip()
    if not live_url:
        msg = "user_location_update_url is not configured"
        raise ValueError(msg)
    return live_url


def location_relay_fingerprint(location: Location) -> str:
    """Stable key for a relayed location report (dedupes MQTT republishes of the same packet)."""
    owner = location.device.owner
    user_id = owner.username if owner is not None else ""
    message_id = (location.owntracks_message_id or "").strip()
    if message_id != "":
        return f"{user_id}|msg:{message_id}"
    latitude = cast(Decimal, location.latitude)
    longitude = cast(Decimal, location.longitude)
    if location.owntracks_created_at is not None:
        reported_at_iso = format_location_timestamp_iso(location_reported_at(location))
        return f"{user_id}|report:{reported_at_iso}|{latitude}|{longitude}"
    fix_at_iso = format_location_timestamp_iso(cast(datetime, location.timestamp))
    return f"{user_id}|fix:{fix_at_iso}|{latitude}|{longitude}"


def already_relayed_location(config: DomestiBotConfig, *, user_id: str, fingerprint: str) -> bool:
    """Return True when this exact report was already delivered to domesti-bot for the user."""
    last_by_user = cast(dict[str, str], config.last_relayed_location_by_user or {})
    return last_by_user.get(user_id) == fingerprint


def record_relayed_location(config: DomestiBotConfig, *, user_id: str, fingerprint: str) -> None:
    """Remember a successfully relayed live location report for duplicate suppression.

    Each attempt re-reads the locked row and merges this user's fingerprint into
    the stored map. Retrying only ``save()`` would write a dictionary computed
    before another relay committed and drop that other user's fingerprint.
    """

    def save_fingerprint() -> None:
        with sqlite_domesti_location_request_lock(), sqlite_short_busy_timeout():
            with _locked_relay_config(config.pk) as locked:
                last_by_user = dict(cast(dict[str, str], locked.last_relayed_location_by_user or {}))
                last_by_user[user_id] = fingerprint
                locked.last_relayed_location_by_user = last_by_user
                locked.save(update_fields=["last_relayed_location_by_user", "updated_at"])
        config.last_relayed_location_by_user = last_by_user
        config.updated_at = locked.updated_at

    retry_on_sqlite_lock(save_fingerprint)


def format_location_timestamp_iso(ts: datetime) -> str:
    """Format a datetime as UTC ISO-8601 with Z suffix for webhook payloads."""
    if timezone.is_naive(ts):
        ts = timezone.make_aware(ts, dt_timezone.utc)
    return ts.astimezone(dt_timezone.utc).isoformat().replace("+00:00", "Z")


def location_metadata_for_webhook(location: Location) -> dict[str, Any]:
    """OwnTracks and ingest metadata to include in domesti-bot location webhooks."""
    metadata: dict[str, Any] = {}

    if location.owntracks_message_id:
        metadata["owntracks_message_id"] = location.owntracks_message_id
    if location.owntracks_created_at is not None:
        metadata["owntracks_created_at"] = format_location_timestamp_iso(cast(datetime, location.owntracks_created_at))
    if location.trigger:
        metadata["trigger"] = location.trigger
    if location.battery_status is not None:
        metadata["battery_status"] = location.battery_status
    if location.fix_source:
        metadata["fix_source"] = location.fix_source
    if location.vertical_accuracy is not None:
        metadata["vertical_accuracy_m"] = location.vertical_accuracy
    if location.course is not None:
        metadata["course"] = location.course
    if location.monitoring_mode is not None:
        metadata["monitoring_mode"] = location.monitoring_mode
    if location.wifi_bssid:
        metadata["wifi_bssid"] = location.wifi_bssid
    if location.wifi_ssid:
        metadata["wifi_ssid"] = location.wifi_ssid
    if location.in_regions:
        metadata["in_regions"] = location.in_regions
    if location.altitude is not None:
        metadata["altitude_m"] = location.altitude
    if location.velocity is not None:
        metadata["velocity_kmh"] = location.velocity
    if location.battery_level is not None:
        metadata["battery_level"] = location.battery_level
    if location.tracker_id:
        metadata["tracker_id"] = location.tracker_id
    if location.received_at is not None:
        metadata["received_at"] = format_location_timestamp_iso(cast(datetime, location.received_at))

    return metadata


def build_location_webhook_payload(
    *,
    lat: float,
    lon: float,
    user_id: str,
    accuracy_m: int | None = None,
    connection_type: str | None = None,
    device_id: str = "test-device",
    mqtt_user: str | None = None,
    reported_at_iso: str | None = None,
    timestamp_iso: str | None = None,
    location_metadata: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Build a domesti-bot location ingest payload."""
    payload: dict[str, Any] = {
        "user_id": user_id,
        "lat": lat,
        "lon": lon,
        "timestamp": timestamp_iso or format_location_timestamp_iso(datetime.now(dt_timezone.utc)),
        "source": "my-tracks",
        "device_id": device_id,
        "mqtt_user": mqtt_user or user_id,
    }
    if reported_at_iso is not None:
        payload["reported_at"] = reported_at_iso
    if accuracy_m is not None:
        payload["accuracy_m"] = accuracy_m
    if connection_type is not None and connection_type != "":
        payload["connection_type"] = connection_type
    if location_metadata:
        payload.update(location_metadata)
    return payload


def _record_webhook_delivery(
    config: DomestiBotConfig,
    *,
    payload: dict[str, Any],
    source: str,
    post_url: str,
    success: bool,
    http_status: int | None,
    response_preview: str,
    elapsed_ms: int,
) -> dict[str, Any]:
    """Persist a webhook attempt in server logs and the activity ring buffer."""
    entry = {
        "sent_at": timezone.now().isoformat(),
        "success": success,
        "http_status": http_status,
        "post_url": post_url,
        "user_id": payload.get("user_id"),
        "payload": payload,
        "response_preview": response_preview,
        "source": source,
        "elapsed_ms": elapsed_ms,
    }
    if success:
        logger.info(
            "[domesti-bot] %s location webhook OK url=%s user=%s http=%s elapsed_ms=%s",
            source,
            post_url,
            payload.get("user_id"),
            http_status,
            elapsed_ms,
        )
    else:
        logger.warning(
            "[domesti-bot] %s location webhook failed url=%s user=%s http=%s elapsed_ms=%s response=%s",
            source,
            post_url,
            payload.get("user_id"),
            http_status,
            elapsed_ms,
            response_preview,
        )
    append_webhook_log_entry(config, entry)
    return entry


def record_webhook_delivery_failure(
    config: DomestiBotConfig,
    *,
    payload: dict[str, Any],
    source: str,
    post_url: str,
    error_message: str,
    http_status: int | None = None,
    elapsed_ms: int = 0,
) -> dict[str, Any]:
    """Record a failed webhook attempt without performing an HTTP request."""
    return _record_webhook_delivery(
        config,
        payload=payload,
        source=source,
        post_url=post_url,
        success=False,
        http_status=http_status,
        response_preview=error_message,
        elapsed_ms=elapsed_ms,
    )


def send_location_webhook(
    config: DomestiBotConfig,
    *,
    payload: dict[str, Any],
    source: str,
    api_key: str | None = None,
    post_url: str | None = None,
) -> dict[str, Any]:
    """POST a location payload to domesti-bot and return delivery metadata.

    ``api_key`` and ``post_url`` override the active pairing's (used to probe a staged pairing).
    """
    post_url = post_url or location_post_url_for_source(config, source=source)
    api_key = api_key or config.get_api_key()
    if not api_key:
        msg = "api_key is not configured"
        raise ValueError(msg)

    request = urllib.request.Request(
        post_url,
        data=json.dumps(payload).encode(),
        headers={
            "Content-Type": "application/json",
            "X-Domesti-Api-Key": api_key,
        },
        method="POST",
    )
    started = time.monotonic()
    status_code: int | None = None
    body_preview = ""
    success = False
    elapsed_ms = 0
    try:
        with urllib.request.urlopen(request, timeout=WEBHOOK_TIMEOUT_SECONDS) as response:
            elapsed_ms = int((time.monotonic() - started) * 1000)
            body_preview = response.read(200).decode(errors="replace")
            response_status = response.status
            status_code = response_status
            success = 200 <= response_status < 300
    except urllib.error.HTTPError as exc:
        elapsed_ms = int((time.monotonic() - started) * 1000)
        status_code = exc.code
        body_preview = exc.read(200).decode(errors="replace") if exc.fp else str(exc.reason)
        success = False
    except urllib.error.URLError as exc:
        elapsed_ms = int((time.monotonic() - started) * 1000)
        status_code = None
        body_preview = str(exc.reason)
        success = False
    except Exception as exc:
        elapsed_ms = int((time.monotonic() - started) * 1000)
        status_code = None
        body_preview = str(exc)
        success = False
        logger.exception(
            "[domesti-bot] %s location webhook error url=%s user=%s",
            source,
            post_url,
            payload.get("user_id"),
        )

    return _record_webhook_delivery(
        config,
        payload=payload,
        source=source,
        post_url=post_url,
        success=success,
        http_status=status_code,
        response_preview=body_preview,
        elapsed_ms=elapsed_ms,
    )


def log_pairing_activity(
    config: DomestiBotConfig,
    *,
    success: bool,
    domesti_base_url: str = "",
    error_message: str = "",
    user_location_test_url: str = "",
    user_location_update_url: str = "",
) -> None:
    """Record a pairing attempt or outcome in the integration activity log."""
    if success:
        preview = f"Paired with {domesti_base_url}" if domesti_base_url else "Paired successfully"
        payload: dict[str, Any] = {
            "domesti_base_url": domesti_base_url,
            "user_location_test_url": user_location_test_url,
            "user_location_update_url": user_location_update_url,
        }
    else:
        preview = error_message or "Pairing failed"
        payload = {
            "domesti_base_url": domesti_base_url,
            "user_location_test_url": user_location_test_url,
            "user_location_update_url": user_location_update_url,
        }
    append_webhook_log_entry(
        config,
        {
            "sent_at": timezone.now().isoformat(),
            "success": success,
            "http_status": 200 if success else 400,
            "user_id": None,
            "payload": payload,
            "response_preview": preview,
            "source": "pairing",
            "elapsed_ms": 0,
        },
    )
    logger.info(
        "[domesti-bot] pairing %s base_url=%s",
        "succeeded" if success else "failed",
        domesti_base_url or "(unknown)",
    )


def append_webhook_log_entry(config: DomestiBotConfig, entry: dict[str, Any]) -> None:
    """Prepend a delivery record and keep only the most recent five.

    Each attempt re-reads the locked row and prepends onto the stored log.
    Retrying a snapshot captured before the failed write would drop an entry
    another delivery committed in between. The HTTP request stays outside this
    retry.
    """

    def save_entry() -> None:
        with sqlite_domesti_location_request_lock(), sqlite_short_busy_timeout():
            with _locked_relay_config(config.pk) as locked:
                current_log = cast(list[dict[str, Any]], locked.recent_webhook_log or [])
                log = [entry, *current_log][:WEBHOOK_LOG_MAX]
                locked.recent_webhook_log = log
                locked.save(update_fields=["recent_webhook_log", "updated_at"])
        config.recent_webhook_log = log
        config.updated_at = locked.updated_at

    retry_on_sqlite_lock(save_entry)


def decrypt_api_key(encrypted: bytes) -> str:
    """Decrypt stored domesti-bot API key."""
    return decrypt_private_key(encrypted).decode()


def encrypt_api_key(raw: str) -> bytes:
    """Encrypt domesti-bot API key for storage."""
    return encrypt_private_key(raw.encode())
