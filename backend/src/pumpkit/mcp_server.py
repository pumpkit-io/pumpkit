"""
The MCP server (ADR 0012): every area's tools behind OAuth access token authentication (ADR
0020), the access gate and per-User limits, served at one stateless Streamable HTTP endpoint
that `main` mounts.
"""

import functools
import inspect
import logging
from contextlib import AsyncExitStack
from contextvars import ContextVar
from dataclasses import dataclass
from typing import Any, Awaitable, Callable, Optional

from fastapi import FastAPI, Request, status
from mcp.server.mcpserver import MCPServer
from mcp.server.streamable_http_manager import StreamableHTTPSessionManager
from mcp.server.transport_security import TransportSecuritySettings
from mcp_types import CallToolResult
from starlette.datastructures import Headers
from starlette.responses import JSONResponse, Response
from starlette.types import Receive, Scope, Send

import pumpkit.auth.service.users as user_service
import pumpkit.billing.service as billing_service
import pumpkit.billing.tools as billing_tools
import pumpkit.connected_apps.mediator as connected_apps_mediator
import pumpkit.positioning.tools as positioning_tools
import pumpkit.posts.tools as posts_tools
import pumpkit.scheduling.tools as scheduling_tools
from pumpkit.auth.dependencies import CREDENTIALS_INVALID
from pumpkit.billing.dependencies import SUBSCRIPTION_NEEDED
from pumpkit.connected_apps.models import AppConnection
from pumpkit.connected_apps.service.tokens import SCOPE
from pumpkit.core.config import settings
from pumpkit.core.db.session import get_async_db
from pumpkit.core.mcp_tools import McpTool, ToolCall, error_result, resolve, tool_error
from pumpkit.core.rate_limit import hit_user_limit
from pumpkit.core.time import get_clock

TOOLS: list[McpTool] = [
    *positioning_tools.TOOLS,
    *posts_tools.TOOLS,
    *scheduling_tools.TOOLS,
    *billing_tools.TOOLS,
]

INSTRUCTIONS = """\
Pumpkit writes X posts from the user's positioning and publishes them on X.

- The user's positioning is a few sentences saying who they are on X, what they post about, \
who they write for, what they post for and what they can point readers to. Pumpkit plans every \
post around it. `get_positioning` reads it and `set_positioning` saves it. A user with no \
positioning can't plan a brief or write replies: help them write one and save it, or send them \
to the Persona page of the web app.
- To reply to someone's X post, gather the original post's text and author, look at every image and video, \
and read the quoted post and the thread above. Pass only this post's context, never other posts by the \
same author. Pumpkit never fetches anything about the original post. Call `write_replies` with that \
context and the user's take when they gave one; don't ask for a take, since good replies need none. \
It answers synchronously with up to three replies: show the user each with its approach (react, ask, \
add, disagree, share an experience or joke) and reach warnings. For different replies, \
call again with the same context and a take saying what to change, rather than rewriting them yourself. \
Each successful call uses one generation; a failed call uses none. The user posts the reply they pick on X themselves.
- Writing posts takes two steps. First, `plan_posts` takes a brief, what the user wants to post \
about and what they think about it, and answers with the ideas Pumpkit found in it, each a \
separate post with its plan, and `single_post`, one post covering the whole brief. It writes \
nothing. Show the user each idea's core idea and ask which to write, or whether they want one \
post covering everything instead. Then `write_posts` starts writing the ideas they picked, or \
the single post alone, never both, not even in two calls. Call it only with the user's \
choice. When the brief holds one idea, `ideas` is empty: show its single post's core idea, then \
write it once the user agrees.
- Pumpkit writes each post in the background, in parallel, which takes about a minute. \
`write_posts` answers with the posts' ids: read each with `get_post` until `writing_state` is \
null, then show the user its text. "not_written" means Pumpkit couldn't write it, which the \
user retries from the post's page in the web app.
- A post has one text, the text meant for X, with one text per part for a thread. It is what \
the user sees and edits by hand in the web app, and `get_post` says whether it was `edited` \
since the version it came from.
- Feedback rewrites the post's text as it is, the user's hand edits included, and makes the \
next version, which becomes the text. The writing sees every version in order, so feedback such \
as "like version 2, with a different hook" works. A version whose feedback was given on a text \
other than the version before keeps that text as its starting text. Pumpkit writes it in the \
background: `give_feedback` answers with `writing_state` "writing", and the text can't change \
until `get_post` says null. A new version then means it was written; none means Pumpkit couldn't \
write it, the text is as it was, and `failed_feedback` holds the feedback to give again.
- Each version has a format: a single X post, or a thread. A thread is several ordered parts, \
each one X post, published on X with each part replying to the one before. Pumpkit chooses the \
format when it plans the post: a thread when the material needs more room than one post on the \
user's account holds, or when the brief asks for one ("as a thread"). A thread puts its link in \
its last part and has no first reply. Feedback may switch the format: a single post's first \
reply then moves into the thread's last part, and a thread turned into a single post gets the \
length the user's account allows.
- A single X post may end with a first reply, a reply the user's account posts under it, where \
the writing puts an external link: `first_reply` on a version or the text says its last part is \
one. Feedback may add, change or remove it. Where the writing has no real link it writes \
`[link]`, and scheduling and Post now are refused until the user replaces it.
- Every version stays in the post's history. `restore_version` makes an earlier one the \
post's text again, by its number, without writing a new version; feedback then rewrites it.
- The post's text can become a scheduled post, published at a chosen time or at once with Post \
now: `schedule_post` and `post_now` take the post. A scheduled post copied from a thread keeps \
every part, in order. Every scheduled post comes from its post's text: there is no typing one \
by hand.
- Split ideas from one brief go out one a day, so they don't compete for the same readers. \
`get_post` gives `one_idea_a_day`, the latest time another post of its brief goes or went out: \
unless the user picks a time, schedule the post for the day after it, at the same time of day. \
When that time has passed or is only minutes away, the web app offers posting now instead: \
schedule the post as usual, or post it now if the user wants.
- `schedule_post`, `post_now` and `edit_scheduled_post` answer with `reach_warnings`, as \
`get_post` does: what in the post's text may lead X to show it to fewer people, such as an ask \
to share or tag, each with the `part` it is in, or in when it goes out, with `part` null: \
another of the user's posts less than 2 hours away, or another post of its brief the same day. \
Pass `time_zone`, the user's IANA time zone such as "Europe/Rome", when you know it, so the \
day is theirs and the messages give times in it; without one they go by UTC. Tell the user \
each warning's `message`. They never stop scheduling or posting: the user decides whether to \
change the text or the time.
- A post goes out once, so it has at most one scheduled post. To change one already \
scheduled, edit it, or delete it first, which makes the post a draft again. Only a draft or a \
failed post takes feedback: a scheduled or published one doesn't.
- `delete_post` discards a draft for good, with every version and its media; its idea stays on \
its brief, and the generations it used stay used. A scheduled, published or failed post is \
refused, and so is one still being written or one with no version yet. It can't be undone, so \
get the user's yes first.
- Each post written and each feedback uses one generation of the user's allowance, as does each set of replies. \
Planning uses none, and neither does writing that fails. `plan_posts` answers \
with the generations left, so tell the user before they pick more ideas than that. Each X post \
published uses one X post, each part of a thread and each first reply counting as one. Write a \
new version only when the user asks for one. `get_usage` says what is left and when it resets.
- `attach_media` attaches an image, a GIF or a video to a part from a public URL, or, without \
one, answers with a one-time upload link and the `curl` command that sends local media to it. `remove_media` \
takes one off. On a draft or a failed post they change the post's text, and on a scheduled \
post the scheduled post's own copy. \
Pumpkit publishes media exactly as given, and its writing never reads it, not even its alt \
text: when an image should shape the post, write what it shows into the brief or the feedback.
- Connecting X and subscribing happen in the Pumpkit web app. The tools for them answer with \
a link to open.
- Before Post now, show the user the exact text of every part that will be published, in \
order, and get their explicit yes. Post now publishes at once and can't be undone.
"""

# An OAuth access token in a bearer header guards the endpoint, so a rebinding attack has nothing
# to reach; the default check would also refuse every Instance's Host.
_TRANSPORT_SECURITY = TransportSecuritySettings(enable_dns_rebinding_protection=False)

# Each request starts and stops its own session manager, which would log both at INFO.
logging.getLogger("mcp.server.streamable_http_manager").setLevel(logging.WARNING)


@dataclass(frozen=True)
class _Caller:
    app: FastAPI
    request: Request
    user_id: str
    app_connection_id: str


# Set for the length of one authenticated request, read by each tool that request calls.
_caller: ContextVar[_Caller] = ContextVar("mcp_caller")


def _subscription_needed() -> CallToolResult:
    subscribe_url = settings.paywall_url()
    return tool_error(f"{SUBSCRIPTION_NEEDED} {subscribe_url}", subscribe_url=subscribe_url)


def _handler(tool: McpTool) -> Callable[..., Awaitable[Any]]:
    """
    The function the SDK calls for `tool`: it counts the call against the User's limit, checks
    access, then runs the tool with a `ToolCall`, answering any refusal as a tool error.
    """
    run = tool.run
    name = run.__name__
    signature = inspect.signature(run, eval_str=True)

    @functools.wraps(run)
    async def handler(**arguments: Any) -> Any:
        caller = _caller.get()
        try:
            hit_user_limit(name, caller.user_id, tool.rate)
            # A refusal raised in here still reaches the session provider, which rolls back.
            async with AsyncExitStack() as stack:
                db = await resolve(caller.app, stack, get_async_db)
                clock = await resolve(caller.app, stack, get_clock)
                user = await user_service.get_user_by_id(db=db, user_id=caller.user_id)
                if user is None:
                    return tool_error(CREDENTIALS_INVALID)
                if tool.requires_subscription and not await billing_service.has_access(
                    db, user_id=user.id, now=clock()
                ):
                    return _subscription_needed()
                call = ToolCall(
                    user=user,
                    db=db,
                    now=clock(),
                    app_connection_id=caller.app_connection_id,
                    app=caller.app,
                    stack=stack,
                )
                return await run(call, **arguments)
        except Exception as exc:
            return error_result(exc, caller.request)

    # The SDK builds the input schema from this signature, so it must not show the ToolCall.
    handler.__signature__ = signature.replace(  # pyright: ignore[reportAttributeAccessIssue]
        parameters=list(signature.parameters.values())[1:]
    )
    return handler


def build_server(tools: list[McpTool]) -> MCPServer:
    server = MCPServer(name="pumpkit", instructions=INSTRUCTIONS)
    for tool in tools:
        server.add_tool(
            _handler(tool),
            annotations=tool.annotations,
            # ChatGPT reads it to know a tool needs sign-in, per OpenAI's Apps SDK reference.
            meta={"securitySchemes": [{"type": "oauth2", "scopes": [SCOPE]}]},
        )
    return server


class McpEndpoint:
    """
    The ASGI app at `/api/v1/mcp`. It answers 401 with a Bearer challenge unless an access token
    authenticates the request, then serves it with a session manager of its own: stateless
    requests share nothing, and FastAPI never runs a lifespan the manager could start in tests.
    """

    def __init__(self, server: MCPServer) -> None:
        self._server = server

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        app: FastAPI = scope["app"]
        secret = _bearer_secret(scope)
        if secret is None:
            await _unauthorized("Not authenticated", refused=False)(scope, receive, send)
            return
        connection = await _authenticate(app, secret)
        if connection is None:
            await _unauthorized(CREDENTIALS_INVALID, refused=True)(scope, receive, send)
            return
        if scope["method"] != "POST":
            # A stateless server has no stream for GET to open, and it would hang.
            await Response(status_code=405, headers={"Allow": "POST"})(scope, receive, send)
            return

        token = _caller.set(
            _Caller(
                app=app,
                request=Request(scope),
                user_id=connection.user_id,
                app_connection_id=connection.id,
            )
        )
        try:
            manager = StreamableHTTPSessionManager(
                app=self._server._lowlevel_server,
                stateless=True,
                json_response=True,
                security_settings=_TRANSPORT_SECURITY,
            )
            async with manager.run():
                await manager.handle_request(scope, receive, send)
        finally:
            _caller.reset(token)


def _bearer_secret(scope: Scope) -> Optional[str]:
    scheme, _, secret = Headers(scope=scope).get("authorization", "").partition(" ")
    if scheme.lower() != "bearer" or not secret:
        return None
    return secret


async def _authenticate(app: FastAPI, secret: str) -> Optional[AppConnection]:
    """
    The app connection the access token belongs to, or None to refuse it. A web Session's
    access token is not one, so it is refused.
    """
    async with AsyncExitStack() as stack:
        db = await resolve(app, stack, get_async_db)
        clock = await resolve(app, stack, get_clock)
        return await connected_apps_mediator.authenticate_mcp_token(db, secret, now=clock())


def _unauthorized(detail: str, *, refused: bool) -> JSONResponse:
    """
    The 401 with the discovery challenge MCP clients start sign-in from. `refused` says a
    credential was presented and turned down, which adds `error="invalid_token"`.
    """
    challenge = f'Bearer resource_metadata="{settings.oauth_protected_resource_metadata_url()}", '
    challenge += f'scope="{SCOPE}"'
    if refused:
        challenge += f', error="invalid_token", error_description="{detail}"'
    return JSONResponse(
        {"detail": detail},
        status_code=status.HTTP_401_UNAUTHORIZED,
        headers={"WWW-Authenticate": challenge},
    )


endpoint = McpEndpoint(build_server(TOOLS))
