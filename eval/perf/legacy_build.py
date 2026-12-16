"""Measure process RSS for old checkouts with no --profile option."""

import json
import resource
import runpy
import sys
from pathlib import Path

sys.path.insert(0, ".")
out = Path(sys.argv.pop(1))
try:
    runpy.run_module("code_intel.cli", run_name="__main__")
finally:
    rss = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
    out.write_text(json.dumps({"peak_rss_bytes": rss if sys.platform == "darwin" else rss * 1024}))
