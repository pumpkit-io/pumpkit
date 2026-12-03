"""
Writes the Replies of every case in `evals/replies/cases.json` as Markdown, for tuning the reply
prompts. It spends real model calls and never runs in CI. Run from `backend/` with the root `.env`:

    set -a; . ../.env; set +a; uv run python scripts/reply_eval.py --out /tmp/replies.md

`--case` (repeatable) runs only the named cases; `--take` adds a take to every case.
"""

import argparse
import asyncio
import json
import sys
from pathlib import Path
from typing import Optional

from pumpkit.core.llm import LLMError, get_llm
from pumpkit.posts.schemas import ReplyRequest
from pumpkit.posts.writing.reply_writing import write_reply_set
from pumpkit.x_connection.x_length import x_weighted_length

CASES = Path(__file__).parents[1] / "evals" / "replies" / "cases.json"
# Enough to finish the set in a few minutes without tripping provider rate limits.
_CONCURRENCY = 4


async def _run_case(case: dict, positionings: dict[str, str], take: Optional[str]) -> str:
    given = case["context"]
    context = ReplyRequest(**{**given, "user_take": take or given.get("user_take")}).model_dump()
    model_calls: list[dict] = []
    lines = [f"## {case['id']}", "", case["source"], ""]
    lines += [
        f"> {line}" if line else ">" for line in case["context"]["original_post_text"].split("\n")
    ]
    lines += ["", f"Positioning: `{case['positioning']}`", ""]
    try:
        replies = await write_reply_set(
            get_llm(),
            context=context,
            positioning=positionings[case["positioning"]],
            char_limit=case["char_limit"],
            model_calls=model_calls,
        )
    except LLMError as error:
        return "\n".join(lines + [f"**Failed:** {type(error).__name__}: {error}", ""])
    for number, reply in enumerate(replies, start=1):
        text = reply.text.replace("\n", "⏎")
        length = x_weighted_length(reply.text)
        lines.append(f"{number}. *{reply.approach}* ({length}): {text}")
    models = ", ".join(call["model"] for call in model_calls)
    return "\n".join(lines + ["", f"Models: {models}", ""])


async def _main(args: argparse.Namespace) -> None:
    data = json.loads(CASES.read_text())
    cases = [case for case in data["cases"] if not args.case or case["id"] in args.case]
    slots = asyncio.Semaphore(_CONCURRENCY)

    async def run(case: dict) -> str:
        async with slots:
            print(f"writing {case['id']}", file=sys.stderr)
            return await _run_case(case, data["positionings"], args.take)

    sections = await asyncio.gather(*(run(case) for case in cases))
    report = "\n".join([f"# Reply eval ({len(cases)} cases)", "", *sections])
    Path(args.out).write_text(report)
    print(f"wrote {args.out}", file=sys.stderr)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Run the reply eval set.")
    parser.add_argument("--out", required=True)
    parser.add_argument("--case", action="append")
    parser.add_argument("--take")
    asyncio.run(_main(parser.parse_args()))
