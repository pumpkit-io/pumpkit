"""Create or update the "Signup funnel" insight and dashboard in a PostHog project.

Run from backend/ with: uv run python ../scripts/posthog_signup_funnel.py [--env prod]
It reads POSTHOG_UI_HOST, POSTHOG_PROJECT_ID and POSTHOG_PERSONAL_API_KEY from the environment.
"""

import argparse
import os
import sys
from collections.abc import Iterator, Mapping, Sequence
from dataclasses import dataclass
from typing import Any, Literal, Optional

import httpx

NAME = "Signup funnel"
DESCRIPTION = "From the landing page to a Subscription's first payment. Managed by scripts/posthog_signup_funnel.py."
CONVERSION_WINDOW_DAYS = 30
# Longer than the conversion window, so people who landed a while ago have had time to pay after a Trial.
DATE_RANGE_DAYS = 90

Kind = Literal["dashboards", "insights"]


@dataclass(frozen=True)
class Step:
    event: str
    pathname: Optional[str] = None


STEPS = (
    Step("$pageview", pathname="/"),
    Step("login_x_clicked"),
    Step("signed_up"),
    Step("paywall_viewed"),
    Step("trial_started"),
    Step("positioning_saved"),
    Step("post_written"),
    Step("scheduled_post_created"),
    Step("subscription_paid"),
)

REQUIRED_SETTINGS = ("POSTHOG_UI_HOST", "POSTHOG_PROJECT_ID", "POSTHOG_PERSONAL_API_KEY")


class SetupError(Exception):
    pass


def funnel_query(env: str) -> dict[str, Any]:
    series = []
    for step in STEPS:
        node: dict[str, Any] = {"kind": "EventsNode", "event": step.event, "name": step.event}
        if step.pathname is not None:
            node["properties"] = [
                {"key": "$pathname", "value": step.pathname, "operator": "exact", "type": "event"}
            ]
        series.append(node)
    return {
        "kind": "InsightVizNode",
        "source": {
            "kind": "FunnelsQuery",
            "series": series,
            "properties": [{"key": "env", "value": [env], "operator": "exact", "type": "event"}],
            "dateRange": {"date_from": f"-{DATE_RANGE_DAYS}d"},
            "funnelsFilter": {
                "funnelOrderType": "ordered",
                "funnelVizType": "steps",
                "funnelWindowInterval": CONVERSION_WINDOW_DAYS,
                "funnelWindowIntervalUnit": "day",
            },
        },
    }


class PostHogProject:
    def __init__(self, client: httpx.Client, project_id: str) -> None:
        self._client = client
        self._base = f"/api/projects/{project_id}"

    def find_by_name(self, kind: Kind, name: str) -> Optional[dict[str, Any]]:
        for item in self._list(kind, name):
            if item.get("name") == name and not item.get("deleted"):
                return item
        return None

    def create(self, kind: Kind, body: dict[str, Any]) -> dict[str, Any]:
        return _object(self._send("POST", f"{self._base}/{kind}/", json=body), kind)

    def update(self, kind: Kind, item_id: int, body: dict[str, Any]) -> dict[str, Any]:
        return _object(self._send("PATCH", f"{self._base}/{kind}/{item_id}/", json=body), kind)

    def _list(self, kind: Kind, name: str) -> Iterator[dict[str, Any]]:
        # PostHog may ignore `search` on some endpoints, so every page is matched by exact name.
        page: Optional[str] = f"{self._base}/{kind}/"
        params: Optional[dict[str, str]] = {"search": name}
        while page:
            data = _object(self._send("GET", page, params=params), f"the {kind} list")
            results, next_page = data.get("results"), data.get("next")
            if not isinstance(results, list) or not isinstance(next_page, (str, type(None))):
                raise SetupError(
                    f"PostHog's {kind} list has no `results` list or a bad `next` link."
                )
            yield from (_object(item, kind) for item in results)
            page, params = next_page, None

    def _send(self, method: str, url: str, **kwargs: Any) -> Any:
        try:
            response = self._client.request(method, url, **kwargs)
        except httpx.HTTPError as exc:
            raise SetupError(f"Could not reach PostHog at {self._client.base_url}: {exc}") from exc
        where = f"{method} {response.url.path}"
        if response.status_code in (401, 403):
            raise SetupError(
                f"PostHog refused POSTHOG_PERSONAL_API_KEY (HTTP {response.status_code}). "
                "Check the key, that it can reach this project, and that it has the "
                "insight:write and dashboard:write scopes."
            )
        if response.is_redirect:
            raise SetupError(
                f"PostHog redirected {where} to {response.headers['Location']}. "
                "Set POSTHOG_UI_HOST to the host it points to."
            )
        if not response.is_success:
            raise SetupError(
                f"PostHog answered HTTP {response.status_code} to {where}: {response.text[:500]} "
                "Check that POSTHOG_UI_HOST is your PostHog app host."
            )
        try:
            return response.json()
        except ValueError as exc:
            raise SetupError(
                f"{self._client.base_url} answered {where} with something other than JSON. "
                "Check that POSTHOG_UI_HOST is your PostHog app host."
            ) from exc


def _object(data: Any, what: str) -> dict[str, Any]:
    if not isinstance(data, dict):
        raise SetupError(f"PostHog answered with an unexpected reply for {what}.")
    return data


def _id(item: dict[str, Any], kind: Kind) -> int:
    item_id = item.get("id")
    if not isinstance(item_id, int) or isinstance(item_id, bool):
        raise SetupError(f"PostHog answered with one of the {kind} missing its numeric `id`.")
    return item_id


def set_up_signup_funnel(project: PostHogProject, env: str) -> int:
    dashboard = project.find_by_name("dashboards", NAME)
    if dashboard is None:
        dashboard = project.create("dashboards", {"name": NAME, "description": DESCRIPTION})
    else:
        project.update("dashboards", _id(dashboard, "dashboards"), {"description": DESCRIPTION})
    dashboard_id = _id(dashboard, "dashboards")

    body: dict[str, Any] = {
        "name": NAME,
        "description": DESCRIPTION,
        "query": funnel_query(env),
        "saved": True,
    }
    insight = project.find_by_name("insights", NAME)
    if insight is None:
        project.create("insights", {**body, "dashboards": [dashboard_id]})
    else:
        on_dashboards = insight.get("dashboards") or []
        if not isinstance(on_dashboards, list):
            raise SetupError("PostHog answered with an insight whose `dashboards` is not a list.")
        if dashboard_id not in on_dashboards:
            on_dashboards = [*on_dashboards, dashboard_id]
        project.update("insights", _id(insight, "insights"), {**body, "dashboards": on_dashboards})
    return dashboard_id


def main(
    argv: Optional[Sequence[str]] = None,
    environ: Mapping[str, str] = os.environ,
    transport: Optional[httpx.BaseTransport] = None,
) -> int:
    parser = argparse.ArgumentParser(
        description=f"Create or update the {NAME!r} insight and dashboard in a PostHog project."
    )
    parser.add_argument(
        "--env",
        default="prod",
        help="the `env` value events are filtered to, the backend's ENV (default: prod)",
    )
    args = parser.parse_args(argv)

    missing = [name for name in REQUIRED_SETTINGS if not environ.get(name, "").strip()]
    if missing:
        print(f"Set {', '.join(missing)} in the environment.", file=sys.stderr)
        return 2
    host = environ["POSTHOG_UI_HOST"].strip().rstrip("/")
    project_id = environ["POSTHOG_PROJECT_ID"].strip()
    if not project_id.isdigit():
        print("POSTHOG_PROJECT_ID must be the project's numeric ID.", file=sys.stderr)
        return 2

    headers = {"Authorization": f"Bearer {environ['POSTHOG_PERSONAL_API_KEY'].strip()}"}
    with httpx.Client(base_url=host, headers=headers, transport=transport, timeout=30) as client:
        try:
            dashboard_id = set_up_signup_funnel(PostHogProject(client, project_id), args.env)
        except SetupError as exc:
            print(exc, file=sys.stderr)
            return 1
    print(f"{host}/project/{project_id}/dashboard/{dashboard_id}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
