"""Virtual multi-drop RS485 bus built from Linux pseudo-terminals."""

from .bus import BusNode, VirtualRs485Bus, VirtualRs485BusError

__all__ = [
    "BusNode",
    "VirtualRs485Bus",
    "VirtualRs485BusError",
]
