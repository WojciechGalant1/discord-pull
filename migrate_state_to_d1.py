"""
Jednorazowa migracja lokalnych plików JSON → Cloudflare D1 przez Worker /state.

  python migrate_state_to_d1.py

Czyta STATE_API_URL / STATE_SECRET ze środowiska albo z lokalnego .dev.vars.
Wczytuje sources.json, posted.json, rotation.json, schedule.json z katalogu skryptu.
"""
from __future__ import annotations

import os
from pathlib import Path
import sys

from config import load_dev_vars, read_json
from http_client import request_with_retries

ROOT = Path(__file__).resolve().parent


def main() -> None:
    load_dev_vars()
    base = (os.environ.get("STATE_API_URL") or "").rstrip("/")
    secret = (os.environ.get("STATE_SECRET") or "").strip()
    if not base or not secret:
        sys.exit("Brak STATE_API_URL / STATE_SECRET (środowisko albo .dev.vars)")

    sources_file = read_json(str(ROOT / "sources.json"), {})
    payload: dict = {
        "repository": sources_file.get("repository") or os.environ.get("GITHUB_REPOSITORY"),
        "sources": sources_file.get("sources") or [],
        "posted": read_json(str(ROOT / "posted.json"), []),
        "rotation": read_json(str(ROOT / "rotation.json"), {"next_index": 0}),
        "schedule": read_json(str(ROOT / "schedule.json"), None),
    }
    if not payload["schedule"]:
        payload.pop("schedule")

    print(
        f"Import → {base}/state | sources={len(payload['sources'])} "
        f"posted={len(payload['posted'])} rotation={payload['rotation']}"
    )
    res = request_with_retries(
        "PUT",
        f"{base}/state",
        headers={
            "Authorization": f"Bearer {secret}",
            "Content-Type": "application/json",
            "User-Agent": "discord-pull-migrate",
        },
        json=payload,
        timeout=120,
    )
    print(res.status_code, res.text[:500])
    res.raise_for_status()
    print("OK — stan w D1.")


if __name__ == "__main__":
    main()
