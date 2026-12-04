"""The node, relay and witness opt out of FastAPI's own OpenTelemetry hooks.

FastAPI 0.162 grew built-in instrumentation: ``FastAPI.__call__`` enters an
OpenTelemetry path as soon as *any* provider is installed, and that path calls
``opentelemetry._logs.get_logger`` with positional arguments. ``opentelemetry-api``
1.46.0 made those arguments keyword-only, so the call raises ``TypeError`` on
every request that reaches it. That is not theoretical: the 0.61.0 candidate
failed CI on all three Python versions while passing locally, because the local
environment had resolved 1.45.2 and CI had resolved 1.46.0.

sccp emits no OpenTelemetry -- the node logs to stdout and publishes
``/v1/status`` -- so the apps say so explicitly rather than inheriting whatever a
transitive dependency happened to configure. Passing this mapping as
``FastAPI(telemetry=...)`` keeps the request path on Starlette: no tracing, no
metrics, no log bridge, whatever ``fastapi`` and ``opentelemetry-api`` versions a
resolver picks.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Final

if TYPE_CHECKING:
    from fastapi.telemetry import TelemetryConfig

FASTAPI_TELEMETRY_OFF: Final[TelemetryConfig] = {
    "tracing": False,
    "metrics": False,
    "logs": False,
}
"""``telemetry=`` for every :class:`fastapi.FastAPI` this project builds."""
