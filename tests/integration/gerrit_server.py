"""A private, throwaway Gerrit for integration tests.

The server runs from the release war in a site directory under ``.cache/gerrit-it/`` with its
own HOME (JGit writes ``~/.config/jgit``), listens only on 127.0.0.1 free ports, sends no
email, and lives in its own process group so teardown stops exactly what it started.
"""

from __future__ import annotations

import os
import shutil
import signal
import socket
import subprocess
import time
import urllib.request
from dataclasses import dataclass, field
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
CACHE = REPO_ROOT / ".cache"
GERRIT_VERSION = os.environ.get("GERRIT_IT_VERSION", "3.14.3")
WAR_URL = "https://gerrit-releases.storage.googleapis.com/gerrit-{version}.war"
ADMIN = ("admin", "secret")  # created by `init --dev`
HEAP = os.environ.get("GERRIT_IT_HEAP", "1g")
READY_TIMEOUT_S = 180


@dataclass
class GerritServer:
    url: str
    ssh_port: int | None = None
    work_dir: Path | None = None
    process: subprocess.Popen[bytes] | None = None
    log_path: Path | None = None
    owned: bool = field(default=False)

    def log_tail(self, lines: int = 40) -> str:
        if self.log_path is None or not self.log_path.exists():
            return ""
        return "\n".join(self.log_path.read_text(errors="replace").splitlines()[-lines:])

    def stop(self) -> None:
        if self.process is None or not self.owned:
            return
        if self.process.poll() is None:
            os.killpg(self.process.pid, signal.SIGTERM)
            try:
                self.process.wait(timeout=60)
            except subprocess.TimeoutExpired:
                os.killpg(self.process.pid, signal.SIGKILL)
                self.process.wait(timeout=30)
        if self.work_dir is not None:
            shutil.rmtree(self.work_dir, ignore_errors=True)


def ensure_war(version: str = GERRIT_VERSION) -> Path:
    war = CACHE / f"gerrit-{version}.war"
    if not war.exists():
        CACHE.mkdir(parents=True, exist_ok=True)
        partial = war.with_suffix(".part")
        urllib.request.urlretrieve(WAR_URL.format(version=version), partial)
        partial.rename(war)
    return war


def free_ports(count: int) -> list[int]:
    sockets = [socket.socket() for _ in range(count)]
    try:
        for s in sockets:
            s.bind(("127.0.0.1", 0))
        return [s.getsockname()[1] for s in sockets]
    finally:
        for s in sockets:
            s.close()


def start_gerrit() -> GerritServer:
    war = ensure_war()
    root = CACHE / "gerrit-it"
    root.mkdir(parents=True, exist_ok=True)
    work = Path(
        subprocess.check_output(["mktemp", "-d", "-p", str(root), "run-XXXXXX"], text=True).strip()
    )
    site, home = work / "site", work / "home"
    home.mkdir()
    env = {
        **os.environ,
        "HOME": str(home),
        "XDG_CONFIG_HOME": str(home / ".config"),
        "GIT_CONFIG_NOSYSTEM": "1",
    }
    java = [shutil.which("java") or "java", f"-Xmx{HEAP}", f"-Duser.home={home}", "-jar", str(war)]
    subprocess.run(
        [*java, "init", "--batch", "--dev", "--no-auto-start", "--install-plugin", "webhooks",
         "--skip-all-downloads", "-d", str(site)],
        env=env, check=True, capture_output=True, timeout=300,
    )  # fmt: skip
    http_port, ssh_port = free_ports(2)
    config = site / "etc" / "gerrit.config"
    for key, value in (
        ("httpd.listenUrl", f"http://127.0.0.1:{http_port}/"),
        ("sshd.listenAddress", f"127.0.0.1:{ssh_port}"),
        ("gerrit.canonicalWebUrl", f"http://127.0.0.1:{http_port}/"),
        ("sendemail.enable", "false"),
        ("index.batchThreads", "1"),
        # Off by default; without it Gerrit rejects comments carrying fix suggestions.
        ("experiments.enabled", "GerritBackendFeature__allow_fix_suggestions_in_comments"),
    ):
        subprocess.run(["git", "config", "-f", str(config), key, value], env=env, check=True)

    log_path = work / "gerrit.log"
    with log_path.open("wb") as log:
        process = subprocess.Popen(
            [*java, "daemon", "-d", str(site), "--console-log"],
            env=env,
            stdout=log,
            stderr=subprocess.STDOUT,
            start_new_session=True,
        )
    server = GerritServer(
        url=f"http://127.0.0.1:{http_port}",
        ssh_port=ssh_port,
        work_dir=work,
        process=process,
        log_path=log_path,
        owned=True,
    )
    deadline = time.monotonic() + READY_TIMEOUT_S
    while time.monotonic() < deadline:
        if process.poll() is not None:
            tail = server.log_tail()
            server.stop()
            raise RuntimeError(f"Gerrit exited during startup:\n{tail}")
        try:
            with urllib.request.urlopen(f"{server.url}/config/server/version", timeout=2):
                return server
        except OSError:
            time.sleep(1)
    tail = server.log_tail()
    server.stop()
    raise RuntimeError(f"Gerrit did not become ready in {READY_TIMEOUT_S}s:\n{tail}")
