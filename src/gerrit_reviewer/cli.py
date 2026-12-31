"""Command line entry point: ``gerrit-reviewer``."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import TYPE_CHECKING, Annotated, Any

import typer

from gerrit_reviewer.config import Settings, load_settings

if TYPE_CHECKING:
    from gerrit_reviewer.tracing import ReviewRun

app = typer.Typer(
    no_args_is_help=True, add_completion=False, help="Interactive AI reviewer for Gerrit."
)

ConfigOption = Annotated[
    Path | None,
    typer.Option("--config", "-c", help="TOML settings file (default: $GERRIT_REVIEWER_CONFIG)."),
]
ForceOption = Annotated[
    str | None,
    typer.Option(
        "--force", help="Review kind to run regardless of the planner: first_review or follow_up."
    ),
]
AnchorOption = Annotated[
    int | None,
    typer.Option("--anchor-ps", help="Patch set of the earlier review, for follow_up."),
]


def _settings(config: Path | None) -> Settings:
    return load_settings(config)


def _dump(data: Any) -> str:
    return json.dumps(data, ensure_ascii=False, indent=2)


def _check_force(force: str | None) -> str | None:
    if force not in (None, "first_review", "follow_up"):
        raise typer.BadParameter("--force must be first_review or follow_up")
    return force


@app.command()
def fetch(
    change: Annotated[str, typer.Argument(help="Change number or id.")],
    config: ConfigOption = None,
    force: ForceOption = None,
    anchor_ps: AnchorOption = None,
    out: Annotated[
        Path | None, typer.Option(help="Output file (default: <snapshot_dir>/<change>.json).")
    ] = None,
) -> None:
    """Fetch a change snapshot (read-only) for offline rendering and replay."""
    from gerrit_reviewer.gerrit.snapshot import fetch_change_state, fetch_snapshot
    from gerrit_reviewer.planner import decide
    from gerrit_reviewer.runtime import (
        detect_capabilities,
        make_gerrit_client,
        resolve_bot_account_id,
    )

    settings = _settings(config)
    force = _check_force(force)

    async def run() -> Path:
        async with make_gerrit_client(settings) as client:
            bot_id = await resolve_bot_account_id(client, settings)
            caps = await detect_capabilities(client, settings)
            state = await fetch_change_state(client, change, bot_account_id=bot_id)
            anchor = anchor_ps
            if anchor is None and force != "first_review":
                anchor = decide(state, settings.policy, settings.budget).anchor_patch_set
            b = settings.budget
            snapshot = await fetch_snapshot(
                client,
                state,
                caps,
                anchor_patch_set=anchor,
                guideline_files=settings.policy.guideline_files,
                max_guideline_bytes=4 * settings.policy.max_guideline_chars,
                # Whole files, so that read_file works when the snapshot is replayed offline.
                limits={
                    "max_files": b.max_files,
                    "max_changed_lines": b.max_changed_lines,
                    "max_file_bytes": b.max_file_bytes,
                    "max_total_bytes": b.max_total_bytes,
                    "keep_common_lines": None,
                },
            )
        target = out or settings.snapshot_dir / f"{snapshot.change.number}.json"
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(snapshot.model_dump_json(by_alias=True, indent=1), encoding="utf-8")
        return target

    typer.echo(f"snapshot written to {asyncio.run(run())}")


@app.command()
def render(
    snapshot: Annotated[
        Path, typer.Argument(help="Snapshot file written by `fetch` (or a run record).")
    ],
    config: ConfigOption = None,
    force: ForceOption = None,
) -> None:
    """Print exactly what the model would see for a snapshot."""
    from gerrit_reviewer.agent.context import build_context
    from gerrit_reviewer.planner import ReviewKind

    settings = _settings(config)
    snap = _load_snapshot(snapshot)
    kind: ReviewKind = _check_force(force) or ("follow_up" if snap.anchor else "first_review")  # type: ignore[assignment]
    ctx = build_context(
        snap, kind, context_lines=settings.budget.context_lines, tag_prefix=settings.policy.tag
    )
    typer.echo(ctx.user_message, nl=False)


@app.command()
def review(
    change: Annotated[str, typer.Argument(help="Change number or id.")],
    config: ConfigOption = None,
    publish: Annotated[bool, typer.Option("--publish", help="Post the review to Gerrit.")] = False,
    force: ForceOption = None,
    anchor_ps: AnchorOption = None,
    show_input: Annotated[bool, typer.Option(help="Print the text given to the model.")] = False,
) -> None:
    """Review a change. Without --publish this is a dry run that prints the planned requests."""
    from gerrit_reviewer.agent.graph import build_graph, deps_from_settings
    from gerrit_reviewer.gerrit.snapshot import host_of
    from gerrit_reviewer.tracing import review_run

    settings = _settings(config)
    force = _check_force(force)
    deps = deps_from_settings(settings)
    graph = build_graph(lambda _cfg: deps)
    run = review_run(settings, host=host_of(settings.gerrit.url), change=change, trigger="cli")
    request = {
        "change": change,
        "publish": publish,
        "force": force,
        "anchor_patch_set": anchor_ps,
        "trigger": "cli",
    }
    state = asyncio.run(graph.ainvoke({"request": request}, run.config))
    _report(settings, state, show_input=show_input)
    _trace_outcome(settings, run, state)


@app.command()
def replay(
    record: Annotated[Path, typer.Argument(help="Snapshot file or run record to review again.")],
    config: ConfigOption = None,
    model: Annotated[
        str | None, typer.Option(help="Model name to use instead of llm.model.")
    ] = None,
    prompt_version: Annotated[str | None, typer.Option(help="Prompt version to use.")] = None,
    force: ForceOption = None,
    show_input: Annotated[bool, typer.Option(help="Print the text given to the model.")] = False,
) -> None:
    """Review a stored snapshot offline (no Gerrit access, never publishes)."""
    from gerrit_reviewer.agent.graph import build_graph, deps_from_settings
    from gerrit_reviewer.tracing import review_run

    settings = _settings(config)
    if model:
        settings = settings.model_copy(
            update={"llm": settings.llm.model_copy(update={"model": model})}
        )
    if prompt_version:
        settings = settings.model_copy(update={"prompt_version": prompt_version})
    snapshot = _load_snapshot(record)
    deps = deps_from_settings(settings, offline=True)
    graph = build_graph(lambda _cfg: deps)
    run = review_run(
        settings,
        host=snapshot.state.host,
        change=snapshot.change.number,
        project=snapshot.change.project,
        trigger="replay",
    )
    request = {
        "change": snapshot.change.number,
        "snapshot_input": snapshot.model_dump(mode="json", by_alias=True),
        "force": _check_force(force),
        "trigger": "replay",
    }
    state = asyncio.run(graph.ainvoke({"request": request}, run.config))
    _report(settings, state, show_input=show_input)
    _trace_outcome(settings, run, state)


@app.command("eval-case")
def eval_case(
    snapshot: Annotated[Path, typer.Argument(help="Snapshot file written by `fetch`.")],
    name: Annotated[str, typer.Option(help="Case name.")],
    split: Annotated[str, typer.Option(help="eval (for tuning) or test (held out).")] = "eval",
    out: Annotated[Path | None, typer.Option(help="Case file (default: eval/<name>.json).")] = None,
) -> None:
    """Create an evaluation case from a snapshot; fill in "expect" by hand afterwards."""
    if split not in ("eval", "test"):
        raise typer.BadParameter("--split must be eval or test")
    snap = _load_snapshot(snapshot)
    case = {
        "name": name,
        "split": split,
        "expect": {"findings": [], "thread_states": {}, "vote": None},
        "snapshot": snap.model_dump(mode="json", by_alias=True),
    }
    target = out or Path("eval") / f"{name}.json"
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(json.dumps(case, ensure_ascii=False, indent=1), encoding="utf-8")
    typer.echo(f"case written to {target}")


@app.command("eval")
def evaluate(
    cases_dir: Annotated[Path, typer.Argument(help="Directory of case files.")],
    config: ConfigOption = None,
    split: Annotated[str, typer.Option(help="eval, test or all.")] = "eval",
    model: Annotated[
        str | None, typer.Option(help="Model name to use instead of llm.model.")
    ] = None,
    prompt_version: Annotated[str | None, typer.Option(help="Prompt version to use.")] = None,
    out: Annotated[Path | None, typer.Option(help="Write the full report as JSON.")] = None,
) -> None:
    """Replay labeled cases offline with a real model and score the reviews (costs tokens)."""
    from gerrit_reviewer.evaluation import load_cases, run_eval

    if split not in ("eval", "test", "all"):
        raise typer.BadParameter("--split must be eval, test or all")
    settings = _settings(config)
    if model:
        settings = settings.model_copy(
            update={"llm": settings.llm.model_copy(update={"model": model})}
        )
    if prompt_version:
        settings = settings.model_copy(update={"prompt_version": prompt_version})
    cases = load_cases(cases_dir, split)  # type: ignore[arg-type]
    if not cases:
        raise typer.BadParameter(f"no {split} cases in {cases_dir}")
    report = asyncio.run(run_eval(cases, settings, split=split))
    if report.experiment:
        typer.echo(f"langfuse experiment: {report.experiment}")
    for result in report.cases:
        typer.echo(
            f"{result.name:30} {result.status or '-':10} found {result.found_findings}/"
            f"{result.expected_findings}  unexpected {result.unexpected_comments}  "
            f"attempts {result.submit_attempts}"
        )
    typer.echo(f"summary: {_dump(report.summary)}")
    if out:
        out.write_text(report.model_dump_json(indent=1), encoding="utf-8")


@app.command()
def serve(
    config: ConfigOption = None,
    verbose: Annotated[bool, typer.Option("--verbose", "-v", help="Debug logging.")] = False,
) -> None:
    """Run the dispatcher: event sources, scheduling and review runs."""
    import logging

    from gerrit_reviewer.dispatcher.service import run_service

    logging.basicConfig(
        level=logging.DEBUG if verbose else logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    asyncio.run(run_service(_settings(config)))


@app.command()
def trigger(
    change: Annotated[int, typer.Argument(help="Change number.")],
    config: ConfigOption = None,
    url: Annotated[
        str | None, typer.Option(help="Dispatcher base URL (default: from dispatcher settings).")
    ] = None,
) -> None:
    """Ask a running dispatcher to consider a change (for CI jobs)."""
    import httpx

    settings = _settings(config)
    d = settings.dispatcher
    if d.http_secret is None:
        raise typer.BadParameter("dispatcher.http_secret is not set")
    host = "127.0.0.1" if d.http_host in ("0.0.0.0", "::") else d.http_host
    base = (url or f"http://{host}:{d.http_port}").rstrip("/")
    resp = httpx.post(
        f"{base}/hooks/{d.http_secret.get_secret_value()}/trigger",
        json={"change": change},
        timeout=30,
    )
    resp.raise_for_status()
    typer.echo(resp.text)


def _load_snapshot(path: Path):
    from gerrit_reviewer.gerrit.snapshot import ChangeSnapshot

    data = json.loads(path.read_text(encoding="utf-8"))
    if "snapshot" in data and "state" not in data:
        data = data["snapshot"]
    return ChangeSnapshot.model_validate(data)


def _trace_outcome(settings: Settings, run: ReviewRun, state: dict[str, Any]) -> None:
    from gerrit_reviewer.tracing import flush, record_outcome

    if settings.tracing.langfuse:
        record_outcome(settings, run.run_id, state)
        flush(settings)
        typer.echo(f"langfuse trace: {run.run_id}")


def _report(settings: Settings, state: dict[str, Any], *, show_input: bool) -> None:
    rendered = state.get("rendered") or {}
    if show_input and rendered.get("user_message"):
        typer.echo("===== model input =====")
        typer.echo(rendered["user_message"])
    typer.echo(f"status: {state.get('status')}")
    if state.get("error"):
        typer.echo(f"error: {state['error']}")
    if state.get("decision"):
        typer.echo(f"decision: {_dump(state['decision'])}")
    if rendered:
        typer.echo(
            f"rendered: {rendered.get('chars')} chars, {rendered.get('files')} files, "
            f"{rendered.get('hunks')} hunks"
        )
    if state.get("loop"):
        loop = {k: v for k, v in state["loop"].items() if k != "events"}
        typer.echo(f"loop: {_dump(loop)}")
    if state.get("submission"):
        typer.echo(f"submission: {_dump(state['submission'])}")
    if state.get("plan"):
        typer.echo(f"gerrit plan: {_dump(state['plan'])}")
    if state.get("publish_result"):
        typer.echo(f"publish result: {_dump(state['publish_result'])}")
    if state.get("snapshot"):
        path = (
            settings.runs_dir
            / f"{state['snapshot']['state']['change']['_number']}-{state['run_id']}.json"
        )
        path.parent.mkdir(parents=True, exist_ok=True)
        record = {key: value for key, value in state.items() if key != "request"}
        record["request"] = {
            k: v for k, v in (state.get("request") or {}).items() if k != "snapshot_input"
        }
        path.write_text(json.dumps(record, ensure_ascii=False, indent=1), encoding="utf-8")
        typer.echo(f"run record: {path}")


def main() -> None:
    app()


if __name__ == "__main__":
    main()
