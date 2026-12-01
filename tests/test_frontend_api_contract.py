"""Check that Manager Portal API paths used by the React frontend exist in this API.

Scans the sibling frontend checkout (../DineBook/src, or DINEBOOK_FRONTEND_SRC) for
"/api/..." string and template literals in manager-facing files and matches them
against the app's OpenAPI paths. Skipped when the frontend checkout is absent.
"""

import os
import re
import unittest
from pathlib import Path

from app.main import app

FRONTEND_SRC = Path(os.environ.get("DINEBOOK_FRONTEND_SRC", Path(__file__).resolve().parents[2] / "DineBook" / "src"))

# Files whose API calls belong to the Manager Portal (including shared screens it uses).
MANAGER_FILES = (
    "features/manager/",
    "components/manager/",
    "hooks/useManagerDashboard.js",
    "hooks/useManagerAi.js",
    "lib/managerDashboard.js",
    "lib/managerLedger.js",
    "lib/managerAi.js",
    "lib/useRealtimeEvents.js",
    "state/notificationsApi.js",
    "components/notifications/",
    "features/shared/",
    "components/preferences/",
    "components/profile/",
    "lib/passwordChange.js",
)

LITERAL = re.compile(r"`(/api/[^`]*)`|\"(/api/[^\"\s]*)\"|'(/api/[^'\s]*)'")
PLACEHOLDER = re.compile(r"\$\{[^}]*\}")
ROLES = ("manager",)


def _route_patterns():
    patterns = []
    for path in app.openapi()["paths"]:
        patterns.append((path, re.compile("^" + re.sub(r"\\\{[^}]+\\\}", "[^/]+", re.escape(path)) + "$")))
    return patterns


def _candidate_paths(raw):
    """Expand a frontend literal into concrete paths to check (None = can't resolve statically)."""
    # Inline conditionals such as ${editing ? `/${id}` : ""} are optional sub-paths.
    raw = re.sub(r"\$\{[^}]*\?\s*`/\$\{[^}]*\}`\s*:\s*\"\"\s*\}", "", raw)
    path = raw.split("?")[0] if "${" not in raw.split("?")[0] else None
    if path is None:
        path = PLACEHOLDER.sub("{x}", raw)
        if "?" in path:
            path = path.split("?")[0]
        # A trailing ${query} carries the query string, not a path segment.
        if re.search(r"\$\{[^}]*(query|search|params|qs|URLSearchParams)[^}]*\}$", raw, re.I):
            path = path.removesuffix("{x}")
    if path.startswith("/api/{x}/"):
        return [path.replace("/api/{x}/", f"/api/{role}/", 1) for role in ROLES]
    if path.startswith("/api/auth/{x}/"):
        return [path.replace("/api/auth/{x}/", f"/api/auth/{role}/", 1) for role in ROLES]
    return [path]


@unittest.skipUnless(FRONTEND_SRC.is_dir(), f"frontend checkout not found at {FRONTEND_SRC}")
class ManagerFrontendApiContractTests(unittest.TestCase):
    def test_manager_portal_paths_exist(self):
        patterns = _route_patterns()
        missing, checked = [], 0
        for file in sorted(FRONTEND_SRC.rglob("*.js*")):
            rel = file.relative_to(FRONTEND_SRC).as_posix()
            if ".test." in rel or not rel.startswith(MANAGER_FILES):
                continue
            for number, line in enumerate(file.read_text(encoding="utf-8").splitlines(), 1):
                if line.lstrip().startswith(("//", "*", "/*")):
                    continue
                for match in LITERAL.finditer(line):
                    raw = next(group for group in match.groups() if group)
                    for path in _candidate_paths(raw):
                        if "/api/customer/" in path or "/api/chef/" in path or "/api/admin/" in path:
                            continue  # shared screens also hold other portals' paths
                        checked += 1
                        probe = path.replace("{x}", "X")
                        if any(rx.match(probe) for _, rx in patterns):
                            continue
                        # A base path stored in a variable and extended later, e.g.
                        # const base = `/api/${role}/wallet/topups`; ... `${base}/order`.
                        assigned = re.search(
                            r"(?:const|let|var)\s+\w+\s*=\s*$|basePath\s*[:=]\s*$", line[: match.start()]
                        )
                        if assigned and any(p.startswith(path + "/") for p, _ in patterns):
                            continue
                        # A trailing ${...} may hold a whole sub-path, e.g. `${id}/${action}`.
                        prefix = path.split("{x}")[0]
                        if "{x}" in path and any(p.startswith(prefix) for p, _ in patterns):
                            continue
                        missing.append(f"{rel}:{number}  {raw}")
        self.assertGreater(checked, 50, "scanner found too few manager API paths; check MANAGER_FILES")
        self.assertEqual(missing, [], "frontend calls API paths that the backend does not register")

    def test_manager_routes_have_no_duplicates(self):
        seen = {}
        duplicates = []
        for route in app.router.routes:
            for method in getattr(route, "methods", None) or ():
                key = (method, getattr(route, "path", ""))
                if key in seen and key[1].startswith("/api/manager"):
                    duplicates.append(key)
                seen[key] = True
        self.assertEqual(duplicates, [])


if __name__ == "__main__":
    unittest.main()
