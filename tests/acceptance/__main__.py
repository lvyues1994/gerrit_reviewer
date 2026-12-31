"""Local acceptance environment: Gerrit, Aegra and the dispatcher with every event source.

From the repository root:

    .venv/bin/python -m tests.acceptance start    # start or resume in the background
    .venv/bin/python -m tests.acceptance status
    .venv/bin/python -m tests.acceptance stop     # stop; the data is kept
    .venv/bin/python -m tests.acceptance down     # stop and delete all data
    .venv/bin/python -m tests.acceptance run      # like start, in the foreground

Everything lives in .cache/acceptance/ and listens on 127.0.0.1 only. Reviews come from the
rule-based demo model (tests/acceptance/demo_model.py) unless .cache/acceptance/llm.env names
an OpenAI-compatible endpoint. .cache/acceptance/ACCEPTANCE.md explains how to use it.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import os
import secrets
import shlex
import shutil
import signal
import socket
import subprocess
import sys
import time
import urllib.request
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, quote, urlparse

import httpx

from tests.integration.aegra_server import AEGRA_VENV, aegra_available, stop_postgres
from tests.integration.gerrit_server import ADMIN, CACHE, REPO_ROOT, ensure_war, free_ports

ROOT = CACHE / "acceptance"
LOGS = ROOT / "logs"
STATE = ROOT / "state.json"
PIDS = ROOT / "pids.json"
SUPERVISOR_PID = ROOT / "supervisor.pid"
READY = ROOT / "ready"
LLM_ENV = ROOT / "llm.env"
LANGFUSE_ENV = ROOT / "langfuse.env"
SITE = ROOT / "gerrit" / "site"
GERRIT_HOME = ROOT / "gerrit" / "home"
PG_DATA = ROOT / "aegra" / "pg"
SSH_DIR = ROOT / "bot-ssh"
WORKSPACE = ROOT / "workspace" / "demo"
PROJECT = "demo"
BOT = "ai-reviewer"
DEV = "dev"
DEV_EMAIL = "dev@example.com"
DEMO_MODEL = "demo-rules"
PREFERRED_PORTS = {
    "gerrit_http": 8080,
    "gerrit_ssh": 29418,
    "aegra": 8000,
    "dispatcher": 8095,
    "demo_model": 8096,
}
LOCAL = "127.0.0.1,localhost"
# Child processes, with what their command line must contain to be recognised as ours.
MARKERS = {"gerrit": str(SITE), "aegra": "aegra", "dispatcher": "gerrit-reviewer"}

LLM_TEMPLATE = """\
# 审查用的模型。BASE_URL 留空时使用本地演示模型（规则固定，不花钱，代码不出本机）。
# 换成真实模型：填好三项（任意支持 tool calling 的 OpenAI 兼容端点），然后运行
#   .venv/bin/python -m tests.acceptance stop && .venv/bin/python -m tests.acceptance start
GERRIT_REVIEWER_LLM__BASE_URL=
GERRIT_REVIEWER_LLM__MODEL=
GERRIT_REVIEWER_LLM__API_KEY=
"""

LANGFUSE_TEMPLATE = """\
# Langfuse（可选）。三项都填好后 stop 再 start：Aegra 把每次审查的 trace 发过去，
# dispatcher 给它附上结果评分；.cache/acceptance/gerrit-reviewer 的 review、replay、eval 也会上报。
LANGFUSE_BASE_URL=
LANGFUSE_PUBLIC_KEY=
LANGFUSE_SECRET_KEY=
"""

DEMO_FILES = {
    "README.md": "# demo\n\n验收用的示例项目：一个很小的统计库。\n",
    "REVIEW_GUIDELINES.md": (
        "# 审查指南\n\n"
        "- 公开函数在头文件里写明前置条件。\n"
        "- 不用裸 new/delete，用 RAII 管理资源。\n"
        "- 新代码不留 TODO/FIXME；确需保留时写明跟踪单号。\n"
    ),
    "CMakeLists.txt": (
        "cmake_minimum_required(VERSION 3.20)\n"
        "project(demo CXX)\n"
        "set(CMAKE_CXX_STANDARD 20)\n"
        "add_library(stats src/stats.cpp)\n"
        "target_include_directories(stats PUBLIC include)\n"
    ),
    "include/stats.h": (
        "#pragma once\n\n"
        "#include <span>\n\n"
        "namespace demo {\n\n"
        "// Arithmetic mean of the values; 0 for an empty span.\n"
        "double mean(std::span<const double> values);\n\n"
        "// Largest value; the span must not be empty.\n"
        "double max_value(std::span<const double> values);\n\n"
        "}  // namespace demo\n"
    ),
    "src/stats.cpp": (
        '#include "stats.h"\n\n'
        "#include <algorithm>\n"
        "#include <numeric>\n\n"
        "namespace demo {\n\n"
        "double mean(std::span<const double> values) {\n"
        "    if (values.empty()) {\n"
        "        return 0.0;\n"
        "    }\n"
        "    return std::accumulate(values.begin(), values.end(), 0.0) / values.size();\n"
        "}\n\n"
        "double max_value(std::span<const double> values) {\n"
        "    return *std::max_element(values.begin(), values.end());\n"
        "}\n\n"
        "}  // namespace demo\n"
    ),
}


def log(message: str) -> None:
    print(time.strftime("%H:%M:%S"), message, flush=True)


def write_private(path: Path, text: str, mode: int = 0o600) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, mode)
    with os.fdopen(fd, "w", encoding="utf-8") as out:
        out.write(text)
    os.chmod(tmp, mode)
    tmp.replace(path)


def load_state() -> dict[str, Any]:
    return json.loads(STATE.read_text()) if STATE.exists() else {}


def save_state(state: dict[str, Any]) -> None:
    write_private(STATE, json.dumps(state, indent=1))


def port_free(port: int) -> bool:
    # Like the servers, ignore connections of an earlier run still in TIME_WAIT.
    with socket.socket() as probe:
        probe.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            probe.bind(("127.0.0.1", port))
        except OSError:
            return False
    return True


def new_state() -> dict[str, Any]:
    ports = {
        name: port if port_free(port) else free_ports(1)[0]
        for name, port in PREFERRED_PORTS.items()
    }
    return {
        "ports": ports,
        "dev_password": secrets.token_urlsafe(16),
        "bot_password": secrets.token_urlsafe(16),
        "hook_secret": secrets.token_hex(16),
        "bootstrapped": False,
    }


def gerrit_url(state: dict[str, Any]) -> str:
    return f"http://127.0.0.1:{state['ports']['gerrit_http']}"


def base_env() -> dict[str, str]:
    """The caller's environment without reviewer settings, with direct local connections."""
    env = {k: v for k, v in os.environ.items() if not k.startswith("GERRIT_REVIEWER_")}
    return {**env, "NO_PROXY": LOCAL, "no_proxy": LOCAL}


def git_env() -> dict[str, str]:
    home = ROOT / "git-home"
    home.mkdir(parents=True, exist_ok=True)
    return {
        **base_env(),
        "HOME": str(home),
        "GIT_CONFIG_GLOBAL": os.devnull,
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_TERMINAL_PROMPT": "0",
    }


def http_get(url: str, timeout: float = 2.0) -> bytes:
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    with opener.open(url, timeout=timeout) as resp:
        return resp.read()


def wait_http(url: str, process: subprocess.Popen[bytes] | None, timeout: float, name: str) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if process is not None and process.poll() is not None:
            raise RuntimeError(f"{name} exited during startup; see {LOGS / name}.log")
        try:
            http_get(url)
            return
        except OSError:
            time.sleep(1)
    raise RuntimeError(f"{name} did not become ready in {timeout:.0f}s; see {LOGS / name}.log")


def spawn(name: str, argv: list[str], env: dict[str, str], cwd: Path) -> subprocess.Popen[bytes]:
    LOGS.mkdir(parents=True, exist_ok=True)
    with (LOGS / f"{name}.log").open("ab") as out:
        return subprocess.Popen(
            argv,
            env=env,
            cwd=cwd,
            stdin=subprocess.DEVNULL,
            stdout=out,
            stderr=subprocess.STDOUT,
            start_new_session=True,
        )


def stop_group(process: subprocess.Popen[bytes] | None, timeout: float) -> None:
    if process is None or process.poll() is not None:
        return
    with contextlib.suppress(ProcessLookupError):
        os.killpg(process.pid, signal.SIGTERM)
    try:
        process.wait(timeout=timeout)
    except subprocess.TimeoutExpired:
        with contextlib.suppress(ProcessLookupError):
            os.killpg(process.pid, signal.SIGKILL)
        process.wait(timeout=30)


# --- Gerrit ---------------------------------------------------------------------------------


def java() -> list[str]:
    war = str(ensure_war())
    return [shutil.which("java") or "java", "-Xmx1g", f"-Duser.home={GERRIT_HOME}", "-jar", war]


def gerrit_env() -> dict[str, str]:
    return {
        **base_env(),
        "HOME": str(GERRIT_HOME),
        "XDG_CONFIG_HOME": str(GERRIT_HOME / ".config"),
        "GIT_CONFIG_NOSYSTEM": "1",
    }


def init_gerrit(state: dict[str, Any]) -> None:
    if (SITE / "etc" / "gerrit.config").exists():
        return
    log("initialising the Gerrit site")
    GERRIT_HOME.mkdir(parents=True, exist_ok=True)
    partial = SITE.with_name("site.partial")
    shutil.rmtree(partial, ignore_errors=True)
    subprocess.run(
        [*java(), "init", "--batch", "--dev", "--no-auto-start", "--install-plugin", "webhooks",
         "--skip-all-downloads", "-d", str(partial)],
        env=gerrit_env(), check=True, capture_output=True, timeout=600,
    )  # fmt: skip
    http, ssh = state["ports"]["gerrit_http"], state["ports"]["gerrit_ssh"]
    for key, value in (
        ("gerrit.canonicalWebUrl", f"http://127.0.0.1:{http}/"),
        ("httpd.listenUrl", f"http://127.0.0.1:{http}/"),
        ("sshd.listenAddress", f"127.0.0.1:{ssh}"),
        ("sendemail.enable", "false"),
        # Off by default; without it Gerrit rejects comments carrying fix suggestions.
        ("experiments.enabled", "GerritBackendFeature__allow_fix_suggestions_in_comments"),
    ):
        config = str(partial / "etc" / "gerrit.config")
        subprocess.run(["git", "config", "-f", config, key, value], env=gerrit_env(), check=True)
    partial.rename(SITE)


def start_gerrit(state: dict[str, Any]) -> subprocess.Popen[bytes]:
    process = spawn(
        "gerrit", [*java(), "daemon", "-d", str(SITE), "--console-log"], gerrit_env(), ROOT
    )
    wait_http(f"{gerrit_url(state)}/config/server/version", process, 300, "gerrit")
    return process


async def bootstrap(state: dict[str, Any]) -> None:
    """Accounts, permissions, the demo project and its webhook; runs once."""
    import asyncssh

    from gerrit_reviewer.dispatcher.events import STREAM_SUBSCRIPTIONS

    async with httpx.AsyncClient(
        base_url=f"{gerrit_url(state)}/a", auth=ADMIN, timeout=120, trust_env=False
    ) as http:

        async def call(method: str, path: str, **kwargs: Any) -> Any:
            resp = await http.request(method, path, **kwargs)
            resp.raise_for_status()
            text = resp.text
            return json.loads(text[4:]) if text.startswith(")]}'") else None

        async def submit_files(branch: str, subject: str, files: dict[str, str]) -> None:
            change = await call(
                "POST", "/changes/", json={"project": PROJECT, "branch": branch, "subject": subject}
            )
            number = change["_number"]
            for path, content in files.items():
                await call(
                    "PUT",
                    f"/changes/{number}/edit/{quote(path, safe='')}",
                    content=content.encode(),
                    headers={"Content-Type": "application/octet-stream"},
                )
            await call("POST", f"/changes/{number}/edit:publish", json={"notify": "NONE"})
            review = {"labels": {"Code-Review": 2}}
            await call("POST", f"/changes/{number}/revisions/current/review", json=review)
            await call("POST", f"/changes/{number}/submit", json={})

        service_users = quote("Service Users", safe="")
        await call(
            "PUT",
            f"/accounts/{DEV}",
            json={"name": "Developer", "email": DEV_EMAIL, "http_password": state["dev_password"]},
        )
        await call(
            "PUT",
            f"/accounts/{BOT}",
            json={"name": "AI Reviewer", "http_password": state["bot_password"]},
        )
        await call("PUT", f"/groups/{service_users}/members/{BOT}")

        key = asyncssh.generate_private_key("ssh-ed25519")
        SSH_DIR.mkdir(mode=0o700, parents=True, exist_ok=True)
        key.write_private_key(str(SSH_DIR / "id_ed25519"))
        os.chmod(SSH_DIR / "id_ed25519", 0o600)
        await call(
            "POST",
            f"/accounts/{BOT}/sshkeys",
            content=key.export_public_key(),
            headers={"Content-Type": "text/plain"},
        )
        group = await call("GET", f"/groups/{service_users}")
        rules = {"rules": {group["id"]: {"action": "ALLOW"}}}
        access = {"add": {"GLOBAL_CAPABILITIES": {"permissions": {"streamEvents": rules}}}}
        await call("POST", "/projects/All-Projects/access", json=access)

        await call(
            "PUT",
            f"/projects/{PROJECT}",
            json={
                "description": "Demo project for the AI reviewer",
                "create_empty_commit": True,
                "branches": ["main"],
            },
        )
        await submit_files("main", "Add the demo project", DEMO_FILES)
        hook = f"http://127.0.0.1:{state['ports']['dispatcher']}/hooks/{state['hook_secret']}"
        events = "".join(f"  event = {kind}\n" for kind in STREAM_SUBSCRIPTIONS)
        webhooks = f'[remote "ai-reviewer"]\n  url = {hook}/gerrit\n{events}'
        await submit_files(
            "refs/meta/config", "Send events to the AI reviewer", {"webhooks.config": webhooks}
        )


def write_known_hosts(state: dict[str, Any]) -> None:
    port = state["ports"]["gerrit_ssh"]
    entries = []
    for pub in sorted((SITE / "etc").glob("ssh_host_*_key.pub")):
        key_type, key = pub.read_text().split()[:2]
        entries.append(f"[127.0.0.1]:{port} {key_type} {key}")
    write_private(SSH_DIR / "known_hosts", "\n".join(entries) + "\n")


def clone_workspace(state: dict[str, Any]) -> None:
    """A clone of the demo project set up for `dev`, with the Change-Id hook."""
    if WORKSPACE.exists():
        return
    url = gerrit_url(state)
    credentials = ROOT / "git-credentials"
    port = state["ports"]["gerrit_http"]
    write_private(credentials, f"http://{DEV}:{state['dev_password']}@127.0.0.1:{port}\n")
    WORKSPACE.parent.mkdir(parents=True, exist_ok=True)
    subprocess.run(
        ["git", "clone", "--quiet",
         # Only this file supplies credentials; helpers from the user's config are not asked.
         "-c", "credential.helper=", "-c", f"credential.helper=store --file={credentials}",
         "-c", "user.name=Developer", "-c", f"user.email={DEV_EMAIL}",
         f"{url}/a/{PROJECT}", str(WORKSPACE)],
        env=git_env(), check=True, capture_output=True, timeout=120,
    )  # fmt: skip
    hook = WORKSPACE / ".git" / "hooks" / "commit-msg"
    hook.write_bytes(http_get(f"{url}/tools/hooks/commit-msg", timeout=30))
    hook.chmod(0o755)


# --- Reviewer configuration -----------------------------------------------------------------


def read_env_file(path: Path, template: str) -> dict[str, str]:
    """The non-empty KEY=value lines of a user-edited file, created from a template."""
    if not path.exists():
        write_private(path, template)
    values: dict[str, str] = {}
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if line and not line.startswith("#") and "=" in line:
            key, value = line.split("=", 1)
            if value.strip().strip("'\""):
                values[key.strip()] = value.strip().strip("'\"")
    return values


def read_langfuse_env() -> dict[str, str]:
    values = read_env_file(LANGFUSE_ENV, LANGFUSE_TEMPLATE)
    keys = ("LANGFUSE_BASE_URL", "LANGFUSE_PUBLIC_KEY", "LANGFUSE_SECRET_KEY")
    missing = [key for key in keys if not values.get(key)]
    if len(missing) == len(keys):
        return {}
    if missing:
        raise RuntimeError(f"{LANGFUSE_ENV}: set {' and '.join(missing)}, or clear all three")
    return {key: values[key] for key in keys}


def read_llm_env() -> dict[str, str]:
    values = read_env_file(LLM_ENV, LLM_TEMPLATE)
    if not values.get("GERRIT_REVIEWER_LLM__BASE_URL"):
        return {}
    missing = [
        key
        for key in ("GERRIT_REVIEWER_LLM__MODEL", "GERRIT_REVIEWER_LLM__API_KEY")
        if not values.get(key)
    ]
    if missing:
        raise RuntimeError(f"{LLM_ENV}: set {' and '.join(missing)}, or clear BASE_URL")
    return values


def write_reviewer_files(
    state: dict[str, Any], llm: dict[str, str], langfuse: dict[str, str]
) -> dict[str, str]:
    """reviewer.toml, reviewer.env and the gerrit-reviewer wrapper; returns the secrets env."""
    ports = state["ports"]
    llm_section = ""
    if not llm:
        base_url = json.dumps(f"http://127.0.0.1:{ports['demo_model']}/v1")
        llm_section = f'[llm]\nbase_url = {base_url}\nmodel = "{DEMO_MODEL}"\n\n'
    toml = (
        "# Generated by `python -m tests.acceptance`; rewritten on every start.\n"
        "[gerrit]\n"
        f"url = {json.dumps(gerrit_url(state))}\n"
        f'username = "{BOT}"\n'
        'ssh_host = "127.0.0.1"\n'
        f"ssh_port = {ports['gerrit_ssh']}\n"
        f'ssh_username = "{BOT}"\n'
        f"ssh_key_path = {json.dumps(str(SSH_DIR / 'id_ed25519'))}\n"
        f"ssh_known_hosts = {json.dumps(str(SSH_DIR / 'known_hosts'))}\n"
        "# The site enables the experiment that allows fix suggestions in comments.\n"
        "capability_overrides = { fix_suggestions = true }\n\n"
        f"{llm_section}"
        "[policy]\n"
        f'projects = ["{PROJECT}"]\n\n'
        "[mirror]\n"
        "enabled = true\n"
        f"dir = {json.dumps(str(ROOT / 'mirrors'))}\n\n"
        "[dispatcher]\n"
        "debounce_s = 15\n"
        "max_debounce_s = 60\n"
        "poll_interval_s = 30\n"
        "poll_lookback_s = 600\n"
        "use_stream_events = true\n"
        "http_enabled = true\n"
        'http_host = "127.0.0.1"\n'
        f"http_port = {ports['dispatcher']}\n"
        f'aegra_url = "http://127.0.0.1:{ports["aegra"]}"\n'
        "retry_backoff_s = 30\n"
    )
    write_private(ROOT / "reviewer.toml", toml)
    env = {
        "GERRIT_REVIEWER_CONFIG": str(ROOT / "reviewer.toml"),
        "GERRIT_REVIEWER_GERRIT__HTTP_PASSWORD": state["bot_password"],
        "GERRIT_REVIEWER_DISPATCHER__HTTP_SECRET": state["hook_secret"],
        "GERRIT_REVIEWER_LLM__API_KEY": "demo",
        **llm,
    }
    if langfuse:
        env.update(langfuse, GERRIT_REVIEWER_TRACING__LANGFUSE="true")
    lines = [f"{key}={shlex.quote(value)}" for key, value in env.items()]
    write_private(ROOT / "reviewer.env", "\n".join(lines) + "\n")
    cli = Path(sys.executable).with_name("gerrit-reviewer")
    wrapper = (
        "#!/bin/sh\n"
        "# gerrit-reviewer with the acceptance environment's settings (generated).\n"
        f"set -a\n. {shlex.quote(str(ROOT / 'reviewer.env'))}\nset +a\n"
        f'exec {shlex.quote(str(cli))} "$@"\n'
    )
    write_private(ROOT / "gerrit-reviewer", wrapper, 0o700)
    return env


def write_guide(state: dict[str, Any], llm: dict[str, str], langfuse: dict[str, str]) -> None:
    ports = state["ports"]
    url = gerrit_url(state)
    model = (
        f"`{llm['GERRIT_REVIEWER_LLM__MODEL']}` @ {llm['GERRIT_REVIEWER_LLM__BASE_URL']}"
        if llm
        else "本地演示模型（规则见下）"
    )
    workspace = WORKSPACE.relative_to(REPO_ROOT)
    tool = (ROOT / "gerrit-reviewer").relative_to(REPO_ROOT)
    tracing = langfuse["LANGFUSE_BASE_URL"] if langfuse else "未开启"
    guide = f"""# 验收环境

下面的命令都在仓库根目录 `{REPO_ROOT}` 下执行。

| | |
|---|---|
| Gerrit | {url} |
| 登录 | 右上角 Sign in，选 `{DEV}`（Developer，作为变更作者）或 `admin`（可 +2 和提交）；开发模式不需要密码 |
| 示例项目 | `{PROJECT}`，本地克隆 `{workspace}`，已配好 `{DEV}` 的凭据和 Change-Id 钩子 |
| bot | `{BOT}`（Service Users 组），只审查 `{PROJECT}` 项目 |
| 审查模型 | {model} |
| Langfuse | {tracing} |

## 提交变更

```bash
cd {workspace}
# 修改代码后
git commit -am "Add variance"
git push origin HEAD:refs/for/main
```

也可以在网页上进入 `{PROJECT}` 项目，用 Create Change 在线编辑。推送后 bot 大约 15–60 秒内开始审查。

## 验收项

1. 首次审查：评论落在对应行上；有需要处理的问题时投 Code-Review −1，并把作者加入关注集，否则投 +1。
2. 修改建议：带建议的评论可以直接应用（Apply fix）。
3. 回复：在 bot 的评论下回复，bot 复查后回复并关闭或保留讨论；你自己标记解决但问题还在时，bot 会重新打开。
4. 新补丁集：再次推送后，bot 只看变化部分，关闭已修复的讨论；问题都解决后改投 +1。
5. 主动请求：在变更上评论 `/ai-review`；或模拟 CI：`{tool} trigger <变更号>`。
6. 不审查：带 hashtag `no-ai-review`、WIP 或私有的变更 bot 不处理。
7. 运行状态：`curl http://127.0.0.1:{ports["dispatcher"]}/healthz`；Aegra 接口文档 http://127.0.0.1:{ports["aegra"]}/docs，每个变更一个 thread。
8. 命令行：`{tool} fetch <变更号>` 导出快照，`{tool} review <变更号>` 试审但不发布。
9. Langfuse（开启后）：Sessions 里每个变更一个 session；trace id 就是 Gerrit 消息 tag `ai-review~review~<run id>` 里的 run id；trace 的 metadata 有 change、project、patch_set、review_kind、trigger；评分有 review_status、review_vote、submit_attempts、tool_calls、new_comments、thread_actions。`{tool} eval <用例目录>` 会成为一次 experiment。

## 演示模型的规则

- R1 新增行行尾有空白：需要处理，附修改建议。
- R2 新增行含 TODO/FIXME：需要处理。
- R3 新增行超过 100 个字符：可选建议。

复查时，行上的问题已修掉，或你的回复里有“故意 / 有意 / 保留 / 不改 / intended”，就关闭讨论；否则保留并回复。

## 换成真实模型

在 `{LLM_ENV.relative_to(REPO_ROOT)}` 里填好三项，然后：

```bash
.venv/bin/python -m tests.acceptance stop && .venv/bin/python -m tests.acceptance start
```

被审代码会发到该端点，每次审查消耗 token。

## 开启 Langfuse

在 `{LANGFUSE_ENV.relative_to(REPO_ROOT)}` 里填好 `LANGFUSE_BASE_URL` 和一对 API key，然后 stop 再 start。trace 里有被审代码。

## 管理

- 状态：`.venv/bin/python -m tests.acceptance status`
- 停止（保留数据）：`.venv/bin/python -m tests.acceptance stop`；删除全部：`... down`
- 日志：`{LOGS.relative_to(REPO_ROOT)}/`（gerrit、aegra、dispatcher、supervisor）
- 所有端口只监听 127.0.0.1，但本机其他用户也能访问；开发登录模式下任何人都能切换成 admin，只放测试数据。
"""
    write_private(ROOT / "ACCEPTANCE.md", guide)


# --- Aegra and the dispatcher -----------------------------------------------------------------


def start_postgres(state: dict[str, Any]) -> str:
    PG_DATA.parent.mkdir(parents=True, exist_ok=True)
    uri = subprocess.check_output(
        [
            str(AEGRA_VENV / "bin" / "python"),
            "-c",
            "import pgserver, sys; s = pgserver.get_server(sys.argv[1], cleanup_mode=None); "
            "print(s.get_uri())",
            str(PG_DATA),
        ],
        text=True,
        timeout=180,
        env=base_env(),
    ).strip()
    state["pg_socket_dir"] = parse_qs(urlparse(uri).query).get("host", [""])[0]
    save_state(state)
    return uri


def start_aegra(state: dict[str, Any], uri: str, env: dict[str, str]) -> subprocess.Popen[bytes]:
    home = ROOT / "aegra" / "home"
    home.mkdir(parents=True, exist_ok=True)
    port = state["ports"]["aegra"]
    process = spawn(
        "aegra",
        [str(AEGRA_VENV / "bin" / "aegra"), "serve", "--host", "127.0.0.1", "--port", str(port)],
        {
            **base_env(),
            **env,
            "HOME": str(home),
            "DATABASE_URL": uri,
            "AEGRA_CONFIG": str(REPO_ROOT / "aegra.json"),
            "AUTH_TYPE": "noop",
            # LANGFUSE when langfuse.env is filled in.
            "OTEL_TARGETS": env.get("OTEL_TARGETS", ""),
        },
        REPO_ROOT,
    )
    wait_http(f"http://127.0.0.1:{port}/health", process, 180, "aegra")
    return process


def start_dispatcher(state: dict[str, Any], env: dict[str, str]) -> subprocess.Popen[bytes]:
    cli = str(Path(sys.executable).with_name("gerrit-reviewer"))
    process = spawn("dispatcher", [cli, "serve"], {**base_env(), **env}, ROOT)
    port = state["ports"]["dispatcher"]
    wait_http(f"http://127.0.0.1:{port}/healthz", process, 120, "dispatcher")
    return process


# --- Supervisor ---------------------------------------------------------------------------------


def _cmdline(pid: int) -> str:
    try:
        return (
            Path(f"/proc/{pid}/cmdline").read_bytes().replace(b"\0", b" ").decode(errors="replace")
        )
    except OSError:
        return ""


def running_supervisor() -> int | None:
    try:
        pid = int(SUPERVISOR_PID.read_text())
    except (OSError, ValueError):
        return None
    line = _cmdline(pid)
    return pid if "tests.acceptance" in line and " run" in line else None


def stop_leftovers() -> None:
    """Stop child process groups recorded by a supervisor that did not shut down."""
    with contextlib.suppress(OSError, ValueError):
        for name, pid in json.loads(PIDS.read_text()).items():
            if MARKERS.get(name, "\0") in _cmdline(pid):
                log(f"stopping a leftover {name} process group ({pid})")
                with contextlib.suppress(ProcessLookupError):
                    os.killpg(pid, signal.SIGTERM)
                for _ in range(60):
                    if not _cmdline(pid):
                        break
                    time.sleep(1)
                with contextlib.suppress(ProcessLookupError):
                    os.killpg(pid, signal.SIGKILL)
    PIDS.unlink(missing_ok=True)
    stop_postgres(PG_DATA)


def run() -> int:
    ROOT.mkdir(parents=True, exist_ok=True)
    os.chmod(ROOT, 0o700)
    if (pid := running_supervisor()) is not None:
        log(f"already running (supervisor {pid})")
        return 1
    stop_leftovers()
    write_private(SUPERVISOR_PID, str(os.getpid()))
    READY.unlink(missing_ok=True)
    procs: dict[str, subprocess.Popen[bytes]] = {}
    demo = None
    phase = {"ready": False, "stopping": False}

    def on_signal(signum: int, _frame: Any) -> None:
        if phase["stopping"]:
            return
        phase["stopping"] = True
        if not phase["ready"]:
            raise SystemExit(128 + signum)

    signal.signal(signal.SIGTERM, on_signal)
    signal.signal(signal.SIGINT, on_signal)

    def record() -> None:
        write_private(PIDS, json.dumps({name: p.pid for name, p in procs.items()}))

    try:
        if not aegra_available():
            raise RuntimeError(f"no Aegra virtualenv at {AEGRA_VENV}; see README (开发)")
        state = load_state() or new_state()
        save_state(state)
        busy = [f"{n}={p}" for n, p in state["ports"].items() if not port_free(p)]
        if busy:
            raise RuntimeError(f"ports in use: {', '.join(busy)}; free them or run `down`")
        init_gerrit(state)
        log("starting Gerrit")
        procs["gerrit"] = start_gerrit(state)
        record()
        if not state["bootstrapped"]:
            log("creating accounts, the demo project and its webhook")
            asyncio.run(bootstrap(state))
            write_known_hosts(state)
            clone_workspace(state)
            state["bootstrapped"] = True
            save_state(state)
        llm = read_llm_env()
        langfuse = read_langfuse_env()
        if not llm:
            from tests.acceptance.demo_model import start_demo_model

            demo, _ = start_demo_model(state["ports"]["demo_model"])
        env = write_reviewer_files(state, llm, langfuse)
        write_guide(state, llm, langfuse)
        log("starting PostgreSQL and Aegra")
        uri = start_postgres(state)
        aegra_env = {**env, "OTEL_TARGETS": "LANGFUSE"} if langfuse else env
        procs["aegra"] = start_aegra(state, uri, aegra_env)
        record()
        log("starting the dispatcher")
        procs["dispatcher"] = start_dispatcher(state, env)
        record()
        phase["ready"] = True
        READY.write_text(time.strftime("%Y-%m-%d %H:%M:%S"))
        log(f"ready: {gerrit_url(state)} (see {ROOT / 'ACCEPTANCE.md'})")

        starters = {
            "aegra": lambda: start_aegra(state, uri, aegra_env),
            "dispatcher": lambda: start_dispatcher(state, env),
        }
        restarts: dict[str, list[float]] = {name: [] for name in starters}
        while not phase["stopping"]:
            time.sleep(1)
            if procs["gerrit"].poll() is not None:
                log("Gerrit exited; stopping")
                return 1
            for name, starter in starters.items():
                code = procs[name].poll()
                if code is None or phase["stopping"]:
                    continue
                now = time.monotonic()
                restarts[name] = [t for t in restarts[name] if t > now - 600] + [now]
                if len(restarts[name]) > 5:
                    log(f"{name} keeps exiting; stopping")
                    return 1
                log(f"{name} exited with {code}; restarting")
                try:
                    procs[name] = starter()
                except RuntimeError as err:
                    log(str(err))
                record()
        return 0
    except RuntimeError as err:
        log(f"error: {err}")
        return 1
    finally:
        phase["stopping"] = True
        log("stopping")
        stop_group(procs.get("dispatcher"), 30)
        stop_group(procs.get("aegra"), 30)
        stop_postgres(PG_DATA)
        if demo is not None:
            demo.stop()
        stop_group(procs.get("gerrit"), 90)
        for path in (PIDS, READY, SUPERVISOR_PID):
            path.unlink(missing_ok=True)
        log("stopped")


# --- Commands -----------------------------------------------------------------------------------


def start() -> int:
    if running_supervisor() is not None:
        return status()
    LOGS.mkdir(parents=True, exist_ok=True)
    READY.unlink(missing_ok=True)
    with (LOGS / "supervisor.log").open("ab") as out:
        process = subprocess.Popen(
            [sys.executable, "-m", "tests.acceptance", "run"],
            cwd=REPO_ROOT,
            stdin=subprocess.DEVNULL,
            stdout=out,
            stderr=subprocess.STDOUT,
            start_new_session=True,
        )
    print("starting; the first start takes a few minutes ...", flush=True)
    deadline = time.monotonic() + 900
    while time.monotonic() < deadline:
        if READY.exists():
            return status()
        if process.poll() is not None:
            lines = (LOGS / "supervisor.log").read_text(errors="replace").splitlines()
            print("\n".join(lines[-20:]))
            return 1
        time.sleep(2)
    print(f"still starting; see {LOGS / 'supervisor.log'}")
    return 1


def stop() -> int:
    pid = running_supervisor()
    if pid is not None:
        os.kill(pid, signal.SIGTERM)
        for _ in range(240):
            if running_supervisor() is None:
                break
            time.sleep(1)
        else:
            print(f"the supervisor ({pid}) did not stop; see {LOGS / 'supervisor.log'}")
            return 1
    stop_leftovers()
    print("stopped")
    return 0


def down() -> int:
    if stop() != 0:
        return 1
    socket_dir = Path(load_state().get("pg_socket_dir") or "/nonexistent")
    shutil.rmtree(ROOT, ignore_errors=True)
    # pgserver keeps a socket folder per data directory, plus a shared lock file.
    with contextlib.suppress(OSError):
        socket_dir.rmdir()
        parent = socket_dir.parent
        if not any(entry.is_dir() for entry in parent.iterdir()):
            (parent / ".lockfile").unlink(missing_ok=True)
            parent.rmdir()
    print(f"removed {ROOT}")
    return 0


def status() -> int:
    state = load_state()
    if not state:
        print("not set up; run: .venv/bin/python -m tests.acceptance start")
        return 1
    ports = state["ports"]
    pid = running_supervisor()
    print(f"supervisor: {'running (' + str(pid) + ')' if pid else 'stopped'}")
    checks = {
        "gerrit": f"{gerrit_url(state)}/config/server/version",
        "aegra": f"http://127.0.0.1:{ports['aegra']}/health",
        "dispatcher": f"http://127.0.0.1:{ports['dispatcher']}/healthz",
    }
    for name, url in checks.items():
        try:
            body = http_get(url).decode(errors="replace").strip()
            print(f"{name}: up  {body[:300] if name == 'dispatcher' else ''}")
        except OSError:
            print(f"{name}: down")
    try:
        mode = "demo model" if not read_llm_env() else "llm.env"
        langfuse = read_langfuse_env().get("LANGFUSE_BASE_URL", "off")
    except RuntimeError as err:
        mode = langfuse = str(err)
    print(f"model: {mode}")
    print(f"langfuse: {langfuse}")
    print(f"Gerrit: {gerrit_url(state)}   ssh -p {ports['gerrit_ssh']} 127.0.0.1")
    print(f"guide: {ROOT / 'ACCEPTANCE.md'}")
    return 0


COMMANDS = {"run": run, "start": start, "stop": stop, "down": down, "status": status}


def main() -> int:
    if len(sys.argv) != 2 or sys.argv[1] not in COMMANDS:
        print(__doc__)
        return 2
    return COMMANDS[sys.argv[1]]()


if __name__ == "__main__":
    sys.exit(main())
