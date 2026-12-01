from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Mapping, Optional

from posthog import Posthog

from pumpkit.core.config import settings
from pumpkit.core.logging import logger


class PostHogClient:
    """Async-safe wrapper around the PostHog Python SDK.

    The Personal API Key enables local flag evaluation, so `feature_enabled()` never blocks on the network.
    """

    def __init__(self) -> None:
        self._client: Optional[Posthog] = None
        self._enabled = settings.POSTHOG_ENABLED and settings.is_posthog_configured()
        if not self._enabled:
            logger.info("PostHog disabled (POSTHOG_ENABLED=false or missing project key)")
            return

        client = Posthog(
            project_api_key=settings.POSTHOG_PROJECT_API_KEY or "",
            host=settings.POSTHOG_HOST,
            personal_api_key=settings.POSTHOG_PERSONAL_API_KEY or None,
        )
        # One PostHog project hosts every environment; the tag keeps product metrics apart.
        client.super_properties = {"env": settings.ENV}
        self._client = client

    @property
    def enabled(self) -> bool:
        return self._enabled

    @property
    def client(self) -> Optional[Posthog]:
        return self._client

    def capture(
        self,
        event: str,
        distinct_id: str,
        properties: Optional[Mapping[str, Any]] = None,
    ) -> None:
        if not self._client:
            return
        try:
            self._client.capture(
                distinct_id=distinct_id,
                event=event,
                properties=dict(properties) if properties else None,
            )
        except Exception:
            # Callers capture after committing, so never raise; the SDK re-raises in debug mode.
            logger.exception("PostHog capture of %s failed", event)

    def identify(
        self,
        distinct_id: str,
        properties: Optional[Mapping[str, Any]] = None,
    ) -> None:
        """Set person properties for a known user.

        SDK v7 removed `identify()`; `set()` suffices because the server has no anonymous sessions to merge.
        """
        if not self._client:
            return
        self._client.set(
            distinct_id=distinct_id,
            properties=dict(properties) if properties else None,
        )

    def merge(self, anonymous_id: str, user_id: str) -> None:
        """Make a browser's anonymous ID and a User ID one person in PostHog.

        Sent as `$create_alias` from the User ID with the anonymous ID as `alias`; a server `$identify` only sets properties.
        PostHog refuses the merge when the anonymous ID was itself identified before.
        """
        if not self._client:
            return
        try:
            self._client.alias(previous_id=user_id, distinct_id=anonymous_id)
        except Exception:
            logger.exception("PostHog merge failed")

    def feature_enabled(
        self,
        key: str,
        distinct_id: str,
        *,
        default: bool = False,
        person_properties: Optional[Mapping[str, Any]] = None,
    ) -> bool:
        if not self._client:
            return default
        try:
            result = self._client.feature_enabled(
                key,
                distinct_id,
                person_properties=dict(person_properties) if person_properties else None,
            )
        except Exception:
            # Never fail a request because PostHog had a hiccup.
            logger.exception("PostHog feature flag eval failed for key=%s", key)
            return default
        return bool(result) if result is not None else default

    def capture_exception(
        self,
        exc: BaseException,
        *,
        distinct_id: Optional[str] = None,
        properties: Optional[Mapping[str, Any]] = None,
    ) -> None:
        if not self._client:
            return
        try:
            self._client.capture_exception(
                exc,
                distinct_id=distinct_id,
                properties=dict(properties) if properties else None,
            )
        except Exception:
            logger.exception("PostHog capture_exception failed")

    def shutdown(self) -> None:
        """Flush buffered events and stop background threads. Idempotent."""
        if not self._client:
            return
        try:
            self._client.shutdown()
        except Exception:
            logger.exception("PostHog shutdown failed")


@dataclass(frozen=True)
class Capture:
    event: str
    distinct_id: str
    properties: dict[str, Any]


@dataclass(frozen=True)
class Merge:
    anonymous_id: str
    user_id: str


@dataclass(frozen=True)
class Identify:
    distinct_id: str
    properties: dict[str, Any]


@dataclass(frozen=True)
class CapturedException:
    exception: BaseException
    distinct_id: Optional[str]
    properties: dict[str, Any]


@dataclass
class RecordingPostHog:
    """Stands in for `posthog_client` in tests, recording what would reach PostHog."""

    captures: list[Capture] = field(default_factory=list)
    merges: list[Merge] = field(default_factory=list)
    identifies: list[Identify] = field(default_factory=list)
    exceptions: list[CapturedException] = field(default_factory=list)

    def capture(
        self,
        event: str,
        distinct_id: str,
        properties: Optional[Mapping[str, Any]] = None,
    ) -> None:
        self.captures.append(Capture(event, distinct_id, dict(properties or {})))

    def merge(self, anonymous_id: str, user_id: str) -> None:
        self.merges.append(Merge(anonymous_id, user_id))

    def identify(
        self,
        distinct_id: str,
        properties: Optional[Mapping[str, Any]] = None,
    ) -> None:
        self.identifies.append(Identify(distinct_id, dict(properties or {})))

    def capture_exception(
        self,
        exc: BaseException,
        *,
        distinct_id: Optional[str] = None,
        properties: Optional[Mapping[str, Any]] = None,
    ) -> None:
        self.exceptions.append(CapturedException(exc, distinct_id, dict(properties or {})))

    def events(self, *names: str) -> list[Capture]:
        return [capture for capture in self.captures if capture.event in names]


posthog_client = PostHogClient()
