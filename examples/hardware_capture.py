"""Compatibility launcher: this script now lives in the package as ``capture.engine.hardware_capture``."""

import runpy
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

if __name__ == "__main__":
    runpy.run_module("capture.engine.hardware_capture", run_name="__main__", alter_sys=True)
else:
    import importlib

    sys.modules[__name__] = importlib.import_module("capture.engine.hardware_capture")
