"""Receipt/controller shim for the historical HA regression suites.

Production adapters expose only returned results. This fixture supplies receipt
contexts, explicitly unwraps accepted frames/pairing, and retains returned
output results for older accounting assertions. V2 boundary tests call directly.
"""

from weakref import WeakKeyDictionary
from functools import wraps
import os
from pathlib import Path
import subprocess
import sys

from service.adapters.base import AdapterError, DispatchContext, DispatchResult

_returned = WeakKeyDictionary()


def returned(adapter):
    return _returned[adapter]


def components(adapter):
    from types import SimpleNamespace
    return tuple(SimpleNamespace(outcome=value) for value in returned(adapter).components)


def call(adapter, method, *args, **kwargs):
    kwargs.setdefault("context", DispatchContext(adapter.clock().mono + (10 if method in ("refresh", "reconcile") else 3), lambda: True))
    result = getattr(adapter, method)(*args, **kwargs)
    assert isinstance(result, DispatchResult), "adapter mutator did not return DispatchResult"
    if method not in ("refresh", "reconcile"):
        _returned[adapter] = result
    if result.error is not None:
        return result
    return result.frame if result.frame is not None else result.pairing if result.pairing is not None else result


def dispatch_batch(adapter, commands):
    """Exercise the private complete-batch path through the real v2 boundary."""
    from types import MethodType
    from service.adapters.home_assistant import _mutation
    @_mutation()
    def batch(self):
        self._preflight_guard()
        return self._complete(None, self._dispatch(commands))
    adapter.test_batch = MethodType(batch, adapter)
    return call(adapter, "test_batch")


def bounded_abort_tests(cls):
    """Run each socket/abort test in a disposable process with a hard deadline.

    A deadlocked close/cleanup fails this test; it cannot stall the suite.
    The private child flag is not an output or a credential.
    """
    for name in tuple(vars(cls)):
        if not name.startswith("test_"):
            continue
        method = getattr(cls, name)
        @wraps(method)
        def bounded(self, _method=method, _name=name):
            selector = f"{cls.__module__}.{cls.__name__}.{_name}"
            if os.environ.get("LIGHTYCON_ABORT_CHILD") == selector:
                return _method(self)
            child_env = dict(os.environ, LIGHTYCON_ABORT_CHILD=selector, PYTHONDONTWRITEBYTECODE="1")
            try:
                run = subprocess.run([sys.executable, "-m", "unittest", "discover", "-s", "tests",
                    "-p", cls.__module__ + ".py", "-k", cls.__name__ + "." + _name],
                    cwd=Path(__file__).parent.parent, env=child_env, capture_output=True, text=True, timeout=15)
            except subprocess.TimeoutExpired:
                self.fail("socket/abort test exceeded its 15-second deadline")
            self.assertEqual(run.returncode, 0, run.stdout + run.stderr)
            if "skipped=1" in run.stderr:
                self.skipTest("child: sandbox denies TCP loopback bind; socketpair tests run")
        setattr(cls, name, bounded)
    return cls


class HAErrorAssertions:
    def assertRefused(self, word, action):
        try:
            result = action()
        except AdapterError as error:  # pure validators/private transport only
            self.assertEqual(error.word, word)
            self.assertEqual(error.body(), {"error": word})
            self.assertEqual(str(error), word)
        else:
            self.assertIsInstance(result, DispatchResult)
            self.assertEqual((result.error, result.frame, result.pairing), (word, None, None))
            if result.outcome == "uncertain":
                self.assertTrue(result.cancelled)
                self.assertIsNotNone(result.quarantine_epoch)
