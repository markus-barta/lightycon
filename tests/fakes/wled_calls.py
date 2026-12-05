"""Receipt admission and result unwrap for the historical WLED wire oracles.

These tests keep their payload/recovery assertions. Interface-v2 tests call the
adapter directly and inspect DispatchResult, including expected refusals.
"""

from service.adapters.base import AdapterError, DispatchContext, DispatchResult


def call(adapter, method, *args, **kwargs):
    context = DispatchContext.from_receipt(adapter.clock(), lambda: True)
    if method == "reconcile" and "epoch" not in kwargs:
        pending = adapter.snapshot().quarantine
        kwargs["epoch"] = pending.epoch if pending else 1
    result = getattr(adapter, method)(*args, context=context, **kwargs)
    if not isinstance(result, DispatchResult):
        raise AssertionError("WLED mutation did not return DispatchResult")
    if method == "refresh":
        return result  # passive failures are checked through cache projections
    if method == "reconcile":
        return result.error is None and adapter.snapshot().quarantine is None
    if result.error:
        raise AdapterError(result.error)
    if result.frame is not None:
        return result.frame
    if result.pairing is not None:
        return result.pairing
    return result
