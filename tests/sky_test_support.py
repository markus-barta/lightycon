"""Bounded scheduler receipts and explicit unwrap for the historical wire tests.

Interface-v2 tests use the adapter directly. Multi-request historical scheduler
jobs receive one ten-second budget; this does not change the HTTP receipt cap.
"""

from functools import partial

from service.adapters.base import AdapterError, DispatchContext, DispatchResult


def call(adapter, name, *args, **kwargs):
    kwargs.setdefault("context", DispatchContext(adapter.clock().mono + 10, lambda: True))
    pending = adapter.snapshot().quarantine
    result = getattr(adapter, name)(*args, **kwargs)
    if not isinstance(result, DispatchResult):
        raise AssertionError("Sky mutator did not return DispatchResult")
    if name == "refresh":
        return result  # historical checks inspect the resulting passive caches
    if name == "maintenance":
        return pending is not None and adapter.snapshot().quarantine is None
    if result.error:
        raise AdapterError(result.error)
    return result.frame if result.frame is not None else result.pairing if result.pairing is not None else result


def method(adapter, name):
    return partial(call, adapter, name)


def request(adapter, *args, **kwargs):
    if kwargs.get("deadline") is None:
        kwargs["deadline"] = adapter.clock().mono + 3
    return adapter._request(*args, **kwargs)
