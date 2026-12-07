"""Migracja meta.posted (JSON) → exact_fingerprints w D1.

Użycie:
  $env:STATE_API_URL=...
  $env:STATE_SECRET=...
  python migrate_posted_to_fp.py
"""

from __future__ import annotations

import sys

from config import load_dev_vars
from dedup_client import DedupClient
from media_dedup import exact_media_keys
from state_store import StateStore


def main() -> int:
    load_dev_vars()
    state = StateStore.from_env()
    if not state.is_remote:
        print("Brak STATE_API_URL / STATE_SECRET", file=sys.stderr)
        return 1
    remote = state.fetch_remote(force=True)
    posted = remote.get("posted") or []
    exact = exact_media_keys(posted)
    print(f"posted={len(posted)} exact_to_migrate={len(exact)}")
    client = DedupClient(state.api_url, state.secret)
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
