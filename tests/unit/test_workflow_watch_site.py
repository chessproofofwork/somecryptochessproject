"""The scheduled site probe: its issue steps must know which repository to act on.

The failure these pin is 2026-11-29. `watch-site.yml` never runs
`actions/checkout`, so the runner's working directory is not a git repository,
and `gh` resolves the repository from the git remote. Every `gh issue` call
therefore died with `failed to run git: fatal: not a git repository` before it
reached the API: a healthy tick went red on "Close the outage issue" instead of
closing it, and a real outage would have failed to open the issue the probe
pages with. `GH_REPO` is the documented way to name the repository when there is
no checkout to infer it from.

The workflow cannot be executed here -- it is a curl-and-gh shell script against
the public testnet -- so these tests hold the two properties that made the
failure possible and that a later edit can silently take away.
"""

from __future__ import annotations

from pathlib import Path
from typing import Final

ROOT: Final = Path(__file__).resolve().parents[2]
WORKFLOW: Final = ROOT / ".github" / "workflows" / "watch-site.yml"


def test_the_job_names_the_repository_so_gh_can_find_it() -> None:
    """`GH_REPO` in the job env, because no step checks the repository out."""
    text = WORKFLOW.read_text(encoding="utf-8")

    assert "- uses: actions/checkout" not in text, (
        "the probe checks nothing out, so gh has no git remote to read the "
        "repository from and needs GH_REPO"
    )
    job_env = text.split("steps:", 1)[0]
    assert "GH_REPO: ${{ github.repository }}" in job_env, (
        "GH_REPO must sit in the job-level env so both issue steps inherit it"
    )


def test_both_issue_steps_still_call_gh() -> None:
    """The guard above is only worth having while the gh calls exist."""
    text = WORKFLOW.read_text(encoding="utf-8")

    assert text.count("gh issue list") == 2, "open and close each look the issue up"
    assert "gh issue create" in text
    assert "gh issue close" in text
