"""Settings loaded from a TOML file (optional) and ``GERRIT_REVIEWER_*`` environment variables.

Environment variables override the file, so secrets can stay out of it, e.g.
``GERRIT_REVIEWER_GERRIT__HTTP_PASSWORD`` or ``GERRIT_REVIEWER_LLM__API_KEY``.
"""

from __future__ import annotations

import os
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, Field, SecretStr
from pydantic_settings import (
    BaseSettings,
    PydanticBaseSettingsSource,
    SettingsConfigDict,
    TomlConfigSettingsSource,
)

NotifyHandling = Literal["NONE", "OWNER", "OWNER_REVIEWERS", "ALL"]


class GerritSettings(BaseModel):
    url: str = ""
    username: str | None = None
    http_password: SecretStr | None = None
    # Discovered through /accounts/self when unset.
    bot_account_id: int | None = None
    timeout_s: float = 30.0
    verify_tls: bool = True
    max_parallel_requests: int = 8
    # Hosts that `review --publish` may write to; empty means only the host of `url`.
    publish_hosts: list[str] = Field(default_factory=list)
    # Force capabilities regardless of the detected server version, e.g. {"fix_suggestions": false}.
    capability_overrides: dict[str, bool] = Field(default_factory=dict)
    ssh_host: str | None = None
    ssh_port: int = 29418
    ssh_username: str | None = None
    ssh_key_path: str | None = None
    ssh_known_hosts: str | None = None


class LLMSettings(BaseModel):
    base_url: str | None = None
    model: str = ""
    api_key: SecretStr | None = None
    temperature: float | None = None
    timeout_s: float = 180.0
    max_retries: int = 2
    max_output_tokens: int | None = None


class PolicySettings(BaseModel):
    # None disables voting.
    label: str | None = "Code-Review"
    approve_value: int = 1
    reject_value: int = -1
    tag: str = "ai-review"
    language: str = "中文"
    notify: NotifyHandling | None = None
    # Empty means every project.
    projects: list[str] = Field(default_factory=list)
    opt_out_hashtag: str = "no-ai-review"
    trigger_phrase: str = "/ai-review"
    review_wip: bool = False
    review_private: bool = False
    attention_reason: str = "AI review has unresolved comments"
    # Reply text used when the model resolves a thread without writing a reply.
    resolve_reply: str = "Done"
    # Review guidelines read from the target branch (not the change) and added to the prompt.
    guideline_files: list[str] = Field(default_factory=lambda: ["REVIEW_GUIDELINES.md"])
    max_guideline_chars: int = 8000


class BudgetSettings(BaseModel):
    context_lines: int = 3
    max_rendered_chars: int = 200_000
    # Checked from the file list before any diff is fetched.
    max_files: int = 300
    max_changed_lines: int = 20_000
    # Larger files (old or new version) are listed without content; also caps read_file.
    max_file_bytes: int = 2_000_000
    # Old plus new size of the files whose diffs are fetched for one patch set.
    max_total_bytes: int = 50_000_000
    # Stored diffs of a patch set beyond this size lose the middle of long unchanged regions,
    # largest files first, keeping keep_common_lines on each side. read_file then reads those
    # files from Gerrit, and follow-up reviews map old comment lines less exactly.
    max_diff_bytes: int = 4_000_000
    keep_common_lines: int = 50
    max_model_turns: int = 30
    max_tool_calls: int = 20
    max_read_lines: int = 400
    max_submit_attempts: int = 3
    max_comments: int = 30
    max_runs_per_change_per_day: int = 20


class DispatcherSettings(BaseModel):
    debounce_s: float = 180.0
    # A steady stream of events postpones a review at most this long.
    max_debounce_s: float = 900.0
    max_concurrency: int = 4
    poll_interval_s: float = 60.0
    # How far back the first poll looks.
    poll_lookback_s: float = 3600.0
    use_stream_events: bool = False
    http_enabled: bool = False
    http_host: str = "127.0.0.1"
    http_port: int = 8095
    http_secret: SecretStr | None = None
    allowed_ips: list[str] = Field(default_factory=list)
    aegra_url: str = "http://127.0.0.1:8000"
    aegra_api_key: SecretStr | None = None
    assistant_id: str = "gerrit_review"
    # Run reviews in this process instead of on Aegra.
    in_process: bool = False
    # A review still running after this long is cancelled and counts as a failure.
    run_timeout_s: float = 1800.0
    # Failed reviews (errors, timeouts) are retried this many times, after
    # retry_backoff_s, then twice that, and so on.
    max_retries: int = 3
    retry_backoff_s: float = 60.0


class MirrorSettings(BaseModel):
    """Local git mirrors that back the search_code and list_files tools."""

    enabled: bool = False
    dir: Path = Path(".cache/mirrors")
    # Git URL of a project; "{project}" is replaced. Default: <gerrit.url>/a/<project>.
    url_template: str | None = None
    timeout_s: float = 300.0
    max_results: int = 50


class TracingSettings(BaseModel):
    # Trace reviews run in this process and score reviews run on Aegra (which traces them
    # itself) in Langfuse; credentials come from the LANGFUSE_* variables.
    langfuse: bool = False


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_prefix="GERRIT_REVIEWER_",
        env_nested_delimiter="__",
        extra="ignore",
    )

    gerrit: GerritSettings = Field(default_factory=GerritSettings)
    llm: LLMSettings = Field(default_factory=LLMSettings)
    policy: PolicySettings = Field(default_factory=PolicySettings)
    budget: BudgetSettings = Field(default_factory=BudgetSettings)
    dispatcher: DispatcherSettings = Field(default_factory=DispatcherSettings)
    tracing: TracingSettings = Field(default_factory=TracingSettings)
    mirror: MirrorSettings = Field(default_factory=MirrorSettings)
    snapshot_dir: Path = Path(".snapshots")
    runs_dir: Path = Path(".runs")
    prompt_version: str = "v1"


def load_settings(config_path: str | Path | None = None) -> Settings:
    """Load settings; ``config_path`` defaults to ``$GERRIT_REVIEWER_CONFIG``."""
    path = config_path or os.environ.get("GERRIT_REVIEWER_CONFIG")
    if not path:
        return Settings()
    toml_path = Path(path)
    if not toml_path.is_file():
        raise FileNotFoundError(f"config file not found: {toml_path}")

    class _FileSettings(Settings):
        model_config = SettingsConfigDict(
            env_prefix="GERRIT_REVIEWER_",
            env_nested_delimiter="__",
            extra="ignore",
            toml_file=toml_path,
        )

        @classmethod
        def settings_customise_sources(
            cls,
            settings_cls: type[BaseSettings],
            init_settings: PydanticBaseSettingsSource,
            env_settings: PydanticBaseSettingsSource,
            dotenv_settings: PydanticBaseSettingsSource,
            file_secret_settings: PydanticBaseSettingsSource,
        ) -> tuple[PydanticBaseSettingsSource, ...]:
            return (
                init_settings,
                env_settings,
                dotenv_settings,
                TomlConfigSettingsSource(settings_cls),
                file_secret_settings,
            )

    return _FileSettings()
