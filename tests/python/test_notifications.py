"""Tests for SMTP backend construction and message delivery in app.notifications."""

import random
import socket
import warnings
from email.utils import parseaddr
from unittest.mock import MagicMock, patch

import pytest
from django.conf import settings
from django.contrib.auth.models import User
from django.core.mail import InvalidMailer
from django.test import override_settings
from django.utils.deprecation import RemovedInDjango70Warning
from hamcrest import assert_that, calling, contains_string, equal_to, has_length, is_, not_none, raises

from app.models import FriendRequest, SmtpConfig
from app.notifications import (
    SMTP_MAILER_ALIAS,
    _build_email,
    build_smtp_backend,
    default_from_display_name,
    send_friend_request_email,
    send_test_email,
    send_test_email_via_backend,
)


def test_build_email_blank_from_address_keeps_django_default_envelope() -> None:
    with override_settings(PUBLIC_DOMAIN="tracks.example.com"):
        msg = _build_email(
            subject="[my-tracks] test",
            body="hello",
            to=["out@example.com"],
            from_email="",
            from_display_name="Garage Tracks",
        )

    display_name, envelope = parseaddr(msg.from_email)
    assert_that(display_name, equal_to("Garage Tracks"))
    assert_that(envelope, equal_to(str(settings.DEFAULT_FROM_EMAIL)))
    backend = build_smtp_backend(
        host="smtp.example.com",
        port=587,
        username="",
        password="",
        use_tls=True,
        use_ssl=False,
    )
    assert_that(backend.prep_address(msg.from_email), equal_to(str(settings.DEFAULT_FROM_EMAIL)))


def test_build_email_blank_from_address_parses_default_from_email_display_name() -> None:
    with override_settings(
        DEFAULT_FROM_EMAIL="Robot <noreply@example.com>",
        PUBLIC_DOMAIN="tracks.example.com",
    ):
        msg = _build_email(
            subject="[my-tracks] test",
            body="hello",
            to=["out@example.com"],
            from_email="",
            from_display_name="Garage Tracks",
        )

    display_name, envelope = parseaddr(msg.from_email)
    assert_that(display_name, equal_to("Garage Tracks"))
    assert_that(envelope, equal_to("noreply@example.com"))
    backend = build_smtp_backend(
        host="smtp.example.com",
        port=587,
        username="",
        password="",
        use_tls=True,
        use_ssl=False,
    )
    assert_that(backend.prep_address(msg.from_email), equal_to("noreply@example.com"))


def test_build_email_defaults_display_name_when_unset() -> None:
    with override_settings(PUBLIC_DOMAIN="tracks.example.com"):
        msg = _build_email(
            subject="[my-tracks] test",
            body="hello",
            to=["out@example.com"],
            from_email="noreply@example.com",
        )

    display_name, envelope = parseaddr(msg.from_email)
    assert_that(display_name, equal_to("My Tracks (tracks.example.com)"))
    assert_that(envelope, equal_to("noreply@example.com"))


def test_build_email_from_header_roundtrip_random_display_names() -> None:
    rng = random.Random(1490)
    alphabet = "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789 -_"
    with override_settings(PUBLIC_DOMAIN="tracks.example.com"):
        for _ in range(25):
            display_name = "".join(rng.choice(alphabet) for _ in range(rng.randint(1, 40))).strip() or "Tracks"
            local = "".join(rng.choice("abcdefghijklmnopqrstuvwxyz") for _ in range(rng.randint(3, 12)))
            envelope = f"{local}@example.com"
            msg = _build_email(
                subject="[my-tracks] random",
                body="body",
                to=["out@example.com"],
                from_email=envelope,
                from_display_name=display_name,
            )
            parsed_name, parsed_envelope = parseaddr(msg.from_email)
            assert_that(parsed_name, equal_to(display_name))
            assert_that(parsed_envelope, equal_to(envelope))
            backend = build_smtp_backend(
                host="smtp.example.com",
                port=587,
                username="",
                password="",
                use_tls=True,
                use_ssl=False,
            )
            assert_that(backend.prep_address(msg.from_email), equal_to(envelope))


def test_build_email_idna_encodes_unicode_from_domain() -> None:
    msg = _build_email(
        subject="[my-tracks] test",
        body="hello",
        to=["out@example.com"],
        from_email="noreply@bücher.example",
        from_display_name="Garage Tracks",
    )

    display_name, envelope = parseaddr(msg.from_email)
    assert_that(display_name, equal_to("Garage Tracks"))
    assert_that(envelope, equal_to("noreply@xn--bcher-kva.example"))
    backend = build_smtp_backend(
        host="smtp.example.com",
        port=587,
        username="",
        password="",
        use_tls=True,
        use_ssl=False,
    )
    assert_that(backend.prep_address(msg.from_email), equal_to("noreply@xn--bcher-kva.example"))


def test_build_email_sets_display_name_from_and_bare_envelope() -> None:
    with override_settings(PUBLIC_DOMAIN="tracks.example.com"):
        msg = _build_email(
            subject="[my-tracks] test",
            body="hello",
            to=["out@example.com"],
            from_email="noreply@example.com",
            from_display_name="Garage Tracks",
        )

    display_name, envelope = parseaddr(msg.from_email)
    assert_that(display_name, equal_to("Garage Tracks"))
    assert_that(envelope, equal_to("noreply@example.com"))
    backend = build_smtp_backend(
        host="smtp.example.com",
        port=587,
        username="",
        password="",
        use_tls=True,
        use_ssl=False,
    )
    assert_that(backend.prep_address(msg.from_email), equal_to("noreply@example.com"))
    assert_that(msg.message()["From"], contains_string("noreply@example.com"))
    assert_that(str(msg.message()["From"]), contains_string("Garage Tracks"))


def test_build_smtp_backend_uses_explicit_options_without_deprecation_warning() -> None:
    with warnings.catch_warnings():
        warnings.simplefilter("error", RemovedInDjango70Warning)
        backend = build_smtp_backend(
            host="smtp.example.com",
            port=587,
            username="user",
            password="secret",
            use_tls=True,
            use_ssl=False,
        )

    assert_that(backend.alias, equal_to(SMTP_MAILER_ALIAS))
    assert_that(backend.host, equal_to("smtp.example.com"))
    assert_that(backend.port, equal_to(587))
    assert_that(backend.username, equal_to("user"))
    assert_that(backend.password, equal_to("secret"))
    assert_that(backend.use_tls, is_(True))
    assert_that(backend.use_ssl, is_(False))
    assert_that(backend.timeout, equal_to(10))


def test_build_smtp_backend_rejects_tls_and_ssl_together() -> None:
    assert_that(
        calling(build_smtp_backend).with_args(
            host="smtp.example.com", port=587, username="", password="", use_tls=True, use_ssl=True
        ),
        raises(InvalidMailer),
    )


def test_default_from_display_name_falls_back_to_hostname() -> None:
    with override_settings(PUBLIC_DOMAIN=""):
        assert_that(default_from_display_name(), equal_to(f"My Tracks ({socket.gethostname().strip()})"))


def test_default_from_display_name_uses_public_domain() -> None:
    with override_settings(PUBLIC_DOMAIN="tracks.example.com"):
        assert_that(default_from_display_name(), equal_to("My Tracks (tracks.example.com)"))


@pytest.mark.django_db
def test_send_friend_request_email_uses_saved_display_name() -> None:
    sender = User.objects.create_user(username="alice", password="pass", email="alice@example.com")
    recipient = User.objects.create_user(username="bob", password="pass", email="bob@example.com")
    friend_request = FriendRequest.objects.create(from_user=sender, to_user=recipient)
    SmtpConfig(
        host="smtp.example.com",
        port=587,
        from_address="noreply@example.com",
        from_display_name="Saved Tracks",
    ).save()
    backend = MagicMock()
    with patch("app.notifications.get_smtp_backend", return_value=backend):
        send_friend_request_email(friend_request)
    (messages,) = backend.send_messages.call_args.args
    display_name, envelope = parseaddr(messages[0].from_email)
    assert_that(display_name, equal_to("Saved Tracks"))
    assert_that(envelope, equal_to("noreply@example.com"))


@pytest.mark.django_db
def test_send_test_email_uses_saved_display_name() -> None:
    config = SmtpConfig(
        host="smtp.example.com",
        port=587,
        from_address="noreply@example.com",
        from_display_name="Saved Tracks",
    )
    config.save()
    backend = MagicMock()
    with patch("app.notifications.get_smtp_backend", return_value=backend):
        send_test_email("out@example.com", config)
    (messages,) = backend.send_messages.call_args.args
    display_name, envelope = parseaddr(messages[0].from_email)
    assert_that(display_name, equal_to("Saved Tracks"))
    assert_that(envelope, equal_to("noreply@example.com"))
    smtp_backend = build_smtp_backend(
        host="smtp.example.com",
        port=587,
        username="",
        password="",
        use_tls=True,
        use_ssl=False,
    )
    assert_that(smtp_backend.prep_address(messages[0].from_email), equal_to("noreply@example.com"))


def test_send_test_email_via_backend_sends_through_backend_without_deprecation_warning() -> None:
    backend = MagicMock()

    with warnings.catch_warnings():
        warnings.simplefilter("error", RemovedInDjango70Warning)
        send_test_email_via_backend("out@example.com", backend, "noreply@my-tracks")

    backend.send_messages.assert_called_once()
    (messages,) = backend.send_messages.call_args.args
    assert_that(messages, has_length(1))
    assert_that(messages[0].to, equal_to(["out@example.com"]))
    display_name, envelope = parseaddr(messages[0].from_email)
    assert_that(envelope, equal_to("noreply@my-tracks"))
    assert_that(display_name, contains_string("My Tracks"))
    assert_that(messages[0], is_(not_none()))
