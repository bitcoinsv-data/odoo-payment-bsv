"""Vendored Bitcoin Core test framework files (MIT, see COPYING and SOURCE.txt).

The two files are kept byte for byte. `secp256k1.py` imports two assert helpers
from the Bitcoin Core test framework, so they are provided here for the length
of that import only. They are adapted from `assert_equal` and `assert_not_equal`
in `test/functional/test_framework/util.py` of the same Bitcoin Core commit.
"""

import sys
import types


def _assert_equal(thing1, thing2, *args):
    if thing1 != thing2 or any(thing1 != arg for arg in args):
        raise AssertionError("not(%s)" % " == ".join(str(arg) for arg in (thing1, thing2) + args))


def _assert_not_equal(thing1, thing2, *, error_message=""):
    if thing1 == thing2:
        raise AssertionError("%s: %s == %s" % (error_message, thing1, thing2))


def _load_secp256k1():
    from importlib import import_module
    names = ("test_framework", "test_framework.util")
    saved = {name: sys.modules.get(name) for name in names}
    package = types.ModuleType("test_framework")
    package.__path__ = []
    util = types.ModuleType("test_framework.util")
    util.assert_equal = _assert_equal
    util.assert_not_equal = _assert_not_equal
    package.util = util
    sys.modules["test_framework"] = package
    sys.modules["test_framework.util"] = util
    try:
        return import_module(__name__ + ".secp256k1")
    finally:
        for name in names:
            if saved[name] is None:
                sys.modules.pop(name, None)
            else:
                sys.modules[name] = saved[name]
