"""The model <-> tools loop that ends with an accepted ``submit_review`` call."""

from __future__ import annotations

import json
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Any

from langchain_core.language_models import BaseChatModel
from langchain_core.messages import AIMessage, BaseMessage, HumanMessage, SystemMessage, ToolMessage
from langchain_core.runnables import RunnableLambda
from pydantic import ValidationError

from gerrit_reviewer.agent.context import ReviewContext
from gerrit_reviewer.agent.schema import (
    SUBMIT_TOOL,
    FirstReviewSubmission,
    submission_model,
    submit_tool_schema,
)
from gerrit_reviewer.agent.validate import (
    format_issues,
    format_validation_error,
    validate_submission,
)
from gerrit_reviewer.config import BudgetSettings

NUDGE = "Deliver the review by calling submit_review."
ACCEPTED = "Review accepted."


@dataclass
class Tool:
    """A read-only tool: its OpenAI schema and the coroutine that answers a call."""

    schema: dict[str, Any]
    handler: Callable[[dict[str, Any]], Awaitable[str]]

    @property
    def name(self) -> str:
        return str(self.schema["function"]["name"])

    async def run(self, args: dict[str, Any]) -> str:
        """Answer a call as a child run of the review, so that traces show it."""

        async def call(arguments: dict[str, Any]) -> str:
            return await self.handler(arguments)

        return await RunnableLambda(call, name=self.name).ainvoke(args)


@dataclass
class LoopResult:
    submission: FirstReviewSubmission | None
    turns: int = 0
    submit_attempts: int = 0
    tool_calls: int = 0
    error: str | None = None
    # Compact log of tool use and submission outcomes for the run record.
    events: list[dict[str, Any]] = field(default_factory=list)


async def run_review_loop(
    model: BaseChatModel,
    ctx: ReviewContext,
    tools: list[Tool],
    budget: BudgetSettings,
    system_prompt: str,
) -> LoopResult:
    """Model calls and tool runs inherit the caller's run, so a review is one trace."""
    by_name = {tool.name: tool for tool in tools}
    bound = model.bind_tools([submit_tool_schema(ctx.follow_up), *(t.schema for t in tools)])
    model_cls = submission_model(ctx.follow_up)
    messages: list[BaseMessage] = [SystemMessage(system_prompt), HumanMessage(ctx.user_message)]
    result = LoopResult(submission=None)

    while result.turns < budget.max_model_turns:
        result.turns += 1
        reply = await bound.ainvoke(messages)
        assert isinstance(reply, AIMessage)
        messages.append(reply)
        if not reply.tool_calls:
            result.events.append({"type": "text_reply", "chars": len(str(reply.content))})
            messages.append(HumanMessage(NUDGE))
            continue
        accepted: FirstReviewSubmission | None = None
        for call in reply.tool_calls:
            name, args, call_id = call["name"], call.get("args") or {}, call.get("id") or ""
            if name == SUBMIT_TOOL:
                result.submit_attempts += 1
                outcome, accepted_now = _check_submission(model_cls, args, ctx, budget)
                accepted = accepted or accepted_now
                result.events.append(
                    {"type": "submit", "accepted": accepted_now is not None, "result": outcome}
                )
            elif name in by_name:
                if result.tool_calls >= budget.max_tool_calls:
                    outcome = (
                        f"The tool budget of {budget.max_tool_calls} calls is used up. "
                        "Finish the review with the information you have."
                    )
                else:
                    result.tool_calls += 1
                    outcome = await by_name[name].run(args if isinstance(args, dict) else {})
                result.events.append({"type": name, "args": args, "result_chars": len(outcome)})
            else:
                names = ", ".join([*by_name, "submit_review"])
                outcome = f"Unknown tool {name!r}; available tools: {names}."
                result.events.append({"type": "unknown_tool", "name": name})
            messages.append(ToolMessage(outcome, tool_call_id=call_id, name=name))
        if accepted is not None:
            result.submission = accepted
            return result
        if result.submit_attempts >= budget.max_submit_attempts:
            result.error = f"no valid submission after {result.submit_attempts} attempts"
            return result
    result.error = f"no submission within {budget.max_model_turns} model turns"
    return result


def _check_submission(
    model_cls: type[FirstReviewSubmission],
    args: dict[str, Any] | str,
    ctx: ReviewContext,
    budget: BudgetSettings,
) -> tuple[str, FirstReviewSubmission | None]:
    if isinstance(args, str):
        try:
            args = json.loads(args)
        except json.JSONDecodeError:
            return "The submit_review arguments are not valid JSON; send them as an object.", None
    try:
        submission = model_cls.model_validate(args)
    except ValidationError as err:
        return format_validation_error(err), None
    issues = validate_submission(submission, ctx, budget)
    if issues:
        return format_issues(issues), None
    return ACCEPTED, submission
