"""Migracja meta.posted (JSON) → exact_fingerprints w D1.

Użycie:
  $env:STATE_API_URL=...
  $env:STATE_SECRET=...
  python migrate_posted_to_fp.py
"""

from __future__ import annotations

import os
import sys

from bot import load_dev_vars, fetch_remote_state, use_remote_state
from dedup_client import DedupClient

load_dev_vars()


def main() -> int:
    if not use_remote_state():
        print("Brak STATE_API_URL / STATE_SECRET", file=sys.stderr)
        return 1
    state = fetch_remote_state(force=True)
    posted = state.get("posted") or []
    exact = [k for k in posted if isinstance(k, str) and k.startswith(("sha256:", "url:", "redgifs:"))]
    print(f"posted={len(posted)} exact_to_migrate={len(exact)}")
    client = DedupClient(os.environ["STATE_API_URL"].rstrip("/"), os.environ["STATE_SECRET"].strip())
    # chunk to avoid huge payloads
    chunk = 500
    total = 0
    for i in range(0, len(exact), chunk):
        part = exact[i : i + chunk]
        res = client.migrate_posted(part)
        print(f"chunk {i}-{i + len(part)}: {res}")
        total += len(part)
    print(f"done attempted={total}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
