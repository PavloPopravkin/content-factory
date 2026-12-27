"""List every controller route of the Postiz fork for the gate test (OPS-3, docs/policy-api.md).

    python3 scripts/extract_postiz_routes.py /path/to/postiz-cf > tests/fixtures/postiz_routes.json

Reads the NestJS decorators as text, without node and without the fork's dependencies. Paths are the external ones:
nginx of the fork strips `/api` before the backend. A decorator the script cannot read stops it, so a route never goes
missing in silence. Routes mounted outside controllers (MCP, swagger) are not here: see the table in postiz_gate.py.
"""
from __future__ import annotations

import json
from pathlib import Path
import re
import sys

SOURCES = "apps/backend/src"
EXTERNAL_PREFIX = "/api"
VERBS = "Get|Post|Put|Delete|Patch|All|Head|Options|Sse|Search"
DECORATOR = re.compile(rf"^[ \t]*@(Controller|{VERBS})\(", re.MULTILINE)
ARGUMENT = re.compile(r"""\s*(?:(['"`])([^'"`$]*)\1)?\s*\)""")  # one plain literal or nothing


def routes_of(source: str, name: str) -> list[dict[str, str]]:
    routes = []
    prefix = None
    for match in DECORATOR.finditer(source):
        line = source.count("\n", 0, match.end()) + 1
        argument = ARGUMENT.match(source, match.end())
        if argument is None:
            raise SystemExit(f"{name}:{line}: cannot read the path of @{match[1]}")
        path = (argument[2] or "").strip("/")
        if match[1] == "Controller":
            prefix = path
            continue
        if prefix is None:
            raise SystemExit(f"{name}:{line}: @{match[1]} before any @Controller")
        full = "/".join(part for part in (EXTERNAL_PREFIX, prefix, path) if part)
        method = "GET" if match[1] == "Sse" else match[1].upper()
        routes.append({"method": method, "path": full, "source": f"{name}:{line}"})
    return routes


def main(argv: list[str]) -> int:
    if len(argv) != 2:
        raise SystemExit(f"usage: {argv[0]} /path/to/postiz-cf")
    root = Path(argv[1])
    routes = []
    for file in sorted((root / SOURCES).rglob("*.ts")):
        if not file.name.endswith(".spec.ts"):
            routes += routes_of(file.read_text(encoding="utf-8"), file.relative_to(root / SOURCES).as_posix())
    if not routes:
        raise SystemExit(f"no controller routes under {root / SOURCES}")
    routes.sort(key=lambda route: (route["path"], route["method"]))
    # One route a line: a changed route is one line of the diff.
    print("[\n" + ",\n".join(json.dumps(route, ensure_ascii=False) for route in routes) + "\n]")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
