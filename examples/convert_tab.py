"""Compatibility launcher: this script now lives in the package as ``capture.ui.conversion_tab``."""

import runpy
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

if __name__ == "__main__":
    runpy.run_module("capture.ui.conversion_tab", run_name="__main__", alter_sys=True)
else:
    import importlib

    sys.modules[__name__] = importlib.import_module("capture.ui.conversion_tab")
