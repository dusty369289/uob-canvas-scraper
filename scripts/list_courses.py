"""List the user's enrolled Canvas courses.

Usage:
    python scripts/list_courses.py             # human-readable table
    python scripts/list_courses.py --json      # machine-readable JSON
    python scripts/list_courses.py --all       # include concluded/inactive enrolments

Each row shows: <course_id>  <course_code>  <name>
"""
from __future__ import annotations

import argparse
import json
import sys

from canvas import CanvasClient, clean_course_name


def fetch_courses(include_inactive: bool) -> list[dict]:
    client = CanvasClient()
    params = {"per_page": 100}
    if not include_inactive:
        params["enrollment_state"] = "active"
    return list(client.paginate("/api/v1/courses", **params))


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawTextHelpFormatter)
    parser.add_argument("--json", action="store_true", help="emit JSON instead of a table")
    parser.add_argument("--all", action="store_true", help="include concluded enrolments")
    args = parser.parse_args()

    courses = fetch_courses(include_inactive=args.all)
    rows = [
        {
            "id": c["id"],
            "course_code": c.get("course_code"),
            "name": c.get("name"),
            "clean_name": clean_course_name(c.get("name") or ""),
            "term_id": c.get("enrollment_term_id"),
        }
        for c in courses
    ]

    if args.json:
        print(json.dumps(rows, indent=2, ensure_ascii=False))
        return 0

    if not rows:
        print("No courses found. Check CANVAS_API_TOKEN in .env.")
        return 1

    id_w = max(len(str(r["id"])) for r in rows)
    code_w = max(len(r["course_code"] or "") for r in rows)
    print(f"{'ID':<{id_w}}  {'CODE':<{code_w}}  NAME")
    for r in rows:
        print(f"{r['id']:<{id_w}}  {(r['course_code'] or ''):<{code_w}}  {r['name']}")
    print(f"\n{len(rows)} course(s). Use IDs with: python scripts/scrape.py <id> [<id> ...]")
    return 0


if __name__ == "__main__":
    sys.exit(main())
