"""Execute a Python module with the statically linked Nautilus runtime."""

import sys

from . import launch

launch(sys.argv[1:] or ["-m", "gate_dashboard"])
