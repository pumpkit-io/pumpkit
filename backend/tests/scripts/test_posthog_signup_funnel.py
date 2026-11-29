import importlib.util
import json
from pathlib import Path

import httpx
import pytest

SCRIPT = Path(__file__).resolve().parents[3] / "scripts" / "posthog_signup_funnel.py"
_spec = importlib.util.spec_from_file_location("posthog_signup_funnel", SCRIPT)
assert _spec and _spec.loader
funnel_script = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(funnel_script)

HOST = "https://eu.posthog.com"
PROJECT_ID = "4242"
KEY = "phx_test_key"
ENVIRON = {
    "POSTHOG_UI_HOST": HOST,
    "POSTHOG_PROJECT_ID": PROJECT_ID,
    "POSTHOG_PERSONAL_API_KEY": KEY,
}

EXPECTED_EVENTS = [
    "$pageview",
    "login_x_clicked",
    "signed_up",
    "paywall_viewed",
    "trial_started",
    "positioning_saved",
    "post_written",
    "scheduled_post_created",
    "subscription_paid",
]


class FakePostHog:
    """An in-memory PostHog project API, answering the insight and dashboard endpoints."""

    def __init__(self, *, refuse_key: bool = False, answer: httpx.Response | None = None) -> None:
        self.refuse_key = refuse_key
        self.answer = answer
        self.requests: list[httpx.Request] = []
        self.insights: dict[int, dict] = {}
        self.dashboards: dict[int, dict] = {}
        self._next_id = 100
        self.transport = httpx.MockTransport(self._handle)

    def bodies(self, method: str, kind: str) -> list[dict]:
        return [
            json.loads(r.content)
            for r in self.requests
            if r.method == method and f"/{kind}/" in r.url.path
        ]

    def _handle(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        if self.refuse_key or request.headers.get("Authorization") != f"Bearer {KEY}":
            return httpx.Response(401, json={"detail": "Invalid personal API key."})
        if self.answer is not None:
            return self.answer
        prefix = f"/api/projects/{PROJECT_ID}/"
        assert request.url.path.startswith(prefix), request.url.path
        kind, _, rest = request.url.path[len(prefix) :].partition("/")
        store = {"insights": self.insights, "dashboards": self.dashboards}[kind]
        item_id = rest.strip("/")
        if request.method == "GET" and not item_id:
            return httpx.Response(200, json={"next": None, "results": list(store.values())})
        if request.method == "POST" and not item_id:
            self._next_id += 1
            item = {"id": self._next_id, "deleted": False, **json.loads(request.content)}
            store[item["id"]] = item
            return httpx.Response(201, json=item)
        if request.method == "PATCH" and item_id:
            item = store[int(item_id)]
            item.update(json.loads(request.content))
            return httpx.Response(200, json=item)
        return httpx.Response(405)


def run(fake: FakePostHog, *args: str, environ: dict | None = None) -> int:
    return funnel_script.main(
        list(args), environ=ENVIRON if environ is None else environ, transport=fake.transport
    )


def test_first_run_creates_the_funnel_insight_on_a_new_dashboard(capsys):
    fake = FakePostHog()

    assert run(fake) == 0

    [dashboard] = fake.bodies("POST", "dashboards")
    assert dashboard["name"] == "Signup funnel"
    [insight] = fake.bodies("POST", "insights")
    assert insight["name"] == "Signup funnel"
    [dashboard_id] = fake.dashboards
    assert insight["dashboards"] == [dashboard_id]

    source = insight["query"]["source"]
    assert insight["query"]["kind"] == "InsightVizNode"
    assert source["kind"] == "FunnelsQuery"
    assert [step["event"] for step in source["series"]] == EXPECTED_EVENTS
    assert source["series"][0]["properties"] == [
        {"key": "$pathname", "value": "/", "operator": "exact", "type": "event"}
    ]
    assert all(not step.get("properties") for step in source["series"][1:])
    assert source["properties"] == [
        {"key": "env", "value": ["prod"], "operator": "exact", "type": "event"}
    ]
    assert source["funnelsFilter"]["funnelOrderType"] == "ordered"
    assert source["funnelsFilter"]["funnelWindowInterval"] == 30
    assert source["funnelsFilter"]["funnelWindowIntervalUnit"] == "day"
    assert source["dateRange"] == {"date_from": "-90d"}

    assert (
        capsys.readouterr().out.strip() == f"{HOST}/project/{PROJECT_ID}/dashboard/{dashboard_id}"
    )


def test_rerun_updates_both_in_place_without_copies(capsys):
    fake = FakePostHog()
    assert run(fake) == 0
    first_url = capsys.readouterr().out.strip()

    assert run(fake, "--env", "local") == 0

    assert len(fake.dashboards) == 1
    assert len(fake.insights) == 1
    assert len(fake.bodies("POST", "insights")) == 1
    assert len(fake.bodies("POST", "dashboards")) == 1
    [insight] = fake.insights.values()
    assert insight["query"]["source"]["properties"][0]["value"] == ["local"]
    assert insight["dashboards"] == list(fake.dashboards)
    assert capsys.readouterr().out.strip() == first_url


def test_rerun_keeps_the_insight_on_dashboards_it_was_added_to_by_hand():
    fake = FakePostHog()
    assert run(fake) == 0
    [insight] = fake.insights.values()
    insight["dashboards"] = [*insight["dashboards"], 7]

    assert run(fake) == 0

    assert sorted(insight["dashboards"]) == sorted([*fake.dashboards, 7])


def test_items_with_another_name_or_deleted_are_not_reused():
    fake = FakePostHog()
    fake.dashboards[1] = {"id": 1, "name": "Signup funnel (old)", "deleted": False}
    fake.dashboards[2] = {"id": 2, "name": "Signup funnel", "deleted": True}
    fake.insights[3] = {"id": 3, "name": "Signup funnel", "deleted": True, "dashboards": []}

    assert run(fake) == 0

    assert len(fake.bodies("POST", "dashboards")) == 1
    assert len(fake.bodies("POST", "insights")) == 1


@pytest.mark.parametrize(
    "missing", ["POSTHOG_UI_HOST", "POSTHOG_PROJECT_ID", "POSTHOG_PERSONAL_API_KEY"]
)
def test_missing_setting_fails_with_its_name_and_calls_nothing(missing, capsys):
    fake = FakePostHog()
    environ = {k: v for k, v in ENVIRON.items() if k != missing}

    assert run(fake, environ=environ) != 0

    assert missing in capsys.readouterr().err
    assert fake.requests == []


def test_refused_key_fails_with_a_clear_message(capsys):
    fake = FakePostHog(refuse_key=True)

    assert run(fake) != 0

    err = capsys.readouterr().err
    assert "refused" in err
    assert "POSTHOG_PERSONAL_API_KEY" in err
    assert KEY not in err


def test_redirect_fails_naming_the_host_setting_and_where_it_points(capsys):
    fake = FakePostHog(
        answer=httpx.Response(
            301, headers={"Location": "https://us.posthog.com/api/projects/4242/"}
        )
    )

    assert run(fake) == 1

    err = capsys.readouterr().err
    assert "POSTHOG_UI_HOST" in err
    assert "https://us.posthog.com/api/projects/4242/" in err
    assert KEY not in err


def test_non_json_reply_fails_naming_the_host_setting(capsys):
    fake = FakePostHog(
        answer=httpx.Response(200, text="<html>Login</html>", headers={"Content-Type": "text/html"})
    )

    assert run(fake) == 1

    err = capsys.readouterr().err
    assert "POSTHOG_UI_HOST" in err
    assert KEY not in err


@pytest.mark.parametrize(
    "answer",
    [
        {"next": None},
        {"next": None, "results": "not a list"},
        {"next": None, "results": [{"name": "Signup funnel", "deleted": False}]},
        ["not", "an", "object"],
    ],
    ids=["no-results", "results-not-list", "match-without-id", "not-an-object"],
)
def test_unexpected_reply_shape_fails_with_a_clear_message(answer, capsys):
    fake = FakePostHog(answer=httpx.Response(200, json=answer))

    assert run(fake) == 1

    assert "PostHog" in capsys.readouterr().err
