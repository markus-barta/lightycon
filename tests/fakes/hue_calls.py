"""Receipt admission/result unwrap for the historical Hue transport oracles.

Interface-v2 tests call the adapter directly. This helper preserves the older
wire tests' frame/pairing assertions and exception-based assertion syntax;
its diagnostic projection is derived exclusively from each returned result.
"""

from types import SimpleNamespace
from weakref import WeakKeyDictionary

from service.adapters.base import AdapterError, DispatchContext, DispatchResult

_results = WeakKeyDictionary()


def last_result(adapter):
    result = _results[adapter]
    return SimpleNamespace(outcome=result.outcome, cancelled=result.cancelled,
        accepted=result.components.count("accepted"), rejected=result.components.count("definitely-rejected"),
        uncertain=result.components.count("uncertain"), partial=result.components.count("known-partial"))


def call(adapter, method, *args, **kwargs):
    deadline = kwargs.pop("deadline", adapter.clock().mono + 3)
    context = DispatchContext(deadline, lambda: True)
    if method == "reconcile" and "epoch" not in kwargs:
        pending = adapter.snapshot().quarantine
        if pending is None:
            # Historical recovery tests also use this hook to monitor A9 after
            # clearance. Monitoring is an ordinary current observation in v2.
            method, args = "refresh", ("current",)
        else:
            kwargs["epoch"] = pending.epoch
    result = getattr(adapter, method)(*args, context=context, **kwargs)
    if not isinstance(result, DispatchResult):
        raise AssertionError("Hue mutation did not return DispatchResult")
    _results[adapter] = result
    if method in ("refresh", "reconcile"):
        return result  # historical cache/epoch assertions inspect the outcome
    if result.error:
        error = AdapterError(result.error)
        error.dispatch = last_result(adapter)
        raise error
    if result.frame is not None:
        return result.frame
    if result.pairing is not None:
        return result.pairing
    return result
