"""muse-cli import shim.

muse-cli is installed as a uv tool (isolated venv), so plain `python3`
cannot import it; point at that site-packages when needed.
"""
import glob
import os
import sys

try:
    import muse_cli.cli  # noqa: F401
except ImportError:
    for pat in (os.path.expanduser("~/.local/share/uv/tools/muse-cli/lib/python*/site-packages"),
                os.path.expanduser("~/.local/lib/python*/site-packages")):
        for p in sorted(glob.glob(pat)):
            if p not in sys.path:
                sys.path.insert(0, p)
    import muse_cli.cli  # noqa: F401
