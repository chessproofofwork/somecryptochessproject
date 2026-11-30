"""The explorer deploy has to load the configuration it uploaded.

2026-11-30: `watch-site.yml` failed every fifteen minutes with ``GET
https://app.proofofchess.com/ sends no Content-Security-Policy`` on a site that
served pages normally. Nothing was wrong with `deploy/explorer/nginx.conf`, the
bundle or the node. `deploy/explorer/docker-compose.yml` bind-mounts the file
into the `explorer` container, nginx reads its configuration once at start or on
`SIGHUP`, and `docker compose up -d` leaves a container alone when only a mounted
file changed -- and the workflow reloaded Caddy but never nginx. Every deploy
after the policy landed uploaded it and none loaded it, so the origin kept
answering with the two headers the file had before that commit.

Two properties keep that from returning, and neither can be checked from the
configuration alone:

* the origin is reloaded after the upload, and validated first so a file nginx
  refuses is a red deploy instead of a no-op reload;
* the deploy reads the headers off the running origin, so "the file says so" is
  never mistaken for "the response says so".

The workflow needs a VM, SSH keys and a stack, so the two steps are run here
against a stub `ssh` that prints the response a real origin would send: the one
the file describes, the one production actually served, and silence.
"""

from __future__ import annotations

import os
import subprocess
import textwrap
from pathlib import Path
from typing import Final

ROOT: Final = Path(__file__).resolve().parents[2]
WORKFLOW: Final = ROOT / ".github" / "workflows" / "deploy-explorer.yml"
COMPOSE: Final = ROOT / "deploy" / "explorer" / "docker-compose.yml"

RELOAD_STEP: Final = "Load the origin's configuration"
HEADER_STEP: Final = "Prove the security headers are live"

# What the origin sends once nginx has loaded the file: its own headers plus the
# three the policy block adds.
_HEALTHY: Final = """\
  HTTP/1.1 200 OK
  Server: nginx/1.27.5
  Date: Mon, 30 Nov 2026 16:34:15 GMT
  Content-Type: text/html
  Cache-Control: no-cache
  X-Content-Type-Options: nosniff
  Content-Security-Policy: default-src 'self'; script-src 'self'; frame-ancestors 'none'
  X-Frame-Options: DENY
  Referrer-Policy: no-referrer
  Content-Length: 1334
"""

# What production actually served on 2026-11-30: the same document from the
# revision of nginx.conf that predates the policy, so the two headers that were
# already in it are present and the three security headers are not. A check that
# looks for "a header" passes this; a check for the policy does not.
_STALE: Final = """\
  HTTP/1.1 200 OK
  Server: nginx/1.27.5
  Date: Mon, 30 Nov 2026 16:34:15 GMT
  Content-Type: text/html
  Cache-Control: no-cache
  X-Content-Type-Options: nosniff
  Content-Length: 1334
"""

_SSH_STUB: Final = """\
#!/bin/sh
# `ssh explorer "<command>"`: run the command where it would land, without a VM.
# The remote shell opens in $DEPLOY_DIR, which does not exist here, so the
# leading `cd` is dropped and the rest runs locally with a stubbed `docker`.
shift
command="$*"
case "$command" in
  "cd "*" && "*) command="${command#* && }" ;;
esac
exec sh -c "$command"
"""

# Every `docker compose` the two steps can reach, and what a real one answers.
# Only this stub logs, so the log is the sequence of things the VM was asked to
# do rather than a copy of the script that asked.
_DOCKER_STUB: Final = """\
#!/bin/sh
printf 'docker %s\\n' "$*" >>"$FAKE_LOG"
case "$*" in
  "compose exec -T explorer nginx -t")
    printf 'nginx: configuration file /etc/nginx/nginx.conf test is successful\\n'
    exit "${FAKE_NGINX_T:-0}"
    ;;
  "compose exec -T explorer nginx -s reload"|"compose restart explorer")
    exit 0
    ;;
  "compose exec -T explorer sh -c "*)
    # The remote command carries the URL, so the dump is chosen from it: a stub
    # cannot accidentally answer for the listener the script asked about.
    case "$*" in
      *8081/*) cat "$FAKE_LANDING" ;;
      *) cat "$FAKE_APP" ;;
    esac
    exit 0
    ;;
esac
printf 'unexpected docker call: %s\\n' "$*" >&2
exit 2
"""


def _step(name: str) -> str:
    """The ``run:`` body of one step, dedented, as GitHub would hand it to bash."""
    lines = WORKFLOW.read_text(encoding="utf-8").splitlines()
    start = next(index for index, line in enumerate(lines) if line.strip() == f"- name: {name}")
    index = start
    while not lines[index].strip().startswith("run:"):
        index += 1
    body: list[str] = []
    indent: int | None = None
    for line in lines[index + 1 :]:
        stripped = line.strip()
        if stripped and indent is None:
            indent = len(line) - len(line.lstrip())
        if stripped and indent is not None and len(line) - len(line.lstrip()) < indent:
            break
        body.append(line[indent:] if stripped and indent is not None else "")
    return textwrap.dedent("\n".join(body)) + "\n"


def _run_step(
    tmp_path: Path,
    name: str,
    *,
    app: str = _HEALTHY,
    landing: str = _HEALTHY,
    nginx_accepts: bool = True,
) -> subprocess.CompletedProcess[str]:
    """Run one step's script against the stubs, the way ``bash -e`` would."""
    stubs = tmp_path / "bin"
    stubs.mkdir(exist_ok=True)
    for stub_name, body in (("ssh", _SSH_STUB), ("docker", _DOCKER_STUB)):
        stub = stubs / stub_name
        stub.write_text(body, encoding="utf-8")
        stub.chmod(0o755)

    calls = tmp_path / "calls.log"
    calls.write_text("", encoding="utf-8")
    (tmp_path / "app.http").write_text(app, encoding="utf-8")
    (tmp_path / "landing.http").write_text(landing, encoding="utf-8")

    script = tmp_path / "step.sh"
    script.write_text(_step(name), encoding="utf-8")

    env = {
        **os.environ,
        "PATH": f"{stubs}{os.pathsep}{os.environ['PATH']}",
        "DEPLOY_DIR": "/opt/sccp-explorer",
        "FAKE_LOG": str(calls),
        "FAKE_APP": str(tmp_path / "app.http"),
        "FAKE_LANDING": str(tmp_path / "landing.http"),
        "FAKE_NGINX_T": "0" if nginx_accepts else "1",
    }
    return subprocess.run(
        ["bash", "-e", str(script)],
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )


def _calls(tmp_path: Path) -> str:
    return (tmp_path / "calls.log").read_text(encoding="utf-8")


def test_the_origin_is_reloaded_after_its_configuration_is_uploaded() -> None:
    """Upload, then start the stack, then reload it: that order, every time."""
    text = WORKFLOW.read_text(encoding="utf-8")

    uploaded = text.index("scp deploy/explorer/nginx.conf")
    started = text.index("docker compose up -d --remove-orphans")
    reloaded = text.index("nginx -s reload")

    assert uploaded < started, "the file is uploaded before the stack is touched"
    assert started < reloaded, (
        "`docker compose up -d` does not restart a container whose bind-mounted "
        "config changed, so the reload has to come after it or the new file "
        "never reaches the running master"
    )


def test_the_service_that_is_reloaded_is_the_one_that_mounts_the_file() -> None:
    """The reload names a container because the file is mounted into it."""
    compose = COMPOSE.read_text(encoding="utf-8")
    assert "./nginx.conf:/etc/nginx/conf.d/default.conf:ro" in compose
    assert "\n  explorer:" in compose, "the service the reload targets"

    text = WORKFLOW.read_text(encoding="utf-8")
    assert "docker compose exec -T explorer nginx -s reload" in text


def test_the_reload_step_listens_to_nginx(tmp_path: Path) -> None:
    """The happy path: a validation and a reload, and no restart.

    The order is the whole fix. `nginx -t` first, because a reload of a file
    nginx refuses is a silent no-op -- the old configuration keeps serving and
    the deploy claims success -- and a restart is the fallback for a signal that
    did not reach the master, not the path a healthy reload takes.
    """
    completed = _run_step(tmp_path, RELOAD_STEP)

    assert completed.returncode == 0, completed.stderr
    calls = _calls(tmp_path)
    assert "docker compose exec -T explorer nginx -t" in calls
    assert "docker compose exec -T explorer nginx -s reload" in calls
    assert calls.index("nginx -t") < calls.index("nginx -s reload")
    assert "restart explorer" not in calls


def test_the_reload_step_stops_when_nginx_refuses_the_file(tmp_path: Path) -> None:
    """A broken file is a red deploy, not a reload that quietly does nothing."""
    completed = _run_step(tmp_path, RELOAD_STEP, nginx_accepts=False)

    assert completed.returncode != 0
    assert "nginx -s reload" not in _calls(tmp_path)


def test_the_header_step_passes_when_both_origins_send_the_headers(
    tmp_path: Path,
) -> None:
    """The response the file says the origin should send."""
    completed = _run_step(tmp_path, HEADER_STEP)

    assert completed.returncode == 0, completed.stdout + completed.stderr
    assert "both origins send the headers" in completed.stdout
    # Both listeners are read: a reload can take on one server block and not the
    # other when only one was edited.
    calls = _calls(tmp_path)
    assert "8080/" in calls and "8081/" in calls


def test_the_header_step_rejects_the_response_production_served(
    tmp_path: Path,
) -> None:
    """The exact response `watch-site.yml` failed on, from the app listener.

    Cache-Control and X-Content-Type-Options are there, as they were all along;
    the policy, X-Frame-Options and Referrer-Policy are not. Anything that asks
    "did a header arrive" passes this response, so the check has to name them.
    """
    completed = _run_step(tmp_path, HEADER_STEP, app=_STALE)

    assert completed.returncode != 0, (
        "this is the response the probe failed on; a deploy must fail on it too "
        "or it publishes a stale proxy green"
    )
    assert "::error:" in completed.stdout
    assert "app origin sends no Content-Security-Policy" in completed.stdout


def test_the_header_step_rejects_a_landing_page_without_a_policy(
    tmp_path: Path,
) -> None:
    """The apex is a second server block, and it is checked too."""
    completed = _run_step(tmp_path, HEADER_STEP, landing=_STALE)

    assert completed.returncode != 0
    assert "landing origin sends no Content-Security-Policy" in completed.stdout


def test_the_header_step_says_so_when_an_origin_does_not_answer(
    tmp_path: Path,
) -> None:
    """An unreachable origin is a broken stack, not a stale configuration."""
    completed = _run_step(tmp_path, HEADER_STEP, app="")

    assert completed.returncode != 0
    assert "app origin did not answer" in completed.stdout
    assert "still running the nginx.conf it started with" not in completed.stdout


def test_the_header_step_is_what_the_probe_probes() -> None:
    """The deploy's header list has to cover the probe's, or the probe is the pager."""
    text = WORKFLOW.read_text(encoding="utf-8")
    step = text[text.index(HEADER_STEP) :]

    for header in ("content-security-policy:", "x-frame-options:", "referrer-policy:"):
        assert header in step.lower(), f"{header} is not checked against the origin"
    assert "frame-ancestors" in step, "the wallet origin must still forbid framing"
