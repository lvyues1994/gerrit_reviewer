"""A private Aegra server with a private PostgreSQL (pgserver) for integration tests.

Both come from a separate virtualenv (``$AEGRA_VENV``, default ``.cache/aegra-venv``) with
``aegra-cli``, ``pgserver`` and this project installed. PostgreSQL listens only on a Unix
socket, Aegra only on 127.0.0.1; both are stopped and their files removed afterwards.
"""

from __future__ import annotations

import contextlib
import os
import shutil
import signal
import subprocess
import time
import urllib.request
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import parse_qs, urlparse

from tests.integration.gerrit_server import CACHE, REPO_ROOT, free_ports

AEGRA_VENV = Path(os.environ.get("AEGRA_VENV", CACHE / "aegra-venv"))
READY_TIMEOUT_S = 120


def aegra_available() -> bool:
    python = AEGRA_VENV / "bin" / "python"
    if not (AEGRA_VENV / "bin" / "aegra").exists() or not python.exists():
        return False
    probe = subprocess.run([python, "-c", "import pgserver"], capture_output=True)
    return probe.returncode == 0


@dataclass
class AegraServer:
    url: str
    work_dir: Path
    process: subprocess.Popen[bytes]
    pg_data: Path
    log_path: Path
    # pgserver puts the Unix socket in a per-data-directory folder under $XDG_RUNTIME_DIR.
    pg_socket_dir: Path | None = None

    def log_tail(self, lines: int = 60) -> str:
        return "\n".join(self.log_path.read_text(errors="replace").splitlines()[-lines:])

    def stop(self) -> None:
        if self.process.poll() is None:
            os.killpg(self.process.pid, signal.SIGTERM)
            try:
                self.process.wait(timeout=60)
            except subprocess.TimeoutExpired:
                os.killpg(self.process.pid, signal.SIGKILL)
                self.process.wait(timeout=30)
        _stop_postgres(self.pg_data)
        shutil.rmtree(self.work_dir, ignore_errors=True)
        if self.pg_socket_dir is not None and self.pg_socket_dir.is_dir():
            try:
                self.pg_socket_dir.rmdir()  # empty once PostgreSQL has stopped
            except OSError:
                return
            parent = self.pg_socket_dir.parent
            if not any(entry.is_dir() for entry in parent.iterdir()):
                # No other pgserver instance: drop its lock file and the folder.
                (parent / ".lockfile").unlink(missing_ok=True)
                with contextlib.suppress(OSError):
                    parent.rmdir()


def _pg_ctl() -> Path:
    found = list((AEGRA_VENV / "lib").glob("python3*/site-packages/pgserver/pginstall/bin/pg_ctl"))
    if not found:
        raise RuntimeError("pg_ctl from pgserver not found")
    return found[0]


def _stop_postgres(data: Path) -> None:
    if (data / "postmaster.pid").exists():
        subprocess.run([_pg_ctl(), "-D", str(data), "stop", "-m", "fast"], capture_output=True)


def start_aegra(env_extra: dict[str, str]) -> AegraServer:
    root = CACHE / "aegra-it"
    root.mkdir(parents=True, exist_ok=True)
    work = Path(
        subprocess.check_output(["mktemp", "-d", "-p", str(root), "run-XXXXXX"], text=True).strip()
    )
    pg_data, home = work / "pg", work / "home"
    home.mkdir()
    python = AEGRA_VENV / "bin" / "python"
    uri = subprocess.check_output(
        [
            python,
            "-c",
            "import pgserver, sys; s = pgserver.get_server(sys.argv[1], cleanup_mode=None); "
            "print(s.get_uri())",
            str(pg_data),
        ],
        text=True,
        timeout=120,
    ).strip()
    (port,) = free_ports(1)
    env = {
        **os.environ,
        "HOME": str(home),
        "DATABASE_URL": uri,
        "AEGRA_CONFIG": str(REPO_ROOT / "aegra.json"),
        "AUTH_TYPE": "noop",
        "OTEL_TARGETS": "",
        **env_extra,
    }
    log_path = work / "aegra.log"
    with log_path.open("wb") as log:
        process = subprocess.Popen(
            [AEGRA_VENV / "bin" / "aegra", "serve", "--host", "127.0.0.1", "--port", str(port)],
            cwd=REPO_ROOT,
            env=env,
            stdout=log,
            stderr=subprocess.STDOUT,
            start_new_session=True,
        )
    socket_dir = Path(parse_qs(urlparse(uri).query).get("host", [""])[0] or ".")
    server = AegraServer(
        f"http://127.0.0.1:{port}",
        work,
        process,
        pg_data,
        log_path,
        socket_dir if socket_dir.is_absolute() else None,
    )
    deadline = time.monotonic() + READY_TIMEOUT_S
    while time.monotonic() < deadline:
        if process.poll() is not None:
            tail = server.log_tail()
            server.stop()
            raise RuntimeError(f"Aegra exited during startup:\n{tail}")
        try:
            with urllib.request.urlopen(f"{server.url}/health", timeout=2):
                return server
        except OSError:
            time.sleep(1)
    tail = server.log_tail()
    server.stop()
    raise RuntimeError(f"Aegra did not become ready in {READY_TIMEOUT_S}s:\n{tail}")
