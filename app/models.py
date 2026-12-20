"""
Database models for OwnTracks location tracking.

This module defines the data models for storing device information
and location data from OwnTracks clients.
"""

import logging
import uuid
from decimal import Decimal
from typing import Any, cast

from django.contrib.auth.models import User
from django.core.validators import MinValueValidator
from django.db import models
from django.db.models.signals import post_save
from django.dispatch import receiver

from app.pki import DEFAULT_KEY_SIZE, KEY_SIZE_HELP_TEXT

logger = logging.getLogger(__name__)


class Device(models.Model):
    """
    Represents a device (phone/tablet) running OwnTracks.

    Devices are uniquely identified by (owner, device_id) — two different users
    may have devices with the same device_id (e.g. both named "pixel7").
    """

    device_id = models.CharField(
        max_length=100, db_index=True, help_text="Device identifier sent by OwnTracks (unique per owner)"
    )
    name = models.CharField(max_length=200, blank=True, help_text="Friendly name for the device")
    created_at = models.DateTimeField(auto_now_add=True, help_text="When this device was first registered")
    last_seen = models.DateTimeField(
        auto_now=True, help_text="Last time any MQTT activity was received from this device"
    )
    last_location_at = models.DateTimeField(
        null=True, blank=True, help_text="Last time a GPS location update was received from this device"
    )
    last_lwt_at = models.DateTimeField(
        null=True,
        blank=True,
        help_text="Activity time of the latest MQTT disconnect stored for this device",
    )
    is_online = models.BooleanField(
        default=False,  # type: ignore[reportArgumentType]  # django-stubs issue
        help_text="Whether the device is currently connected via MQTT",
    )
    mqtt_user = models.CharField(
        max_length=100, blank=True, default="", help_text="OwnTracks MQTT user (from topic owntracks/{user}/{device})"
    )
    owner = models.ForeignKey(
        User,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="devices",
        help_text="Django user who owns this device (matched from mqtt_user)",
    )
    latest_location = models.ForeignKey(
        "Location",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="+",
        help_text="Most recent location row for this device (by report time, then fix time)",
    )

    class Meta:
        ordering = ["-last_seen"]
        verbose_name = "Device"
        verbose_name_plural = "Devices"
        constraints = [
            models.UniqueConstraint(
                fields=["owner", "device_id"],
                name="unique_device_id_per_owner",
            )
        ]

    def __str__(self) -> str:
        """Return string representation of the device."""
        if self.name:
            return f"{self.name} ({self.device_id})"
        return str(self.device_id)


class Location(models.Model):
    """
    Represents a single location data point from OwnTracks.

    Stores comprehensive location information including coordinates,
    accuracy, altitude, velocity, battery level, and connection type.
    """

    device = models.ForeignKey(
        Device, on_delete=models.CASCADE, related_name="locations", help_text="The device that reported this location"
    )

    # Core location data (required fields)
    latitude = models.DecimalField(
        max_digits=15, decimal_places=10, help_text="Latitude in decimal degrees (-90 to +90)"
    )
    longitude = models.DecimalField(
        max_digits=15, decimal_places=10, help_text="Longitude in decimal degrees (-180 to +180)"
    )
    timestamp = models.DateTimeField(
        db_index=True, help_text="Unix timestamp when location was recorded (from 'tst' field)"
    )

    # Optional location metadata
    accuracy = models.IntegerField(null=True, blank=True, help_text="Accuracy of location in meters (from 'acc' field)")
    altitude = models.IntegerField(
        null=True, blank=True, help_text="Altitude above sea level in meters (from 'alt' field)"
    )
    velocity = models.IntegerField(null=True, blank=True, help_text="Velocity/speed in km/h (from 'vel' field)")
    battery_level = models.IntegerField(null=True, blank=True, help_text="Battery percentage 0-100 (from 'batt' field)")

    # Connection type: w=WiFi, o=Offline, m=Mobile
    CONNECTION_TYPE_CHOICES = [
        ("w", "WiFi"),
        ("o", "Offline"),
        ("m", "Mobile"),
    ]
    connection_type = models.CharField(
        max_length=1,
        blank=True,
        choices=CONNECTION_TYPE_CHOICES,
        help_text="Connection type (from 'conn' field): w=WiFi, o=Offline, m=Mobile",
    )

    # Tracker ID (2-character display code from OwnTracks)
    tracker_id = models.CharField(
        max_length=10, blank=True, default="", help_text="OwnTracks tracker ID (from 'tid' field)"
    )

    # Client information
    ip_address = models.GenericIPAddressField(
        null=True, blank=True, help_text="IP address of the client that submitted this location"
    )

    RECEIVED_VIA_CHOICES = [
        ("http", "HTTP"),
        ("mqtt", "MQTT"),
    ]
    received_via = models.CharField(
        max_length=4,
        blank=True,
        default="",
        choices=RECEIVED_VIA_CHOICES,
        help_text="Transport used to receive this location: 'http' or 'mqtt'",
    )

    # Tracking metadata
    received_at = models.DateTimeField(auto_now_add=True, help_text="When the server received this location data")

    # Additional OwnTracks location fields (optional on wire)
    owntracks_message_id = models.CharField(
        max_length=64,
        blank=True,
        default="",
        help_text="OwnTracks message id (from '_id' field)",
    )
    owntracks_created_at = models.DateTimeField(
        null=True,
        blank=True,
        help_text="When OwnTracks built the message (from 'created_at' Unix field)",
    )
    trigger = models.CharField(
        max_length=10,
        blank=True,
        default="",
        help_text="Report trigger (from 't' field): p=ping, r=reportLocation response, u=manual, etc.",
    )
    battery_status = models.IntegerField(
        null=True,
        blank=True,
        help_text="Battery charging state (from 'bs' field)",
    )
    fix_source = models.CharField(
        max_length=20,
        blank=True,
        default="",
        help_text="Position source (from 'source' field): gps, network, fused, etc.",
    )
    vertical_accuracy = models.IntegerField(
        null=True,
        blank=True,
        help_text="Vertical accuracy in meters (from 'vac' field)",
    )
    course = models.IntegerField(
        null=True,
        blank=True,
        help_text="Course over ground in degrees (from 'cog' field)",
    )
    monitoring_mode = models.IntegerField(
        null=True,
        blank=True,
        help_text="OwnTracks monitoring mode (from 'm' field)",
    )
    wifi_bssid = models.CharField(
        max_length=32,
        blank=True,
        default="",
        help_text="WiFi BSSID when conn=w (from 'BSSID' field)",
    )
    wifi_ssid = models.CharField(
        max_length=64,
        blank=True,
        default="",
        help_text="WiFi SSID when conn=w (from 'SSID' field)",
    )
    in_regions = models.JSONField(
        null=True,
        blank=True,
        help_text="Geofence region names the device was inside (from 'inregions' field)",
    )

    class Meta:
        ordering = ["-timestamp"]
        verbose_name = "Location"
        verbose_name_plural = "Locations"
        indexes = [
            models.Index(fields=["device", "-timestamp"]),
            models.Index(fields=["-timestamp"]),
        ]

    def __str__(self) -> str:
        """Return string representation of the location."""
        return f"{self.device.device_id} @ ({self.latitude}, {self.longitude}) on {self.timestamp}"


class OwnTracksMessage(models.Model):
    """
    Stores all OwnTracks message types (status, lwt, transition, etc.).

    This model captures non-location messages from OwnTracks clients,
    storing the complete message payload for debugging and analysis.
    """

    device = models.ForeignKey(
        Device,
        on_delete=models.CASCADE,
        related_name="messages",
        null=True,
        blank=True,
        help_text="The device that sent this message (if identifiable)",
    )

    message_type = models.CharField(
        max_length=50, db_index=True, help_text="Type of OwnTracks message (status, lwt, transition, etc.)"
    )

    payload = models.JSONField(help_text="Complete message payload as JSON")

    ip_address = models.GenericIPAddressField(
        null=True, blank=True, help_text="IP address of the client that submitted this message"
    )

    received_at = models.DateTimeField(
        auto_now_add=True, db_index=True, help_text="When the server received this message"
    )

    class Meta:
        ordering = ["-received_at"]
        verbose_name = "OwnTracks Message"
        verbose_name_plural = "OwnTracks Messages"
        indexes = [
            models.Index(fields=["device", "-received_at"]),
            models.Index(fields=["message_type", "-received_at"]),
        ]

    def __str__(self) -> str:
        """Return string representation of the message."""
        device_str = self.device.device_id if self.device else "Unknown"
        return f"{device_str} - {self.message_type} at {self.received_at}"


class CertificateAuthority(models.Model):
    """
    Self-signed Certificate Authority for issuing server and client certificates.

    Only one CA may be active at a time (enforced by the is_active singleton pattern).
    Private keys are stored encrypted at rest using Fernet derived from SECRET_KEY.
    """

    certificate_pem = models.TextField(help_text="CA certificate in PEM format")
    encrypted_private_key = models.BinaryField(help_text="CA private key encrypted at rest (Fernet)")
    common_name = models.CharField(max_length=200, help_text="Subject Common Name of the CA certificate")
    fingerprint = models.CharField(max_length=100, help_text="SHA-256 fingerprint of the CA certificate")
    not_valid_before = models.DateTimeField(help_text="Certificate validity start")
    not_valid_after = models.DateTimeField(help_text="Certificate validity end")
    key_size = models.IntegerField(
        default=DEFAULT_KEY_SIZE,  # type: ignore[reportArgumentType]  # django-stubs issue
        help_text=KEY_SIZE_HELP_TEXT,
    )
    is_active = models.BooleanField(
        default=True,  # type: ignore[reportArgumentType]  # django-stubs issue
        help_text="Whether this is the current active CA (only one may be active)",
    )
    created_at = models.DateTimeField(auto_now_add=True, help_text="When this CA was generated")

    class Meta:
        ordering = ["-created_at"]
        verbose_name = "Certificate Authority"
        verbose_name_plural = "Certificate Authorities"

    def __str__(self) -> str:
        """Return string representation of the CA."""
        active = " (active)" if self.is_active else ""
        return f"{self.common_name}{active}"


class ServerCertificate(models.Model):
    """
    Server certificate for MQTT TLS, signed by an active CA.

    Only one server certificate may be active at a time
    (enforced by the is_active singleton pattern with history).
    Private keys are stored encrypted at rest using Fernet derived from SECRET_KEY.
    """

    issuing_ca = models.ForeignKey(
        CertificateAuthority,
        on_delete=models.CASCADE,
        related_name="server_certificates",
        help_text="The CA that signed this server certificate",
    )
    certificate_pem = models.TextField(help_text="Server certificate in PEM format")
    encrypted_private_key = models.BinaryField(help_text="Server private key encrypted at rest (Fernet)")
    common_name = models.CharField(max_length=200, help_text="Subject Common Name of the server certificate")
    fingerprint = models.CharField(max_length=100, help_text="SHA-256 fingerprint of the server certificate")
    san_entries = models.JSONField(default=list, help_text="Subject Alternative Names (IP addresses and DNS names)")
    key_size = models.IntegerField(
        default=DEFAULT_KEY_SIZE,  # type: ignore[reportArgumentType]  # django-stubs issue
        help_text=KEY_SIZE_HELP_TEXT,
    )
    not_valid_before = models.DateTimeField(help_text="Certificate validity start")
    not_valid_after = models.DateTimeField(help_text="Certificate validity end")
    is_active = models.BooleanField(
        default=True,  # type: ignore[reportArgumentType]  # django-stubs issue
        help_text="Whether this is the current active server certificate",
    )
    created_at = models.DateTimeField(auto_now_add=True, help_text="When this server certificate was generated")

    class Meta:
        ordering = ["-created_at"]
        verbose_name = "Server Certificate"
        verbose_name_plural = "Server Certificates"

    def __str__(self) -> str:
        """Return string representation of the server certificate."""
        active = " (active)" if self.is_active else ""
        return f"{self.common_name}{active}"


class ClientCertificate(models.Model):
    """
    Client certificate issued to a user, signed by the active CA.

    Used for MQTT TLS client authentication. The CN embeds the username
    so the broker can map certificates to users for topic ACL.
    """

    user = models.ForeignKey(
        User,
        on_delete=models.CASCADE,
        related_name="client_certificates",
        help_text="The user this certificate was issued to",
    )
    issuing_ca = models.ForeignKey(
        CertificateAuthority,
        on_delete=models.CASCADE,
        related_name="client_certificates",
        help_text="The CA that signed this client certificate",
    )
    certificate_pem = models.TextField(help_text="Client certificate in PEM format")
    encrypted_private_key = models.BinaryField(help_text="Client private key encrypted at rest (Fernet)")
    common_name = models.CharField(max_length=200, help_text="Subject Common Name (matches the username)")
    fingerprint = models.CharField(max_length=100, help_text="SHA-256 fingerprint of the client certificate")
    serial_number = models.CharField(max_length=100, help_text="Certificate serial number (hex)")
    key_size = models.IntegerField(
        default=DEFAULT_KEY_SIZE,  # type: ignore[reportArgumentType]
        help_text=KEY_SIZE_HELP_TEXT,
    )
    not_valid_before = models.DateTimeField(help_text="Certificate validity start")
    not_valid_after = models.DateTimeField(help_text="Certificate validity end")
    is_active = models.BooleanField(
        default=True,  # type: ignore[reportArgumentType]
        help_text="Whether this certificate is currently active",
    )
    revoked = models.BooleanField(
        default=False,  # type: ignore[reportArgumentType]
        help_text="Whether this certificate has been revoked",
    )
    revoked_at = models.DateTimeField(null=True, blank=True, help_text="When this certificate was revoked")
    created_at = models.DateTimeField(auto_now_add=True, help_text="When this certificate was issued")

    class Meta:
        ordering = ["-created_at"]
        verbose_name = "Client Certificate"
        verbose_name_plural = "Client Certificates"

    def __str__(self) -> str:
        """Return string representation of the client certificate."""
        status_label = ""
        if self.revoked:
            status_label = " (revoked)"
        elif self.is_active:
            status_label = " (active)"
        return f"{self.common_name}{status_label}"


class UserProfile(models.Model):
    """
    Extended profile for users.

    Stores per-user settings beyond what the built-in User model provides.
    Automatically created when a new User is created via the post_save signal.
    """

    user = models.OneToOneField(
        User, on_delete=models.CASCADE, related_name="profile", help_text="The user this profile belongs to"
    )
    home_latitude = models.DecimalField(
        max_digits=15,
        decimal_places=10,
        null=True,
        blank=True,
        help_text="Home location latitude — default map center for geofence creation",
    )
    home_longitude = models.DecimalField(
        max_digits=15,
        decimal_places=10,
        null=True,
        blank=True,
        help_text="Home location longitude — default map center for geofence creation",
    )
    home_label = models.CharField(max_length=100, default="Home", help_text="Display label for the home location pin")
    created_at = models.DateTimeField(auto_now_add=True, help_text="When this profile was created")
    updated_at = models.DateTimeField(auto_now=True, help_text="When this profile was last updated")

    class Meta:
        verbose_name = "User Profile"
        verbose_name_plural = "User Profiles"

    def __str__(self) -> str:
        """Return string representation of the profile."""
        return f"Profile for {self.user.username}"


class Waypoint(models.Model):
    """
    Server-side record of a geofence region for a user.

    Each waypoint is a circular region identified by a stable UUID (rid) that
    matches the OwnTracks region ID. The server can push waypoints to devices
    via CommandPublisher.set_waypoints().
    """

    user = models.ForeignKey(
        User, on_delete=models.CASCADE, related_name="waypoints", help_text="User who owns this geofence"
    )
    label = models.CharField(max_length=200, help_text="Display name for this geofence (maps to OwnTracks 'desc')")
    latitude = models.DecimalField(max_digits=15, decimal_places=10, help_text="Center latitude of the geofence circle")
    longitude = models.DecimalField(
        max_digits=15, decimal_places=10, help_text="Center longitude of the geofence circle"
    )
    radius = models.IntegerField(
        default=100,  # type: ignore[reportArgumentType]
        help_text="Radius of the geofence circle in metres",
    )
    rid = models.CharField(
        max_length=36,
        unique=True,
        help_text="Content-derived UUID5 (owner + desc + lat + lon + rad); same content always yields the same rid",
    )
    is_active = models.BooleanField(
        default=True,  # type: ignore[reportArgumentType]
        help_text="Whether this waypoint is active",
    )
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["label"]
        verbose_name = "Waypoint"
        verbose_name_plural = "Waypoints"
        indexes = [
            models.Index(fields=["user", "is_active"]),
        ]

    def save(self, *args: Any, **kwargs: Any) -> None:
        if not self.rid:
            self.rid = str(uuid.uuid4())
        super().save(*args, **kwargs)

    def __str__(self) -> str:
        return f"{self.label} ({self.user.username})"

    def as_device_sync_row(self) -> dict[str, Any]:
        """
        Build one OwnTracks waypoint row for setWaypoints device sync.

        Matches the payload shape produced by the geofences 'sync to device'
        flow (desc, lat, lon, rad, tst).
        """
        # Decimal at runtime; pyright needs cast for float(lat/lon).
        return {
            "desc": self.label,
            "lat": float(cast(Decimal, self.latitude)),
            "lon": float(cast(Decimal, self.longitude)),
            "rad": self.radius,
            "tst": int(self.updated_at.timestamp()),
        }


class Transition(models.Model):
    """
    Persisted enter/leave event fired when a device crosses a geofence boundary.

    Matches the OwnTracks '_type: transition' message. The waypoint FK is
    populated by matching rid to an existing Waypoint; stays null if no
    server-side waypoint exists for that rid.
    """

    ENTER = "enter"
    LEAVE = "leave"
    EVENT_CHOICES = [
        (ENTER, "Enter"),
        (LEAVE, "Leave"),
    ]

    device = models.ForeignKey(
        Device, on_delete=models.CASCADE, related_name="transitions", help_text="Device that fired this transition"
    )
    waypoint = models.ForeignKey(
        Waypoint,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="transitions",
        help_text="Matched server-side waypoint (null if rid has no server record)",
    )
    event = models.CharField(max_length=10, choices=EVENT_CHOICES, help_text="'enter' or 'leave'")
    region_id = models.CharField(max_length=36, help_text="OwnTracks rid from the transition message")
    description = models.CharField(max_length=200, blank=True, help_text="OwnTracks desc from the transition message")
    timestamp = models.DateTimeField(help_text="When the transition occurred on the device (tst)")
    latitude = models.DecimalField(
        max_digits=15, decimal_places=10, null=True, blank=True, help_text="Device latitude at transition time"
    )
    longitude = models.DecimalField(
        max_digits=15, decimal_places=10, null=True, blank=True, help_text="Device longitude at transition time"
    )
    accuracy = models.IntegerField(null=True, blank=True, help_text="Location accuracy in metres at transition time")
    received_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-timestamp"]
        verbose_name = "Transition"
        verbose_name_plural = "Transitions"
        indexes = [
            models.Index(fields=["device", "-timestamp"]),
            models.Index(fields=["waypoint", "-timestamp"]),
        ]

    def __str__(self) -> str:
        return f"{self.device.device_id} {self.event} {self.description} @ {self.timestamp}"


class SmtpConfig(models.Model):
    """
    Singleton SMTP configuration for outgoing email notifications.

    Only one row ever exists (pk=1, enforced by save()). Use SmtpConfig.get()
    to retrieve it; returns None when SMTP has not been configured yet.
    """

    host = models.CharField(max_length=255, help_text="SMTP server hostname")
    port = models.PositiveIntegerField(
        default=587,  # type: ignore[reportArgumentType]
        help_text="SMTP port (587 for STARTTLS, 465 for SSL)",
    )
    username = models.CharField(max_length=255, blank=True)
    encrypted_password = models.BinaryField(
        blank=True,
        default=b"",
        help_text="SMTP password encrypted at rest (Fernet/SECRET_KEY)",
    )
    use_tls = models.BooleanField(default=True, help_text="Use STARTTLS")  # type: ignore[reportArgumentType]
    use_ssl = models.BooleanField(
        default=False,  # type: ignore[reportArgumentType]
        help_text="Use implicit SSL (port 465)",
    )
    from_address = models.EmailField(help_text="Bare envelope From address for outgoing emails")
    from_display_name = models.CharField(
        max_length=255,
        blank=True,
        default="",
        help_text="Display name shown in the From header. Leave blank to use My Tracks (<host>).",
    )
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        verbose_name = "SMTP configuration"

    def __str__(self) -> str:
        return f"SMTP {self.host}:{self.port}"

    def save(self, *args: Any, **kwargs: Any) -> None:
        """Enforce singleton by always writing to pk=1."""
        self.pk = 1
        super().save(*args, **kwargs)

    @classmethod
    def get(cls) -> "SmtpConfig | None":
        """Return the singleton config, or None if SMTP has not been configured."""
        return cls.objects.filter(pk=1).first()


class DomestiBotConfig(models.Model):
    """
    Singleton domesti-bot integration settings (pairing, relay URLs, webhook log).

    Pairing is initiated by domesti-bot; my-tracks stores the API key and ingest URL.
    """

    domesti_base_url = models.CharField(
        max_length=500,
        blank=True,
        default="",
        help_text="domesti-bot HTTP origin (reference and URL building)",
    )
    user_location_test_url = models.CharField(
        max_length=500,
        blank=True,
        default="",
        help_text="URL where my-tracks POSTs synthetic test location updates (not live ingest)",
    )
    user_location_update_url = models.CharField(
        max_length=500,
        blank=True,
        default="",
        help_text="URL where my-tracks POSTs live user location updates",
    )
    encrypted_api_key = models.BinaryField(
        blank=True,
        default=b"",
        help_text="domesti-bot API key encrypted at rest (Fernet/SECRET_KEY)",
    )
    paired_at = models.DateTimeField(
        null=True,
        blank=True,
        help_text="When domesti-bot last completed pairing",
    )
    protocol_version = models.PositiveSmallIntegerField(
        default=1,  # type: ignore[reportArgumentType]
        help_text="Relay key protocol: 1 shares one reversible key, 2 keeps a verifier-only outbound key",
    )
    outbound_key_verifier = models.CharField(
        max_length=64,
        blank=True,
        default="",
        help_text="Protocol 2: keyed HMAC-SHA-256 (hex) of the key domesti-bot presents to my-tracks",
    )
    previous_outbound_key_verifier = models.CharField(
        max_length=64,
        blank=True,
        default="",
        help_text="Protocol 2: the previous outbound verifier, accepted until previous_outbound_key_expires_at",
    )
    previous_outbound_key_expires_at = models.DateTimeField(
        null=True,
        blank=True,
        help_text="When the previous outbound verifier stops being accepted",
    )
    pending_pairing = models.JSONField(
        default=dict,
        blank=True,
        help_text="Protocol 2: a staged pairing (id, expiry, encrypted inbound key, outbound verifier, URLs)",
    )
    activated_pairing_id = models.CharField(
        max_length=64,
        blank=True,
        default="",
        help_text="Protocol 2: id of the pairing that last became active (activation is idempotent per id)",
    )
    location_updates_enabled = models.BooleanField(
        default=False,  # type: ignore[reportArgumentType]
        help_text="When enabled, POST each saved location to domesti-bot",
    )
    remote_request_location_enabled = models.BooleanField(
        default=False,  # type: ignore[reportArgumentType]
        help_text="When enabled, accept domesti-bot relay API key on request-location endpoint",
    )
    location_request_device_cooldown_seconds = models.PositiveIntegerField(
        default=2,  # type: ignore[reportArgumentType]
        validators=[MinValueValidator(1)],
        help_text="Minimum seconds between reportLocation requests for the same device (device endpoint)",
    )
    location_request_user_cooldown_seconds = models.PositiveIntegerField(
        default=30,  # type: ignore[reportArgumentType]
        validators=[MinValueValidator(1)],
        help_text="Minimum seconds between all-device reportLocation fan-out requests for the same user",
    )
    recent_webhook_log = models.JSONField(
        default=list,
        blank=True,
        help_text="Ring buffer of the five most recent webhook delivery attempts",
    )
    last_relayed_location_by_user = models.JSONField(
        default=dict,
        blank=True,
        help_text="Per-user fingerprint of the last live location successfully relayed to domesti-bot",
    )
    last_location_request_at_by_user = models.JSONField(
        default=dict,
        blank=True,
        help_text="Per-user ISO timestamp of the last domesti-bot reportLocation request",
    )
    last_location_request_at_by_device = models.JSONField(
        default=dict,
        blank=True,
        help_text="Per-device ISO timestamp of the last domesti-bot reportLocation request (mqtt_user/device_id key)",
    )
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        verbose_name = "domesti-bot configuration"

    def __str__(self) -> str:
        return "domesti-bot config (paired)" if self.is_paired else "domesti-bot config (not paired)"

    def save(self, *args: Any, **kwargs: Any) -> None:
        """Enforce singleton by always writing to pk=1."""
        self.pk = 1
        super().save(*args, **kwargs)

    @classmethod
    def get_solo(cls) -> "DomestiBotConfig":
        """Return the singleton row, creating an empty one if missing."""
        obj, _ = cls.objects.get_or_create(pk=1)
        return obj

    @property
    def api_key_configured(self) -> bool:
        return bool(self.encrypted_api_key)

    @property
    def is_paired(self) -> bool:
        return self.paired_at is not None and self.api_key_configured

    def set_api_key(self, raw: str) -> None:
        from app.domesti_bot import encrypt_api_key

        self.encrypted_api_key = encrypt_api_key(raw)

    def get_api_key(self) -> str | None:
        if not self.encrypted_api_key:
            return None
        from app.domesti_bot import decrypt_api_key

        return decrypt_api_key(cast(bytes, self.encrypted_api_key))

    def outbound_key_matches(self, presented: str) -> bool:
        """Does ``presented`` authenticate domesti-bot's requests to my-tracks (the active outbound key)?

        Protocol 2 compares keyed verifiers (the current one, and the previous one until it expires);
        protocol 1 compares against the single shared key.
        """
        from django.utils import timezone

        from app.domesti_bot_auth import relay_api_keys_match
        from app.domesti_relay_keys import PROTOCOL_VERSION_SPLIT, verifier_matches

        if self.protocol_version >= PROTOCOL_VERSION_SPLIT:
            if verifier_matches(presented, str(self.outbound_key_verifier)):
                return True
            expires = self.previous_outbound_key_expires_at
            return bool(
                self.previous_outbound_key_verifier
                and expires is not None
                and expires > timezone.now()
                and verifier_matches(presented, str(self.previous_outbound_key_verifier))
            )
        stored = self.get_api_key()
        return bool(stored) and relay_api_keys_match(presented, cast(str, stored))

    def pending_outbound_key_matches(self, presented: str, pairing_id: str) -> bool:
        """Does ``presented`` match the staged outbound key of the live pending pairing ``pairing_id``?"""
        from app.domesti_relay_keys import pending_pairing_is_live, text_equal, verifier_matches

        pending = cast(dict[str, Any], self.pending_pairing or {})
        return (
            bool(pairing_id)
            and pending_pairing_is_live(pending)
            and text_equal(str(pending.get("pairing_id", "")), pairing_id)
            and verifier_matches(presented, str(pending.get("outbound_key_verifier", "")))
        )


class LocationQualitySettings(models.Model):
    """
    Singleton: optional GPS accuracy gate for path rendering and geofence logic.

    When ``filter_accuracy_enabled`` is true, any Location with a known
    ``accuracy`` value strictly greater than ``minimum_accuracy_meters`` is ignored
    when choosing the latest location reading for server-side geofence state (and the web UI
    excludes those points from live/historic polylines). Rows with null
    accuracy are always treated as passing the gate.
    """

    filter_accuracy_enabled = models.BooleanField(
        default=False,  # type: ignore[reportArgumentType]
        help_text="When enabled, ignore location readings whose reported accuracy exceeds minimum_accuracy_meters.",
    )
    minimum_accuracy_meters = models.PositiveIntegerField(
        default=100,  # type: ignore[reportArgumentType]
        help_text=(
            "Minimum accuracy (meters): use a reading only if accuracy is unknown or "
            "≤ this value (discard when reported accuracy is greater than this)."
        ),
    )

    class Meta:
        verbose_name = "Location quality settings"

    def save(self, *args: Any, **kwargs: Any) -> None:
        """Enforce singleton by always writing to pk=1."""
        self.pk = 1
        super().save(*args, **kwargs)

    @classmethod
    def get_solo(cls) -> "LocationQualitySettings":
        """Return the singleton row, creating defaults if missing."""
        obj, _ = cls.objects.get_or_create(pk=1)
        return obj


class TransitionAction(models.Model):
    """
    Rule that triggers an email when a geofence transition fires.

    Belongs to a user and optionally a specific Waypoint (null = any geofence).
    The event field controls which direction triggers the rule.
    """

    ENTER = "enter"
    LEAVE = "leave"
    ANY = "any"
    EVENT_CHOICES = [
        (ENTER, "Enter"),
        (LEAVE, "Leave"),
        (ANY, "Either"),
    ]

    ACTION_EMAIL = "email"
    ACTION_CHOICES = [
        (ACTION_EMAIL, "Email"),
    ]

    user = models.ForeignKey(
        User,
        on_delete=models.CASCADE,
        related_name="transition_actions",
    )
    waypoint = models.ForeignKey(
        Waypoint,
        on_delete=models.CASCADE,
        null=True,
        blank=True,
        related_name="actions",
        help_text="Target waypoint; null means 'any geofence'",
    )
    event = models.CharField(
        max_length=10,
        choices=EVENT_CHOICES,
        default=ANY,
        help_text="'enter', 'leave', or 'any'",
    )
    action_type = models.CharField(
        max_length=20,
        choices=ACTION_CHOICES,
        default=ACTION_EMAIL,
    )
    email_address = models.EmailField(
        help_text="Recipient email address for the notification",
    )
    is_active = models.BooleanField(
        default=True,  # type: ignore[reportArgumentType]
        help_text="Whether this rule is currently active",
    )
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["waypoint__label", "event"]
        verbose_name = "Transition Action"
        verbose_name_plural = "Transition Actions"
        indexes = [
            models.Index(fields=["user", "is_active"], name="ta_user_active_idx"),
        ]

    def __str__(self) -> str:
        wp_label = self.waypoint.label if self.waypoint else "Any"
        return f"{self.user.username}: {wp_label} {self.event} → {self.email_address}"


class FriendRequest(models.Model):
    """A directional friend request between two users."""

    PENDING = "pending"
    ACCEPTED = "accepted"
    DECLINED = "declined"
    STATUS_CHOICES = [
        (PENDING, "Pending"),
        (ACCEPTED, "Accepted"),
        (DECLINED, "Declined"),
    ]

    from_user = models.ForeignKey(User, on_delete=models.CASCADE, related_name="sent_requests")
    to_user = models.ForeignKey(User, on_delete=models.CASCADE, related_name="received_requests")
    status = models.CharField(max_length=10, choices=STATUS_CHOICES, default=PENDING)
    auto_accept_reciprocal = models.BooleanField(
        default=False,  # type: ignore[reportArgumentType]
        help_text="Sender pre-authorizes accepting a reciprocal request from the target user.",
    )
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        unique_together = ("from_user", "to_user")
        ordering = ["-created_at"]

    def __str__(self) -> str:
        return f"FriendRequest({self.from_user} -> {self.to_user}, {self.status})"


class DeviceShare(models.Model):
    """A grant allowing one user to see another user's device location."""

    device = models.ForeignKey(Device, on_delete=models.CASCADE, related_name="shares")
    shared_with = models.ForeignKey(User, on_delete=models.CASCADE, related_name="device_shares_received")
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        unique_together = ("device", "shared_with")
        ordering = ["-created_at"]

    def __str__(self) -> str:
        return f"DeviceShare({self.device.device_id} -> {self.shared_with})"


@receiver(post_save, sender=User)
def create_user_profile(sender: type[User], instance: User, created: bool, **kwargs: Any) -> None:
    """Auto-create a UserProfile whenever a new User is created."""
    if created:
        role = "admin" if instance.is_staff else "user"
        logger.info("New user created: '%s' (role=%s, email='%s')", instance.username, role, instance.email or "")
        UserProfile.objects.create(user=instance)


@receiver(post_save, sender=ServerCertificate)
def reload_tls_on_server_cert(
    sender: type[ServerCertificate],
    instance: ServerCertificate,
    **kwargs: Any,
) -> None:
    """Hot-reload MQTT TLS when a new server certificate is activated."""
    if not instance.is_active:
        return
    from app.apps import trigger_tls_reload

    trigger_tls_reload(
        reason=f"new server certificate activated (CN={instance.common_name}, fingerprint={instance.fingerprint})"
    )


@receiver(post_save, sender=ClientCertificate)
def reload_tls_on_client_cert_revoked(
    sender: type[ClientCertificate],
    instance: ClientCertificate,
    **kwargs: Any,
) -> None:
    """Hot-reload MQTT TLS when a client certificate is revoked (CRL update)."""
    if not instance.revoked:
        return
    from app.apps import trigger_tls_reload

    trigger_tls_reload(
        reason=f"client certificate revoked (CN={instance.common_name}, serial={instance.serial_number})"
    )
