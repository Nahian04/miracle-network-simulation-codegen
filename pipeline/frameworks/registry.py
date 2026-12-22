from __future__ import annotations

from .base import FrameworkSpec
from .inet import InetFrameworkSpec
from .ns3 import Ns3FrameworkSpec
from .nspy import NspyFrameworkSpec
from .simpy import SimpyFrameworkSpec


_FRAMEWORKS: dict[str, FrameworkSpec] = {
    "inet": InetFrameworkSpec(),
    "ns3": Ns3FrameworkSpec(),
    "nspy": NspyFrameworkSpec(),
    "simpy": SimpyFrameworkSpec(),
}

FRAMEWORK_NAMES = tuple(sorted(_FRAMEWORKS))


def get_framework_spec(name: str) -> FrameworkSpec:
    cleaned = str(name).strip().lower()
    try:
        return _FRAMEWORKS[cleaned]
    except KeyError as exc:
        raise ValueError(f"Unsupported framework {name!r}. Supported frameworks: {', '.join(FRAMEWORK_NAMES)}") from exc
