import json

from pydantic import BaseModel, ConfigDict, Field

from pumpkit.core.config import settings
from pumpkit.core.llm import LLM, LLMError
from pumpkit.core.text import drop_unstorable
from pumpkit.posts.writing.constants import MAX_TOKENS, ReplyApproach
from pumpkit.posts.writing.prompts.replies import humanizer_prompt, reply_prompt, reply_user
from pumpkit.posts.writing.scrub import scrub
from pumpkit.posts.writing.versions import system_message, user_message
from pumpkit.x_connection.x_length import x_weighted_length


class ReplyWritingError(LLMError):
    public_detail = "Writing replies failed. Please try again."


class WrittenReply(BaseModel):
    model_config = ConfigDict(extra="forbid")

    approach: ReplyApproach
    text: str


class ReplySet(BaseModel):
    model_config = ConfigDict(extra="forbid")

    reasoning: str
    replies: list[WrittenReply] = Field(min_length=5, max_length=5)


def _clean(replies: list[WrittenReply], char_limit: int) -> list[WrittenReply]:
    cleaned = [
        WrittenReply(approach=reply.approach, text=drop_unstorable(scrub(reply.text)).strip())
        for reply in replies
    ]
    if any(not reply.text or x_weighted_length(reply.text) > char_limit for reply in cleaned):
        raise LLMError("A reply was empty or exceeded the account's character limit.")
    return cleaned


async def _call(llm: LLM, *, model: str, messages: list[dict], model_calls: list[dict]) -> ReplySet:
    record: dict = {"model": model, "usage": None}
    model_calls.append(record)
    result = await llm.structured(
        model=model,
        messages=messages,
        response_model=ReplySet,
        max_tokens=MAX_TOKENS,
        timeout_seconds=240,
    )
    record.update(model=result.model, usage=result.usage.raw if result.usage else None)
    return result.parsed


async def write_reply_set(
    llm: LLM, *, context: dict, positioning: str, char_limit: int, model_calls: list[dict]
) -> list[WrittenReply]:
    try:
        written = await _call(
            llm,
            model=settings.LLM_REPLYING_MODEL or settings.LLM_SKETCHING_MODEL,
            messages=[
                system_message(reply_prompt(char_limit)),
                user_message(reply_user(context, positioning)),
            ],
            model_calls=model_calls,
        )
        replies = _clean(written.replies, char_limit)
        humanized = await _call(
            llm,
            model=settings.LLM_HUMANIZING_MODEL,
            messages=[
                system_message(humanizer_prompt(char_limit)),
                user_message(
                    json.dumps([reply.model_dump() for reply in replies], ensure_ascii=False)
                ),
            ],
            model_calls=model_calls,
        )
        if [reply.approach for reply in humanized.replies] != [reply.approach for reply in replies]:
            raise LLMError("The humanizer changed the reply approaches.")
        return _clean(humanized.replies, char_limit)
    except LLMError:
        # Provider validation errors can include the generated text, which Replies never retain.
        raise ReplyWritingError("Writing replies failed.") from None
