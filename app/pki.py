"""
My Tracks adapter over the shared ``tiny_pki`` library.

Certificate crypto lives in `tiny-pki <https://github.com/the-hcma/tiny-pki>`_.
This module keeps only what is specific to My Tracks:

- issuance defaults (organization name, key size, 1-5 year validity presets);
- Fernet encryption of private keys at rest, keyed from Django's SECRET_KEY,
  still reading keys stored under tiny-pki's legacy key derivation;
- logging tiny-pki warnings instead of emitting them as Python warnings.

Rejected requests raise :class:`tiny_pki.TinyPkiError`, whose message is safe to
show to users.

Pure helpers (inspection, CRL, PKCS#12) are imported from ``tiny_pki`` directly
by callers.
"""

import logging
import threading
import warnings
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from typing import Literal

import tiny_pki
from cryptography.fernet import InvalidToken
from django.conf import settings
from tiny_pki import ALLOWED_KEY_SIZES, TinyPkiWarning
from tiny_pki import secrets as tiny_pki_secrets

logger = logging.getLogger(__name__)

__all__ = [
    "DEFAULT_CA_VALIDITY_DAYS",
    "DEFAULT_CERT_VALIDITY_DAYS",
    "DEFAULT_KEY_SIZE",
    "ISSUABLE_KEY_SIZES",
    "KEY_SIZE_HELP_TEXT",
    "MIN_KEY_SIZE",
    "VALIDITY_PRESETS",
    "ValidityChoice",
    "decrypt_private_key",
    "encrypt_private_key",
    "generate_ca_certificate",
    "generate_client_certificate",
    "generate_server_certificate",
    "max_leaf_validity_days",
    "reencrypt_private_key",
    "validity_choices",
]

DEFAULT_CA_VALIDITY_DAYS = 3650

DEFAULT_CERT_VALIDITY_DAYS = 1825

DEFAULT_KEY_SIZE = 4096

# The smallest RSA key this app issues. tiny-pki still accepts 2048 (and so do the library wrappers below, which
# tests use for speed), but the admin forms and API only offer sizes at or above this floor.
MIN_KEY_SIZE = 3072

ISSUABLE_KEY_SIZES: tuple[int, ...] = tuple(size for size in ALLOWED_KEY_SIZES if size >= MIN_KEY_SIZE)

KEY_SIZE_HELP_TEXT = f"RSA key size in bits ({', '.join(str(size) for size in ISSUABLE_KEY_SIZES)})"

ORGANIZATION_NAME = "My Tracks"


VALIDITY_PRESETS: list[tuple[int, str]] = [
    (365, "1 year"),
    (730, "2 years"),
    (1095, "3 years"),
    (1460, "4 years"),
    (1825, "5 years"),
]


@dataclass(frozen=True)
class ValidityChoice:
    """One entry of a certificate validity dropdown."""

    days: int
    label: str
    disabled: bool
    selected: bool


def max_leaf_validity_days(ca_cert_pem: bytes, *, kind: Literal["server", "client"]) -> int:
    """
    Return the longest validity (in days) the CA can sign for a ``kind`` leaf right now.

    Uses tiny-pki's ``allow_long_validity=True`` so the limit reflects the CA's
    remaining lifetime rather than platform caps. Returns 0 when the CA has expired
    or has less than a day left. The answer shrinks as the CA ages; do not cache it.
    """
    return tiny_pki.max_leaf_validity_days(ca_cert_pem, kind=kind, allow_long_validity=True)


def validity_choices(max_days: int, default_days: int = DEFAULT_CERT_VALIDITY_DAYS) -> list[ValidityChoice]:
    """
    Build the validity presets for a certificate form, clamped to ``max_days``.

    Presets longer than ``max_days`` are disabled. The selected entry is the longest
    enabled preset that does not exceed ``default_days``; nothing is selected when
    every preset is disabled.
    """
    selected_days = max((days for days, _ in VALIDITY_PRESETS if days <= min(default_days, max_days)), default=None)
    return [
        ValidityChoice(days=days, label=label, disabled=days > max_days, selected=days == selected_days)
        for days, label in VALIDITY_PRESETS
    ]


def decrypt_private_key(encrypted_data: bytes) -> bytes:
    """
    Decrypt a PEM-encoded private key from storage.

    Keys written before tiny-pki's HKDF key derivation use the legacy SHA-256
    derivation and are still read; ``reencrypt_pki`` rewrites them with HKDF.

    Raises:
        InvalidToken: If neither derivation of SECRET_KEY decrypts the data.
    """
    return _decrypt_any_derivation(encrypted_data, settings.SECRET_KEY)


def encrypt_private_key(pem_data: bytes) -> bytes:
    """Encrypt a PEM-encoded private key for storage at rest (HKDF-derived key)."""
    return tiny_pki_secrets.encrypt_private_key(pem_data, settings.SECRET_KEY)


def generate_ca_certificate(
    common_name: str = "My Tracks CA",
    validity_days: int = DEFAULT_CA_VALIDITY_DAYS,
    key_size: int = DEFAULT_KEY_SIZE,
) -> tuple[bytes, bytes]:
    """
    Generate a self-signed CA certificate and private key.

    Returns:
        Tuple of (certificate_pem, private_key_pem) as bytes.

    Raises:
        TinyPkiError: If tiny-pki rejects the request (e.g. key size, name).
    """
    with _tiny_pki_warnings_logged():
        return tiny_pki.generate_ca_certificate(
            common_name,
            organization_name=ORGANIZATION_NAME,
            validity_days=validity_days,
            key_size=key_size,
        )


def generate_client_certificate(
    ca_cert_pem: bytes,
    ca_key_pem: bytes,
    username: str,
    validity_days: int = DEFAULT_CERT_VALIDITY_DAYS,
    key_size: int = DEFAULT_KEY_SIZE,
) -> tuple[bytes, bytes]:
    """
    Generate a client certificate signed by the given CA.

    The username is the certificate's Common Name so the MQTT broker can map
    client certificates back to users. The organization is inherited from the CA.
    DN special characters (e.g. ``+``, which Django usernames allow) are accepted
    because the broker compares the CN attribute, not the escaped subject DN string.

    Returns:
        Tuple of (certificate_pem, private_key_pem) as bytes.

    Raises:
        TinyPkiError: If tiny-pki rejects the request (e.g. empty username,
            validity past the CA's expiry).
    """
    with _tiny_pki_warnings_logged():
        return tiny_pki.generate_client_certificate(
            ca_cert_pem,
            ca_key_pem,
            username,
            validity_days=validity_days,
            key_size=key_size,
            allow_long_validity=True,
            allow_dn_special_chars=True,
        )


def generate_server_certificate(
    ca_cert_pem: bytes,
    ca_key_pem: bytes,
    common_name: str,
    san_entries: list[str],
    validity_days: int = DEFAULT_CERT_VALIDITY_DAYS,
    key_size: int = DEFAULT_KEY_SIZE,
) -> tuple[bytes, bytes]:
    """
    Generate a server certificate signed by the given CA.

    SAN entries are normalized by tiny-pki, and a host-like Common Name missing
    from them is added (TLS clients ignore the CN).

    Returns:
        Tuple of (certificate_pem, private_key_pem) as bytes.

    Raises:
        TinyPkiError: If tiny-pki rejects the request (e.g. no or malformed
            SANs, validity past the CA's expiry).
    """
    with _tiny_pki_warnings_logged():
        return tiny_pki.generate_server_certificate(
            ca_cert_pem,
            ca_key_pem,
            common_name,
            san_entries,
            validity_days=validity_days,
            key_size=key_size,
            allow_long_validity=True,
        )


def reencrypt_private_key(encrypted_data: bytes, old_secret_key: str) -> bytes:
    """
    Decrypt with old_secret_key and re-encrypt with the current SECRET_KEY.

    Either key derivation of old_secret_key is accepted; the result always uses
    HKDF, so passing the current SECRET_KEY upgrades a legacy-derivation key.

    Raises:
        InvalidToken: If neither derivation of old_secret_key decrypts the data.
    """
    pem_data = _decrypt_any_derivation(encrypted_data, old_secret_key)
    return tiny_pki_secrets.encrypt_private_key(pem_data, settings.SECRET_KEY)


_WARNINGS_LOCK = threading.Lock()


def _decrypt_any_derivation(encrypted_data: bytes, secret: str) -> bytes:
    """Decrypt with the HKDF-derived key, falling back to the legacy SHA-256 derivation."""
    try:
        return tiny_pki_secrets.decrypt_private_key(encrypted_data, secret)
    except InvalidToken:
        return tiny_pki_secrets.decrypt_private_key(encrypted_data, secret, info=None)


@contextmanager
def _tiny_pki_warnings_logged() -> Iterator[None]:
    """
    Log TinyPkiWarning as one record per issuance; pass other warnings through.

    ``warnings.catch_warnings`` swaps process-global state, so overlapping
    issuances on different threads are serialized to keep captures intact.
    """
    with _WARNINGS_LOCK, warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always", TinyPkiWarning)
        yield
    pki_messages: list[str] = []
    for warning in caught:
        if issubclass(warning.category, TinyPkiWarning):
            pki_messages.append(str(warning.message))
        else:
            warnings.warn_explicit(warning.message, warning.category, warning.filename, warning.lineno)
    if pki_messages:
        logger.warning("Certificate issued with warnings: %s", "; ".join(pki_messages))
