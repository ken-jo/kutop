"""Compatibility namespace for the old kubetop import name.

New code should import :mod:`kutop`. Legacy imports such as
``import kubetop.config`` resolve to the *same* module objects as
``kutop.config`` (not a second copy), via a small meta-path alias, so classes,
module globals and plugin registries stay shared between the two names.
"""

from __future__ import annotations

import importlib
import importlib.abc
import importlib.util
import sys

from kutop import __version__

_PREFIX = __name__ + "."
_TARGET = "kutop."


class _KutopAlias(importlib.abc.MetaPathFinder, importlib.abc.Loader):
    """Map ``kubetop.<x>`` to the already-importable ``kutop.<x>`` module."""

    def find_spec(self, fullname, path=None, target=None):
        if not fullname.startswith(_PREFIX) or fullname == _PREFIX + "__main__":
            return None
        return importlib.util.spec_from_loader(fullname, self)

    def create_module(self, spec):
        # Returning the real module makes the import system register it under
        # the alias name too; its own __name__/__spec__ are left untouched.
        return importlib.import_module(_TARGET + spec.name[len(_PREFIX):])

    def exec_module(self, module) -> None:
        pass  # already executed under its kutop name


if not any(isinstance(f, _KutopAlias) for f in sys.meta_path):
    sys.meta_path.insert(0, _KutopAlias())

__all__ = ["__version__"]
