"""
Replies (ADR 0035): the brainstorm drafts candidates, the scrub cleans them, the select call keeps
at most three in reply voice, and the scrub runs again. A Reply is always one line.
"""

import re

from pydantic import BaseModel, ConfigDict, Field

from pumpkit.core.config import settings
from pumpkit.core.llm import LLM, LLMError
from pumpkit.core.text import drop_unstorable
from pumpkit.posts.writing.constants import (
    MAX_REPLIES,
    MAX_TOKENS,
    REPLY_CANDIDATES,
    ReplyApproach,
)
from pumpkit.posts.writing.prompts.replies import (
    brainstorm_prompt,
    brainstorm_user,
    select_prompt,
    select_user,
)
from pumpkit.posts.writing.scrub import scrub
from pumpkit.posts.writing.versions import system_message, user_message
from pumpkit.x_connection.x_length import x_weighted_length

# Latin letters only: CJK and Thai have no spaced period, and a digit may end a list item.
_ENDS_IN_A_WORD = re.compile(r"[A-Za-z\u00c0-\u024f]$")


class ReplyWritingError(LLMError):
    public_detail = "Writing replies failed. Please try again."


class WrittenReply(BaseModel):
    model_config = ConfigDict(extra="forbid")

    approach: ReplyApproach
    text: str


class ReplyCandidates(BaseModel):
    model_config = ConfigDict(extra="forbid")

    reasoning: str
    # Looser than the prompts ask for, since some providers don't enforce array bounds.
    candidates: list[WrittenReply] = Field(min_length=1, max_length=2 * REPLY_CANDIDATES)


class ChosenReplies(BaseModel):
    model_config = ConfigDict(extra="forbid")

    reasoning: str
    replies: list[WrittenReply] = Field(min_length=1, max_length=2 * MAX_REPLIES)


def _one_line(text: str) -> str:
    joined = ""
    for line in filter(None, (line.strip() for line in text.splitlines())):
        if joined:
            # A line break the writing left after a bare word ended a thought.
            joined += ". " if _ENDS_IN_A_WORD.search(joined) else " "
        joined += line
    return joined


def _cleaned(reply: WrittenReply) -> WrittenReply:
    return WrittenReply(approach=reply.approach, text=_one_line(drop_unstorable(scrub(reply.text))))


def _usable(replies: list[WrittenReply], char_limit: int) -> list[WrittenReply]:
    """The cleaned replies that fit the account's limit, without repeats, in their order."""
    usable: dict[str, WrittenReply] = {}
    for reply in map(_cleaned, replies):
        if reply.text and x_weighted_length(reply.text) <= char_limit:
            usable.setdefault(reply.text.casefold(), reply)
    return list(usable.values())


async def _call[T: BaseModel](
    llm: LLM, *, model: str, messages: list[dict], response_model: type[T], model_calls: list[dict]
) -> T:
    record: dict = {"model": model, "usage": None}
    model_calls.append(record)
    result = await llm.structured(
        model=model,
        messages=messages,
        response_model=response_model,
        max_tokens=MAX_TOKENS,
        timeout_seconds=240,
    )
    record.update(model=result.model, usage=result.usage.raw if result.usage else None)
    return result.parsed


async def write_reply_set(
    llm: LLM, *, context: dict, positioning: str, char_limit: int, model_calls: list[dict]
) -> list[WrittenReply]:
    try:
        drafted = await _call(
            llm,
            model=settings.LLM_REPLYING_MODEL,
            messages=[
                system_message(brainstorm_prompt(char_limit)),
                user_message(brainstorm_user(context, positioning)),
            ],
            response_model=ReplyCandidates,
            model_calls=model_calls,
        )
        candidates = _usable(drafted.candidates, char_limit)
        if not candidates:
            raise LLMError("No candidate reply was usable.")
        chosen = await _call(
            llm,
            model=settings.LLM_REPLY_SELECTING_MODEL,
            messages=[
                system_message(select_prompt(char_limit)),
                user_message(
                    select_user(
                        context, positioning, [candidate.model_dump() for candidate in candidates]
                    )
                ),
            ],
            response_model=ChosenReplies,
            model_calls=model_calls,
        )
        replies = _usable(chosen.replies, char_limit)[:MAX_REPLIES]
        if not replies:
            raise LLMError("Every reply was empty or exceeded the account's character limit.")
        return replies
    except LLMError:
        # Provider validation errors can include the generated text, which Replies never retain.
        raise ReplyWritingError("Writing replies failed.") from None
