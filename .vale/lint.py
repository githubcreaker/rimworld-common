"""Check the common repository's Markdown, straight quotes and Python prose."""

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "Tests/Release"))
import prose

if __name__ == "__main__":
    sys.exit(prose.main(ROOT))
