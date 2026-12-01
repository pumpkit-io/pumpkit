from typing import Any, Iterator
from unittest.mock import MagicMock

import pytest

from pumpkit.core.analytics import PostHogClient
from pumpkit.core.config import settings


def test_disabled_client_is_a_noop():
    client = PostHogClient()  # test env has POSTHOG_ENABLED=false
    assert client.enabled is False
    client.capture("evt", "user_1", {"a": 1})
    client.merge("anon-123", "user_1")
    client.identify("user_1", {"email": "a@example.com"})
    client.capture_exception(RuntimeError("boom"), properties={"error_id": "x"})
    client.shutdown()
    assert client.feature_enabled("flag", "user_1", default=True) is True


def test_capture_exception_swallows_sdk_errors():
    client = PostHogClient()
    sdk = MagicMock()
    sdk.capture_exception.side_effect = RuntimeError("sdk down")
    client._client = sdk
    client.capture_exception(ValueError("x"))
    sdk.capture_exception.assert_called_once()


def test_capture_and_merge_log_and_swallow_sdk_errors(caplog):
    client = PostHogClient()
    sdk = MagicMock()
    sdk.capture.side_effect = RuntimeError("sdk down")
    sdk.alias.side_effect = RuntimeError("sdk down")
    client._client = sdk

    client.capture("signed_up", "user_1", {"method": "x"})
    client.merge("anon-123", "user_1")

    sdk.capture.assert_called_once()
    sdk.alias.assert_called_once()
    assert "PostHog capture of signed_up failed" in caplog.text
    assert "PostHog merge failed" in caplog.text


@pytest.fixture
def enabled_client(monkeypatch) -> Iterator[tuple[PostHogClient, list[dict[str, Any]]]]:
    """An enabled client whose SDK hands each outgoing event to the list instead of sending it."""
    monkeypatch.setattr(settings, "POSTHOG_ENABLED", True)
    monkeypatch.setattr(settings, "POSTHOG_PROJECT_API_KEY", "phc_test")
    monkeypatch.setattr(settings, "POSTHOG_PERSONAL_API_KEY", None)
    monkeypatch.setattr(settings, "ENV", "prod")
    client = PostHogClient()
    assert client.client is not None
    sent: list[dict[str, Any]] = []
    client.client.before_send = lambda message: sent.append(message)
    yield client, sent
    client.shutdown()


def test_merge_joins_the_anonymous_id_to_the_user_tagged_with_env(enabled_client):
    client, sent = enabled_client

    client.merge("anon-123", "user_1")

    [message] = sent
    assert message["event"] == "$create_alias"
    assert message["distinct_id"] == "user_1"
    assert message["properties"]["distinct_id"] == "user_1"
    assert message["properties"]["alias"] == "anon-123"
    assert message["properties"]["env"] == "prod"
