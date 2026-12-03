"""
Writing Replies to someone else's X post (ADR 0035): the brainstorm call drafts a pool of
candidates, the scrub cleans them, the select call keeps the ones that hold up, at most three, in
reply voice, and the scrub runs again. A Reply is always one line.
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

_SENTENCE_END = re.compile(r"[.!?,:;)]$")


class ReplyWritingError(LLMError):
    public_detail = "Writing replies failed. Please try again."


class WrittenReply(BaseModel):
    model_config = ConfigDict(extra="forbid")

    approach: ReplyApproach
    text: str


class ReplyCandidates(BaseModel):
    model_config = ConfigDict(extra="forbid")

    reasoning: str
    # Looser than REPLY_CANDIDATES asks for: a short pool still leaves the select call a choice.
    candidates: list[WrittenReply] = Field(min_length=2, max_length=2 * REPLY_CANDIDATES)


class ChosenReplies(BaseModel):
    model_config = ConfigDict(extra="forbid")

    reasoning: str
    replies: list[WrittenReply] = Field(min_length=1, max_length=MAX_REPLIES)


def _one_line(text: str) -> str:
    joined = ""
    for line in filter(None, (line.strip() for line in text.splitlines())):
        if joined:
            # A line break the writing left in ended a thought, so it becomes a sentence break.
            joined += " " if _SENTENCE_END.search(joined) else ". "
        joined += line
    return joined


def _cleaned(reply: WrittenReply) -> WrittenReply:
    return WrittenReply(approach=reply.approach, text=_one_line(drop_unstorable(scrub(reply.text))))


def _fits(reply: WrittenReply, char_limit: int) -> bool:
    return bool(reply.text) and x_weighted_length(reply.text) <= char_limit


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
        candidates = [
            candidate
            for candidate in map(_cleaned, drafted.candidates)
            if _fits(candidate, char_limit)
        ]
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
        replies = [_cleaned(reply) for reply in chosen.replies]
        if not all(_fits(reply, char_limit) for reply in replies):
            raise LLMError("A reply was empty or exceeded the account's character limit.")
        return replies
    except LLMError:
        # Provider validation errors can include the generated text, which Replies never retain.
        raise ReplyWritingError("Writing replies failed.") from None
