"""
Jednorazowa migracja lokalnych plików JSON → Cloudflare D1 przez Worker /state.

  python migrate_state_to_d1.py

Czyta STATE_API_URL / STATE_SECRET z środowiska albo z lokalnego .dev.vars.
Wczytuje sources.json, posted.json, rotation.json, schedule.json z katalogu skryptu.
"""
from __future__ import annotations

import json
import os
import sys
from pathlib import Path

import requests

ROOT = Path(__file__).resolve().parent


def load_dev_vars():
    path = ROOT / ".dev.vars"
    if not path.exists():
        return
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        key = key.strip()
        value = value.strip().strip('"').strip("'")
        if key and key not in os.environ:
            os.environ[key] = value


def load(name: str, default):
    path = ROOT / name
    if not path.exists():
        return default
    with path.open(encoding="utf-8") as f:
        return json.load(f)


def main():
    load_dev_vars()
    base = (os.environ.get("STATE_API_URL") or "").rstrip("/")
    secret = (os.environ.get("STATE_SECRET") or "").strip()
    if not base or not secret:
        sys.exit("Brak STATE_API_URL / STATE_SECRET (środowisko albo .dev.vars)")

    sources_file = load("sources.json", {})
    payload = {
        "repository": sources_file.get("repository") or os.environ.get("GITHUB_REPOSITORY"),
        "sources": sources_file.get("sources") or [],
        "posted": load("posted.json", []),
        "rotation": load("rotation.json", {"next_index": 0}),
        "schedule": load("schedule.json", None),
    }
    if not payload["schedule"]:
        payload.pop("schedule")

    print(
        f"Import → {base}/state | sources={len(payload['sources'])} "
        f"posted={len(payload['posted'])} rotation={payload['rotation']}"
    )
    res = requests.put(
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
    print("OK — stan w D1. Możesz wyłączyć commitowanie posted/rotation/schedule w Actions.")


if __name__ == "__main__":
    main()
