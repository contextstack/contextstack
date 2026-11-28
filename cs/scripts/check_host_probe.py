"""Name the host probe a check rule runs, for the sandboxed land check to skip.

usage: check_host_probe.py command [argument ...]

Exits 0 and prints the name when the first tasks/regressions/ word of the command is listed in
policy/land-host-probes.json "probes", or is a regression's own check whose goal.md declares host_only:.
Exits 1 for every other command. Paths are read under the working directory, the code root.
"""
import json
import re
import sys
from pathlib import Path

PREFIX = "tasks/regressions/"


def host_probe(command, root=Path()):
    word = next((word for word in command if word.startswith(PREFIX)), None)
    if word is None:
        return None
    name = word[len(PREFIX):].removesuffix("/check")
    if name in json.loads((root / "policy/land-host-probes.json").read_text())["probes"]:
        return name
    goal = root / PREFIX / name / "goal.md"
    if not word.endswith("/check") or not goal.is_file():
        return None
    parts = goal.read_text().split("---\n", 2)
    declared = len(parts) == 3 and not parts[0] and re.search(r"^host_only: ", parts[1], re.M)
    return name if declared else None


if __name__ == "__main__":
    probe = host_probe(sys.argv[1:])
    if probe is None:
        sys.exit(1)
    print(probe)
