"""Load pure helper modules without importing Home Assistant."""

import pathlib
import sys
import types

PKG_DIR = pathlib.Path(__file__).resolve().parents[1] / "custom_components" / "max_notify"

if "max_notify" not in sys.modules:
    pkg = types.ModuleType("max_notify")
    pkg.__path__ = [str(PKG_DIR)]
    sys.modules["max_notify"] = pkg
