"""Fail if the at-most-once limitation text is missing from the docs.

Remove the check and the text together, in the change that makes the four
default plugins acknowledged.
"""

import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
FILES = [
    ROOT / "docs" / "reference" / "known-limitations.md",
    ROOT / "docs" / "operations" / "pilot-guide.md",
]
REQUIRED = [
    "at-most-once",
    "sysmon",
    "network_security",
    "host_security_posture",
    "windows_event_log",
    "gaps when the indexer is slow or restarts",
    "about 40 percent of sysmon metrics in the 3x test at close-out",
]
BLOCK = re.compile(
    r"<!-- delivery-limitation:start -->(.*?)<!-- delivery-limitation:end -->",
    re.DOTALL,
)


def main() -> int:
    failed = False
    for path in FILES:
        text = path.read_text(encoding="utf-8") if path.exists() else ""
        match = BLOCK.search(text)
        block = " ".join(match.group(1).split()).lower() if match else ""
        missing = [item for item in REQUIRED if item.lower() not in block]
        if missing:
            failed = True
            print(f"{path.relative_to(ROOT)}: missing {missing}")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
