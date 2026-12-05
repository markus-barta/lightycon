"""Injectable v3 adapter contracts; importing this package starts no I/O."""

from .base import Adapter, AdapterConfig, AdapterError, Capabilities, Moment

__all__ = ["Adapter", "AdapterConfig", "AdapterError", "Capabilities", "Moment"]
