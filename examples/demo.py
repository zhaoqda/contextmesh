"""Run the same two-member review as the installed contextmesh demo command."""
import subprocess
import sys
from pathlib import Path

if __name__ == "__main__":
    script = Path(__file__).resolve().parents[1] / "contextmesh.py"
    raise SystemExit(subprocess.call([sys.executable, str(script), "demo", *sys.argv[1:]]))
