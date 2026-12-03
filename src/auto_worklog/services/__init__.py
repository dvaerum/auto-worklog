"""The time-tracking services auto-worklog can use, and which one(s) are in use.

Adding a service: write ``services/<name>.py`` with a class that has the methods of
:class:`base.TimeService` plus ``SETTINGS`` (the keys its entry in the config may have) and
``from_settings(settings, default_token)``, add it to ``BACKENDS`` below, and make
``tests/service_contract.py`` pass for it. ``docs/services.md`` has the details.
"""

from __future__ import annotations

from typing import Mapping, Optional, Sequence

from .base import ServiceLookupError, ServiceUnavailableError, TimeService, TokenStatus
from .memory import MemoryService
from .multi import MultiService
from .toggl import TogglService

__all__ = [
    "BACKENDS", "MemoryService", "MultiService", "ServiceLookupError", "ServiceUnavailableError",
    "TimeService", "TogglService", "TokenStatus", "build", "get_service", "kinds", "set_service",
]

# kind (the ``"kind"`` of a ``services`` entry) -> the class that implements it
BACKENDS: dict[str, type] = {"toggl": TogglService}


def kinds() -> list[str]:
    return sorted(BACKENDS)


def check_spec(spec: Mapping[str, object]) -> None:
    """Raise ValueError if a ``services`` entry names no known kind or has settings it does not know."""
    kind = spec.get("kind")
    if kind not in BACKENDS:
        raise ValueError(f"unknown kind {kind!r} (the kinds are {', '.join(kinds())})")
    unknown = sorted(set(spec) - {"kind"} - set(BACKENDS[kind].SETTINGS))
    if unknown:
        raise ValueError(f"{kind}: unknown key {unknown[0]!r} (allowed: {', '.join(sorted(BACKENDS[kind].SETTINGS)) or 'none'})")


def build(specs: Sequence[Mapping[str, object]], default_token: Optional[str]) -> TimeService:
    """The service to use: the configured ones together (the first is the primary), or, when none
    are configured, Toggl if a token was given on the command line, else the in-memory one."""
    if not specs:
        return TogglService(default_token) if default_token else MemoryService()
    built = []
    for spec in specs:
        check_spec(spec)
        settings = {key: value for key, value in spec.items() if key != "kind"}
        built.append(BACKENDS[spec["kind"]].from_settings(settings, default_token))
    return MultiService.of(built)


# -- the one in use ----------------------------------------------------------------------------
_SERVICE: Optional[TimeService] = None


def set_service(service: Optional[TimeService]) -> None:
    global _SERVICE
    _SERVICE = service


def get_service() -> TimeService:
    """The service in use; before one is set (or when there is none) auto-worklog is offline, on
    the in-memory one."""
    global _SERVICE
    if _SERVICE is None:
        _SERVICE = MemoryService()
    return _SERVICE
