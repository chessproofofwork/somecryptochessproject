"""The explorer origin must answer with a content policy, not just content.

`deploy/explorer/nginx.conf` is uploaded to the web VM and mounted as
``conf.d/default.conf``, so it is the only place a header can be added to the
public origin's responses. Two properties are easy to lose in an edit and
impossible to notice from the site itself:

* nginx inherits ``add_header`` only into a location that declares none of its
  own, so a new location (or one that gains a ``Cache-Control``) silently loses
  the policy unless it repeats the block. This test walks every location.
* the wallet origin is the one page where a keyfile passphrase is typed, so it
  must not be frameable and must not run a script from anywhere but itself.

A deployment that predates the header keeps working without it -- which is why
the check is here, in CI, and not only in `watch-site.yml`: a header that was
never uploaded is a code defect, not an outage.
"""

from __future__ import annotations

import re
from pathlib import Path

CONFIG = Path(__file__).resolve().parents[2] / "deploy" / "explorer" / "nginx.conf"

LOCATION = re.compile(r"location\s+[^{]+\{([^}]*)\}", re.DOTALL)

WALLET_HEADERS = (
    "add_header Content-Security-Policy $wallet_csp always;",
    'add_header X-Frame-Options "DENY" always;',
    'add_header Referrer-Policy "no-referrer" always;',
)
LANDING_HEADERS = (
    "add_header Content-Security-Policy $landing_csp always;",
    'add_header X-Frame-Options "DENY" always;',
    'add_header Referrer-Policy "no-referrer" always;',
)


def _servers() -> list[str]:
    """The two ``server`` blocks, as text."""
    text = CONFIG.read_text(encoding="utf-8")
    return re.findall(r"^server \{.*?^\}", text, re.DOTALL | re.MULTILINE)


def test_the_config_is_brace_balanced() -> None:
    """A missing brace is a dead container, not a degraded page: nginx refuses to start.

    Comment lines are stripped first because the prose here mentions ``<style>``
    and other braces that are not syntax.
    """
    text = CONFIG.read_text(encoding="utf-8")
    code = "\n".join(line for line in text.splitlines() if not line.lstrip().startswith("#"))
    assert code.count("{") == code.count("}")
    # Four maps, two servers and six locations: the shape the header test walks.
    assert code.count("{") == 12


def test_both_origins_carry_a_content_security_policy() -> None:
    servers = _servers()
    assert len(servers) == 2
    app, landing = servers
    assert "listen 127.0.0.1:8080;" in app
    assert "listen 127.0.0.1:8081;" in landing

    # Every location in the wallet origin repeats the headers: an inherited
    # server-level block would be dropped by the first `add_header` here.
    app_locations = LOCATION.findall(app)
    assert len(app_locations) == 4
    for body in app_locations:
        for header in WALLET_HEADERS:
            assert header in body, f"{header} missing from a location:\n{body}"

    landing_locations = LOCATION.findall(landing)
    assert len(landing_locations) == 2
    for body in landing_locations:
        for header in LANDING_HEADERS:
            assert header in body, f"{header} missing from a location:\n{body}"


def test_the_wallet_policy_forbids_frames_and_foreign_scripts() -> None:
    text = CONFIG.read_text(encoding="utf-8")
    policy = re.search(r'map \$host \$wallet_csp \{\s*default "([^"]+)";', text)
    assert policy is not None
    directives = {
        part.split(" ", 1)[0]: part for part in re.split(r";\s*", policy.group(1)) if part
    }
    assert directives["script-src"] == "script-src 'self'"
    assert directives["frame-ancestors"] == "frame-ancestors 'none'"
    assert directives["object-src"] == "object-src 'none'"
    assert directives["base-uri"] == "base-uri 'none'"
    # The app is one origin: an injected script must not be able to call out.
    assert directives["connect-src"] == "connect-src 'self'"
    # Inline styles are allowed (index.html keeps one), inline scripts are not.
    assert "'unsafe-inline'" in directives["style-src"]
    assert "'unsafe-inline'" not in directives["script-src"]


def test_the_landing_policy_runs_no_script_at_all() -> None:
    text = CONFIG.read_text(encoding="utf-8")
    policy = re.search(r'map \$host \$landing_csp \{\s*default "([^"]+)";', text)
    assert policy is not None
    assert "script-src 'none'" in policy.group(1)
    assert "frame-ancestors 'none'" in policy.group(1)
