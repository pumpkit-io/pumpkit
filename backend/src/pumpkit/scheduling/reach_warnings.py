"""Post and Scheduled post Reach warnings, including their timing (ADR 0032)."""

from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Optional
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from pumpkit.core.time import as_utc
from pumpkit.posts.models import Post
from pumpkit.posts.reach_warnings import ReachWarning, text_warnings
from pumpkit.scheduling.models import FAILED, ScheduledPost

# Two posts closer than this split each other's reach.
SPACING = timedelta(hours=2)


@dataclass(frozen=True)
class OtherScheduledPost:
    """Another of the User's Scheduled posts that is waiting or Published."""

    # Aware, in UTC.
    goes_out_at: datetime
    published: bool
    # Whether it is another Idea's from the same Brief.
    same_brief: bool


def time_zone(name: Optional[str]) -> ZoneInfo:
    """The named IANA time zone, or UTC when none or an unknown one is given."""
    if name:
        try:
            return ZoneInfo(name)
        except (ZoneInfoNotFoundError, ValueError):
            pass
    return ZoneInfo("UTC")


def timing_warnings(
    goes_out_at: datetime, others: list[OtherScheduledPost], *, zone: ZoneInfo
) -> list[ReachWarning]:
    """
    `nearby_post` for the nearest other post less than 2 hours either side, and
    `same_brief_same_day` for another Idea of the Brief on the same day in `zone`.
    """
    goes_out_at = as_utc(goes_out_at)
    warnings: list[ReachWarning] = []
    nearby = [o for o in others if abs(o.goes_out_at - goes_out_at) < SPACING]
    if nearby:
        nearest = min(nearby, key=lambda o: abs(o.goes_out_at - goes_out_at))
        warnings.append(
            ReachWarning(
                "nearby_post",
                None,
                f"Your other post {_goes_out(nearest)} on {_when(nearest.goes_out_at, zone)}, "
                "less than 2 hours away, so the two split each other's reach. Pick a time 2 "
                "hours from your other post.",
            )
        )
    day = goes_out_at.astimezone(zone).date()
    same_day = [o for o in others if o.same_brief and o.goes_out_at.astimezone(zone).date() == day]
    if same_day:
        first = min(same_day, key=lambda o: o.goes_out_at)
        warnings.append(
            ReachWarning(
                "same_brief_same_day",
                None,
                f"Another idea from this brief {_goes_out(first)} the same day, "
                f"{_day(first.goes_out_at, zone)}, so the two compete for the same readers.",
            )
        )
    return warnings


def _goes_out(other: OtherScheduledPost) -> str:
    return "went out" if other.published else "goes out"


# Times are written as "Post to…" writes them, "Mon, Oct 12, 9:00 AM". The web app sends the
# browser's time zone, so the zone goes unsaid; UTC is named, since it stands in for a zone the
# request didn't give.
def _day(moment: datetime, zone: ZoneInfo) -> str:
    local = moment.astimezone(zone)
    return f"{local:%a}, {local:%b} {local.day}"


def _when(moment: datetime, zone: ZoneInfo) -> str:
    local = moment.astimezone(zone)
    clock = f"{(local.hour - 1) % 12 + 1}:{local:%M} {'AM' if local.hour < 12 else 'PM'}"
    named = " UTC" if zone.key == "UTC" else ""
    return f"{_day(moment, zone)}, {clock}{named}"


def post_warnings(post: Post, scheduled_post: Optional[ScheduledPost]) -> list[ReachWarning]:
    """
    The warnings for what goes out on X: the Scheduled post's own text, else the Text, which is
    also what a Failed post's retry copies.
    """
    if scheduled_post is not None and scheduled_post.state != FAILED:
        parts = [part.text for part in scheduled_post.parts]
        return text_warnings(parts, first_reply=scheduled_post.first_reply)
    return text_warnings(list(post.text_parts or []), first_reply=post.text_first_reply)
