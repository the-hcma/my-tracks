"""
Serializers for OwnTracks location tracking API.

This module provides DRF serializers for converting between
OwnTracks JSON payloads and model instances.
"""

import logging
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any, cast

from django.conf import settings
from django.contrib.auth.models import User
from django.contrib.auth.password_validation import (
    UserAttributeSimilarityValidator,
    get_password_validators,
    validate_password,
)
from django.core.exceptions import ValidationError as DjangoValidationError
from rest_framework import serializers

from .device_names import device_name_for
from .location_report import location_fix_age_seconds, location_reported_at, location_reported_at_unix
from .models import (
    CertificateAuthority,
    ClientCertificate,
    Device,
    DeviceShare,
    FriendRequest,
    Location,
    ServerCertificate,
    UserProfile,
)
from .mqtt.handlers import extract_location_optional_fields
from .pki import max_leaf_validity_days
from .utils import extract_device_id

logger = logging.getLogger(__name__)


class DeviceSerializer(serializers.ModelSerializer):
    """Serializer for Device model."""

    location_count = serializers.SerializerMethodField()
    mqtt_topic_id = serializers.SerializerMethodField()
    owner_username = serializers.CharField(source="owner.username", read_only=True, default="")
    device_name = serializers.SerializerMethodField()

    class Meta:
        model = Device
        fields = [
            "id",
            "device_id",
            "device_name",
            "name",
            "owner_username",
            "created_at",
            "last_seen",
            "is_online",
            "location_count",
            "mqtt_user",
            "mqtt_topic_id",
        ]
        read_only_fields = ["id", "created_at", "last_seen", "is_online", "mqtt_user", "owner_username"]

    def get_location_count(self, obj: Device) -> int:
        """Get the total number of locations for this device."""
        return obj.locations.count()

    def get_mqtt_topic_id(self, obj: Device) -> str:
        """Return ``{mqtt_user}/{device_id}`` for use in command API calls."""
        if obj.mqtt_user:
            return f"{obj.mqtt_user}/{obj.device_id}"
        return ""

    def get_device_name(self, obj: Device) -> str:
        """Return canonical owner/device_id identifier."""
        return device_name_for(obj)


@dataclass
class HttpDevicePin:
    """Device row chosen by the first lookup of one HTTP ingest request."""

    created: bool = False
    device_id: str = ""
    owner_id: int | None = None
    pk: int | None = None


class LocationSerializer(serializers.ModelSerializer):
    """
    Serializer for Location model.

    Handles both OwnTracks format (for incoming data) and
    standard format (for API responses).
    """

    device_id = serializers.CharField(write_only=True, required=False)
    tid = serializers.CharField(write_only=True, required=False, help_text="OwnTracks tracker ID")
    topic = serializers.CharField(write_only=True, required=False, help_text="OwnTracks topic path")
    lat = serializers.DecimalField(
        max_digits=15, decimal_places=10, write_only=True, required=False, help_text="OwnTracks latitude field"
    )
    lon = serializers.DecimalField(
        max_digits=15, decimal_places=10, write_only=True, required=False, help_text="OwnTracks longitude field"
    )
    long = serializers.DecimalField(
        max_digits=15,
        decimal_places=10,
        write_only=True,
        required=False,
        help_text="OwnTracks longitude field (alternative name)",
    )
    tst = serializers.IntegerField(write_only=True, required=False, help_text="OwnTracks Unix timestamp")
    acc = serializers.IntegerField(write_only=True, required=False, help_text="OwnTracks accuracy")
    alt = serializers.IntegerField(write_only=True, required=False, help_text="OwnTracks altitude")
    vel = serializers.IntegerField(write_only=True, required=False, help_text="OwnTracks velocity")
    batt = serializers.IntegerField(write_only=True, required=False, help_text="OwnTracks battery level")
    conn = serializers.CharField(write_only=True, required=False, max_length=1, help_text="OwnTracks connection type")
    _type = serializers.CharField(write_only=True, required=False, help_text="OwnTracks message type")

    # Custom read-only fields for UI display
    device_name = serializers.SerializerMethodField()
    tid_display = serializers.SerializerMethodField()
    timestamp_unix = serializers.SerializerMethodField()
    reported_at = serializers.SerializerMethodField()
    reported_at_unix = serializers.SerializerMethodField()
    fix_age_seconds = serializers.SerializerMethodField()

    def get_device_name(self, obj: Location) -> str:
        """Return canonical owner/device_id identifier."""
        return device_name_for(cast(Device, obj.device))

    def get_tid_display(self, obj: Location) -> str:
        """Return the tracker ID (tid) from the original message if available."""
        return str(obj.tracker_id) if obj.tracker_id else ""

    def get_timestamp_unix(self, obj: Location) -> int:
        """Return timestamp as Unix timestamp for JavaScript."""
        return int(obj.timestamp.timestamp())

    def get_reported_at(self, obj: Location) -> str:
        """ISO timestamp when the device report was built or ingested."""
        return cast(str, serializers.DateTimeField().to_representation(location_reported_at(obj)))

    def get_reported_at_unix(self, obj: Location) -> int:
        """Unix seconds for report time (live activity ordering)."""
        return location_reported_at_unix(obj)

    def get_fix_age_seconds(self, obj: Location) -> int:
        """Seconds between GPS fix (tst) and report time."""
        return location_fix_age_seconds(obj)

    class Meta:
        model = Location
        fields = [
            "id",
            "device",
            "device_id",
            "tid",
            "topic",
            "device_name",
            "tid_display",
            "timestamp_unix",
            "reported_at",
            "reported_at_unix",
            "fix_age_seconds",
            "latitude",
            "longitude",
            "timestamp",
            "lat",
            "lon",
            "long",
            "tst",
            "accuracy",
            "altitude",
            "velocity",
            "battery_level",
            "connection_type",
            "acc",
            "alt",
            "vel",
            "batt",
            "conn",
            "_type",
            "ip_address",
            "received_at",
            "received_via",
            "owntracks_message_id",
            "owntracks_created_at",
            "trigger",
            "battery_status",
            "fix_source",
            "vertical_accuracy",
            "course",
            "monitoring_mode",
            "wifi_bssid",
            "wifi_ssid",
            "in_regions",
        ]
        read_only_fields = [
            "id",
            "device",
            "received_at",
            "ip_address",
            "latitude",
            "longitude",
            "timestamp",
            "accuracy",
            "altitude",
            "velocity",
            "battery_level",
            "connection_type",
        ]

    def validate(self, attrs: dict[str, Any]) -> dict[str, Any]:
        """
        Validate and transform OwnTracks format to internal format.

        Converts OwnTracks field names (lat, lon, tst, etc.) to
        internal model field names (latitude, longitude, timestamp, etc.).

        Args:
            attrs: Input attributes from request

        Returns:
            Validated and transformed attributes

        Raises:
            serializers.ValidationError: If required fields are missing or invalid
        """
        logger.debug("Received OwnTracks data: %s (keys: %s)", attrs, list(attrs.keys()))

        # Device identification - prioritize topic over tid
        device_id = extract_device_id(attrs)

        if not device_id:
            logger.error("Missing device_id, topic, or tid field")
            raise serializers.ValidationError(
                "Expected 'device_id', 'topic', or 'tid' field for device identification, got neither"
            )

        # Get or create device, keeping the row chosen by the first lookup.
        device_pin = self.context.get("device_pin")
        pin = device_pin if isinstance(device_pin, HttpDevicePin) else None
        device, created = load_http_device(device_id, pin)

        # Always log device connections (special case - always appears)
        client_ip = self.context.get("client_ip", "unknown")
        if created:
            logger.info("New device connected: %s from %s", device_id, client_ip)
        else:
            logger.debug("Device reconnected: %s from %s", device_id, client_ip)

        # Map OwnTracks fields to model fields
        # Use explicit None check for longitude to handle 0 values correctly
        lon_value = attrs.get("lon")
        if lon_value is None:
            lon_value = attrs.get("long")

        tst_value = attrs.get("tst")
        if tst_value is None:
            raise serializers.ValidationError("Expected timestamp field ('tst'), got None")

        transformed = {
            "device": device,
            "latitude": attrs.get("lat"),
            "longitude": lon_value,  # Support both 'lon' and 'long'
            "timestamp": datetime.fromtimestamp(float(tst_value), tz=UTC),
            "accuracy": attrs.get("acc"),
            "altitude": attrs.get("alt"),
            "velocity": attrs.get("vel"),
            "battery_level": attrs.get("batt"),
            "connection_type": attrs.get("conn", ""),
            "tracker_id": attrs.get("tid", ""),
        }
        raw_message = self.initial_data if isinstance(self.initial_data, dict) else attrs
        transformed.update(extract_location_optional_fields(cast(dict[str, Any], raw_message)))

        logger.debug("Transformed data: %s", transformed)

        # Validate required fields
        if transformed["latitude"] is None:
            raise serializers.ValidationError("Expected latitude field ('lat'), got None")
        if transformed["longitude"] is None:
            raise serializers.ValidationError("Expected longitude field ('lon' or 'long'), got None")

        # Validate latitude range
        if not -90 <= transformed["latitude"] <= 90:
            logger.error("Invalid latitude: %s", transformed["latitude"])
            raise serializers.ValidationError(
                f"Expected latitude between -90 and +90 degrees, got {transformed['latitude']}"
            )

        # Validate longitude range
        if not -180 <= transformed["longitude"] <= 180:
            raise serializers.ValidationError(
                f"Expected longitude between -180 and +180 degrees, got {transformed['longitude']}"
            )

        # Validate battery level if provided
        if transformed["battery_level"] is not None:
            if not 0 <= transformed["battery_level"] <= 100:
                raise serializers.ValidationError(
                    f"Expected battery level between 0 and 100, got {transformed['battery_level']}"
                )

        return transformed

    def create(self, validated_data: dict[str, Any]) -> Location:
        """Create location instance with IP address from context."""
        # Get IP address from context if available
        client_ip = self.context.get("client_ip")
        if client_ip:
            validated_data["ip_address"] = client_ip
        validated_data["received_via"] = "http"

        return super().create(validated_data)


class UserSerializer(serializers.ModelSerializer):
    """Serializer for User model (admin user management)."""

    class Meta:
        model = User
        fields = [
            "id",
            "username",
            "email",
            "first_name",
            "last_name",
            "is_active",
            "is_staff",
            "date_joined",
            "last_login",
        ]
        read_only_fields = ["id", "date_joined", "last_login"]


class UserProfileSerializer(serializers.ModelSerializer):
    """Serializer for UserProfile with nested user fields."""

    username = serializers.CharField(source="user.username", read_only=True)
    email = serializers.EmailField(source="user.email", read_only=True)
    first_name = serializers.CharField(source="user.first_name", read_only=True)
    last_name = serializers.CharField(source="user.last_name", read_only=True)
    is_staff = serializers.BooleanField(source="user.is_staff", read_only=True)

    class Meta:
        model = UserProfile
        fields = [
            "username",
            "email",
            "first_name",
            "last_name",
            "is_staff",
            "created_at",
            "updated_at",
        ]
        read_only_fields = ["created_at", "updated_at"]


class ChangePasswordSerializer(serializers.Serializer):
    """Serializer for password change endpoint."""

    current_password = serializers.CharField(required=True)
    new_password = serializers.CharField(required=True, min_length=8)
    bypass_similarity_check = serializers.BooleanField(default=False)

    def validate_current_password(self, value: str) -> str:
        """Verify the current password is correct."""
        user = self.context["request"].user
        if not user.check_password(value):
            raise serializers.ValidationError("Current password is incorrect")
        return value

    def validate(self, data: dict[str, Any]) -> dict[str, Any]:
        user = self.context["request"].user
        new_password = data["new_password"]
        if data.get("bypass_similarity_check"):
            password_validators = [
                v
                for v in get_password_validators(settings.AUTH_PASSWORD_VALIDATORS)
                if not isinstance(v, UserAttributeSimilarityValidator)
            ]
        else:
            password_validators = get_password_validators(settings.AUTH_PASSWORD_VALIDATORS)
        try:
            validate_password(new_password, user=user, password_validators=password_validators)
        except DjangoValidationError as e:
            raise serializers.ValidationError({"new_password": e.messages})
        return data


class CertificateAuthoritySerializer(serializers.ModelSerializer):
    """Serializer for CertificateAuthority model (public info only)."""

    max_validity_days = serializers.SerializerMethodField(
        help_text="Longest validity in days the CA can sign right now, per certificate kind (0 once expired)."
    )

    def get_max_validity_days(self, obj: CertificateAuthority) -> dict[str, int]:
        ca_pem = str(obj.certificate_pem).encode()
        return {
            "server": max_leaf_validity_days(ca_pem, kind="server"),
            "client": max_leaf_validity_days(ca_pem, kind="client"),
        }

    class Meta:
        model = CertificateAuthority
        fields = [
            "id",
            "common_name",
            "fingerprint",
            "key_size",
            "not_valid_before",
            "not_valid_after",
            "is_active",
            "created_at",
            "certificate_pem",
            "max_validity_days",
        ]
        read_only_fields = [
            "id",
            "common_name",
            "fingerprint",
            "key_size",
            "not_valid_before",
            "not_valid_after",
            "is_active",
            "created_at",
            "certificate_pem",
        ]


class ServerCertificateSerializer(serializers.ModelSerializer):
    """Serializer for ServerCertificate model (public info only)."""

    issuing_ca_name = serializers.CharField(source="issuing_ca.common_name", read_only=True)

    class Meta:
        model = ServerCertificate
        fields = [
            "id",
            "issuing_ca",
            "issuing_ca_name",
            "common_name",
            "fingerprint",
            "san_entries",
            "key_size",
            "not_valid_before",
            "not_valid_after",
            "is_active",
            "created_at",
            "certificate_pem",
        ]
        read_only_fields = [
            "id",
            "issuing_ca",
            "issuing_ca_name",
            "common_name",
            "fingerprint",
            "san_entries",
            "key_size",
            "not_valid_before",
            "not_valid_after",
            "is_active",
            "created_at",
            "certificate_pem",
        ]


class ClientCertificateSerializer(serializers.ModelSerializer):
    """Serializer for ClientCertificate model (public info, no private key)."""

    issuing_ca_name = serializers.CharField(source="issuing_ca.common_name", read_only=True)
    username = serializers.CharField(source="user.username", read_only=True)

    class Meta:
        model = ClientCertificate
        fields = [
            "id",
            "user",
            "username",
            "issuing_ca",
            "issuing_ca_name",
            "common_name",
            "fingerprint",
            "serial_number",
            "key_size",
            "not_valid_before",
            "not_valid_after",
            "is_active",
            "revoked",
            "revoked_at",
            "created_at",
        ]
        read_only_fields = fields


class FriendRequestSerializer(serializers.ModelSerializer):
    """Serializer for FriendRequest model."""

    from_user = serializers.CharField(source="from_user.username", read_only=True)
    to_user = serializers.CharField(source="to_user.username", read_only=True)

    class Meta:
        model = FriendRequest
        fields = ["id", "from_user", "to_user", "status", "auto_accept_reciprocal", "created_at"]
        read_only_fields = fields


class FriendUserSearchSerializer(serializers.Serializer):
    """Minimal user fields for the Friends tab username autocomplete."""

    username = serializers.CharField()
    first_name = serializers.CharField()
    last_name = serializers.CharField()


class FriendSerializer(serializers.Serializer):
    """Serializer for the 'other' user in an accepted friendship."""

    user_id = serializers.IntegerField()
    username = serializers.CharField()
    first_name = serializers.CharField()
    last_name = serializers.CharField()


class DeviceShareSerializer(serializers.ModelSerializer):
    """Serializer for DeviceShare model."""

    device_id = serializers.CharField(source="device.device_id", read_only=True)
    device_name = serializers.SerializerMethodField()
    shared_with_id = serializers.IntegerField(source="shared_with.id", read_only=True)

    def get_device_name(self, obj: DeviceShare) -> str:
        return device_name_for(cast(Device, obj.device))

    class Meta:
        model = DeviceShare
        fields = ["id", "device_id", "device_name", "shared_with_id", "created_at"]
        read_only_fields = fields


def load_http_device(device_id: str, pin: HttpDevicePin | None) -> tuple[Device, bool]:
    """Return the device row for this HTTP ingest, pinning that row across retries."""
    if pin is not None and pin.pk is not None:
        device = _reload_pinned_http_device(device_id, pin)
        return _lock_http_device(device, device_id=device_id, pin=pin), pin.created

    device, created = Device.objects.select_related("owner").get_or_create(
        device_id=device_id,
        defaults={"name": f"Device {device_id}"},
    )
    if pin is not None:
        pin.created = created
        pin.device_id = device.device_id
        pin.owner_id = device.owner_id
        pin.pk = device.pk
    return _lock_http_device(device, device_id=device_id, pin=pin), created


def _device_after_http_pin_gone(device_id: str, pin: HttpDevicePin) -> Device:
    """Recover a rolled-back create, or reject a missing or foreign device row."""
    matches = list(Device.objects.select_related("owner").filter(device_id=device_id))
    if not matches:
        if not pin.created:
            msg = f"Expected device pk={pin.pk} to still exist, got no row for device_id={device_id!r}"
            raise serializers.ValidationError(msg)
        device, created = Device.objects.select_related("owner").get_or_create(
            device_id=device_id,
            defaults={"name": f"Device {device_id}"},
        )
        pin.created = created
        pin.device_id = device.device_id
        pin.owner_id = device.owner_id
        pin.pk = device.pk
        return device
    if pin.created and len(matches) == 1 and matches[0].owner_id == pin.owner_id:
        device = matches[0]
        pin.created = False
        pin.device_id = device.device_id
        pin.owner_id = device.owner_id
        pin.pk = device.pk
        return device
    owners = ", ".join(str(device.owner_id) for device in matches)
    msg = f"Expected device pk={pin.pk} to still exist, got device_id={device_id!r} owner_id={owners}"
    raise serializers.ValidationError(msg)


def _lock_http_device(device: Device, *, device_id: str, pin: HttpDevicePin | None) -> Device:
    """Hold the HTTP device row and reject an identity change before the insert."""
    try:
        locked = Device.objects.select_for_update(of=("self",)).select_related("owner").get(pk=device.pk)
    except Device.DoesNotExist as exc:
        msg = f"Expected device pk={device.pk} to still exist, got no row for device_id={device_id!r}"
        raise serializers.ValidationError(msg) from exc
    expected_device_id = pin.device_id if pin is not None and pin.device_id else device_id
    expected_owner_id = pin.owner_id if pin is not None and pin.pk is not None else device.owner_id
    if locked.device_id != device_id or locked.device_id != expected_device_id or locked.owner_id != expected_owner_id:
        msg = (
            f"Expected device pk={device.pk} device_id={expected_device_id!r} owner_id={expected_owner_id}, "
            f"got device_id={locked.device_id!r} owner_id={locked.owner_id}"
        )
        raise serializers.ValidationError(msg)
    return locked


def _reload_pinned_http_device(device_id: str, pin: HttpDevicePin) -> Device:
    """Reload the pinned device row, recovering only an equivalent replacement."""
    if pin.pk is None:
        msg = f"Expected a pinned device primary key, got none for device_id={device_id!r}"
        raise serializers.ValidationError(msg)
    try:
        device = Device.objects.select_related("owner").get(pk=pin.pk)
    except Device.DoesNotExist:
        return _device_after_http_pin_gone(device_id, pin)
    if device.device_id != pin.device_id or device.device_id != device_id:
        if pin.created:
            return _device_after_http_pin_gone(device_id, pin)
        msg = (
            f"Expected device pk={pin.pk} device_id={pin.device_id!r} owner_id={pin.owner_id}, "
            f"got device_id={device.device_id!r} owner_id={device.owner_id}"
        )
        raise serializers.ValidationError(msg)
    if device.owner_id != pin.owner_id:
        msg = (
            f"Expected device pk={pin.pk} device_id={pin.device_id!r} owner_id={pin.owner_id}, "
            f"got device_id={device.device_id!r} owner_id={device.owner_id}"
        )
        raise serializers.ValidationError(msg)
    return device
