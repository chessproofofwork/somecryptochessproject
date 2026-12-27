"""The deploy-time smoke checker the workflow runs inside the node container.

It waits for the bootstrap height, for the relay's first match, and for the relay
to sign its receipts: an unattested relay cannot settle a timeout claim, so a
deploy that ships one has a dead half of the protocol.
"""

from __future__ import annotations

import sys
from collections.abc import Mapping

import httpx
import pytest
from deploy import check_testnet_stack as checker


class _Response:
    """The two methods ``_get_object`` uses, over a canned status."""

    def __init__(self, status: Mapping[str, object] | None, code: int) -> None:
        self.status = status
        self.status_code = code

    def raise_for_status(self) -> None:
        if self.status is not None and self.status_code < 300:
            return
        request = httpx.Request("GET", "http://test")
        raise httpx.HTTPStatusError(
            f"HTTP {self.status_code}",
            request=request,
            response=httpx.Response(self.status_code, request=request),
        )

    def json(self) -> object:
        return self.status


class _Client:
    """A stand-in for ``httpx.Client`` that answers every GET the same way."""

    def __init__(self, status: Mapping[str, object] | None, *, code: int = 200) -> None:
        self.status = status
        self.code = code

    def __enter__(self) -> _Client:
        return self

    def __exit__(self, *exc: object) -> None:
        return None

    def get(self, path: str) -> _Response:
        return _Response(self.status, self.code)


def test_the_node_is_waited_on_until_it_reaches_the_bootstrap_height() -> None:
    """Height is the gate: a node at 0 has no chain to check yet."""
    node = _Client({"height": checker.BOOTSTRAP_HEIGHT})

    status = checker.wait_for_node(node, wait_seconds=5)  # type: ignore[arg-type]

    assert status["height"] == checker.BOOTSTRAP_HEIGHT


def test_a_node_below_the_bootstrap_height_times_out() -> None:
    node = _Client({"height": checker.BOOTSTRAP_HEIGHT - 1})

    with pytest.raises(SystemExit) as failure:
        checker.wait_for_node(node, wait_seconds=0)  # type: ignore[arg-type]

    assert str(checker.BOOTSTRAP_HEIGHT) in str(failure.value)


def test_the_relay_is_waited_on_until_it_has_a_match() -> None:
    relay = _Client({"matches": 1, "epoch": 4})

    status = checker.wait_for_relay(relay, wait_seconds=5)  # type: ignore[arg-type]

    assert status["matches"] == 1


def test_a_relay_without_a_match_times_out() -> None:
    relay = _Client({"matches": 0})

    with pytest.raises(SystemExit):
        checker.wait_for_relay(relay, wait_seconds=0)  # type: ignore[arg-type]


def test_a_relay_witness_is_required_for_a_deploy() -> None:
    """An unsigned receipt is a timeout claim nothing can settle."""
    with pytest.raises(SystemExit) as failure:
        checker.check_witness({"matches": 1}, required=True)

    assert "no timeout claim can settle" in str(failure.value)
    assert checker.check_witness({}, required=False) is None
    assert checker.check_witness({"witness": "sccpt1wit"}, required=True) == "sccpt1wit"


def _serve(monkeypatch: pytest.MonkeyPatch, relay: Mapping[str, object]) -> None:
    """Answer ``main``'s node and relay clients with the given relay status."""
    clients = [_Client({"height": checker.BOOTSTRAP_HEIGHT}), _Client(relay)]
    monkeypatch.setattr(httpx, "Client", lambda **kwargs: clients.pop(0))


def test_main_reports_the_ready_state(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _serve(monkeypatch, {"matches": 2, "epoch": 4, "witness": "sccpt1wit"})
    monkeypatch.setattr(sys, "argv", ["check_testnet_stack.py", "--wait-seconds", "5"])

    checker.main()

    out = capsys.readouterr().out
    assert "testnet ready: node height" in out
    assert "witness sccpt1wit" in out


def test_main_refuses_an_unattested_relay(monkeypatch: pytest.MonkeyPatch) -> None:
    _serve(monkeypatch, {"matches": 2, "epoch": 4})
    monkeypatch.setattr(sys, "argv", ["check_testnet_stack.py", "--wait-seconds", "5"])

    with pytest.raises(SystemExit) as failure:
        checker.main()

    assert "receipts are unsigned" in str(failure.value)


def test_main_can_be_told_to_accept_an_unattested_relay(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _serve(monkeypatch, {"matches": 2, "epoch": 4})
    monkeypatch.setattr(
        sys, "argv", ["check_testnet_stack.py", "--wait-seconds", "5", "--allow-unattested"]
    )

    checker.main()

    assert "unattested" in capsys.readouterr().out
