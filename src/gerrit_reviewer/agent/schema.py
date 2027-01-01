"""The structured result the model submits through the ``submit_review`` tool."""

from __future__ import annotations

from typing import Any, Literal

from langchain_core.utils.function_calling import convert_to_openai_tool
from pydantic import BaseModel, Field

SUBMIT_TOOL = "submit_review"
SUBMIT_DESCRIPTION = (
    "Submit the finished review. The result either accepts it or lists problems to fix; "
    "after fixing them, submit again."
)


class NewComment(BaseModel):
    path: str = Field(
        description=(
            "File path exactly as in a file heading; /COMMIT_MSG for the commit message; "
            "/PATCHSET_LEVEL for a comment about the change as a whole."
        )
    )
    line: int | None = Field(
        default=None,
        ge=1,
        description=(
            "Last line the comment is about: a new-file line number shown in the diff or "
            "returned by read_file. Omit only for /PATCHSET_LEVEL."
        ),
    )
    start_line: int | None = Field(
        default=None,
        ge=1,
        description="First line when the comment covers several lines; omit for a single line.",
    )
    message: str = Field(min_length=1, description="The comment, in Markdown.")
    requires_action: bool = Field(
        description=(
            "true if the owner must address this before the change is acceptable; "
            "false for optional remarks."
        )
    )
    suggestion: str | None = Field(
        default=None,
        description=(
            "Replacement code for lines start_line..line (or just line): complete lines with "
            "the file's indentation, without line numbers or diff markers. An empty string "
            "deletes the lines. Omit unless you propose concrete code."
        ),
    )


class ThreadAction(BaseModel):
    thread_id: str = Field(description="The comment id in the heading of one of your discussions.")
    state: Literal["resolved", "unresolved"] = Field(
        description=(
            "resolved: the concern is addressed or withdrawn. unresolved: it still needs action."
        )
    )
    reply: str | None = Field(
        default=None,
        description="Reply posted to the discussion; required when it stays or becomes unresolved.",
    )


class FirstReviewSubmission(BaseModel):
    summary: str = Field(
        min_length=1,
        description=(
            "Message to the change owner: overall assessment and the most important points, "
            "without repeating individual comments."
        ),
    )
    comments: list[NewComment] = Field(default_factory=list, description="New inline comments.")


class FollowUpSubmission(FirstReviewSubmission):
    thread_actions: list[ThreadAction] = Field(
        default_factory=list,
        description="What happens to each of your discussions that needs a decision.",
    )


Submission = FirstReviewSubmission | FollowUpSubmission


def submission_model(follow_up: bool) -> type[FirstReviewSubmission]:
    return FollowUpSubmission if follow_up else FirstReviewSubmission


def submit_tool_schema(follow_up: bool) -> dict[str, Any]:
    tool = convert_to_openai_tool(submission_model(follow_up))
    tool["function"]["name"] = SUBMIT_TOOL
    tool["function"]["description"] = SUBMIT_DESCRIPTION
    return tool


def thread_actions(submission: FirstReviewSubmission) -> list[ThreadAction]:
    return list(getattr(submission, "thread_actions", []))
