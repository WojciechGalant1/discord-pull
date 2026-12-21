"""Główny punkt wejścia bota discord-pull: kolejka źródeł, synchronizacja stanu i publikacja."""

from __future__ import annotations

import os
import time
import traceback

from config import ROLE_ID, SOURCES_PER_RUN, load_dev_vars, source_label
from dedup_client import create_dedup_client, get_dedup_backend, load_perceptual_index
from publisher import Publisher
from sources_reddit import process_subreddit, process_user
from sources_redgifs import RedGifsClient
from state_store import StateStore


def process_source(
    source: tuple[str, str, str],
    publisher: Publisher,
    redgifs: RedGifsClient,
) -> None:
    kind, name, channel_id = source
    try:
        if kind == "reddit":
            process_subreddit(name, channel_id, publisher, redgifs)
        elif kind == "user":
            process_user(name, channel_id, publisher, redgifs)
        elif kind == "redgifs":
            redgifs.process_niche(name, channel_id, publisher)
        else:
            print(f"Nieznany typ źródła: {kind}")
    except Exception as exc:
        print(f"Błąd dla {source_label(kind, name)}: {exc}")
        traceback.print_exc()


def main() -> None:
    load_dev_vars()

    discord_token = os.environ.get("DISCORD_TOKEN", "").strip()
    if not discord_token:
        raise RuntimeError("Brak sekretu DISCORD_TOKEN z tokenem bota Discorda.")

    state = StateStore.from_env()
    if state.is_remote:
        print(f"Stan: zdalny D1 przez {state.api_url}/state")
        state.fetch_remote(force=True)
    else:
        print("Stan: lokalne pliki JSON (brak STATE_API_URL / STATE_SECRET)")

    print(f"DEDUP_BACKEND={get_dedup_backend()}")
    dedup = create_dedup_client()

    sources = state.load_sources()
    if not sources:
        print("Brak źródeł. Dodaj je na Discordzie komendą /add, np. /add source:r/NazwaSubreddita")
        return

    fresh_state = state.state_is_from_other_repo()
    if fresh_state:
        print("Stan pochodzi z innego repozytorium (kopia z szablonu). Zaczynam od zera.")
    history = state.load_posted_history(fresh=fresh_state)

    if dedup:
        try:
            t0 = time.time()
            perc_keys = load_perceptual_index(dedup)
            added = history.add_perceptual_only(perc_keys)
            print(
                f"D1 indeks perceptual: {len(perc_keys)} kluczy (+{added} nowych) "
                f"w {time.time() - t0:.1f}s"
            )
        except Exception as err:
            print(f"Ostrzeżenie: nie wczytano indeksu perceptual z D1: {err}")

    publisher = Publisher(history=history, dedup=dedup, role_id=ROLE_ID)
    redgifs = RedGifsClient()
    only_source = os.environ.get("ONLY_SOURCE", "").strip()
    reddit_paused = state.is_reddit_paused()
    if reddit_paused:
        print("Reddit tymczasowo wstrzymany (reddit_paused=True) — pomijam źródła r/ i u/.")

    if only_source:
        chosen = [s for s in sources if source_label(s[0], s[1]).lower() == only_source.lower()]
        if not chosen:
            print(f"Źródła {only_source} nie ma na liście.")
        index = 0 if fresh_state else state.load_rotation_index() % len(sources)
        try:
            for source in chosen:
                if publisher.quota_exhausted:
                    break
                if reddit_paused and source[0] in ("reddit", "user"):
                    print(f"Pomijam {source_label(source[0], source[1])} — Reddit jest wstrzymany.")
                    continue
                print(f"Na żądanie (/post): {only_source} → kanał {source[2]}")
                process_source(source, publisher, redgifs)
        finally:
            if not publisher.quota_exhausted or history.pending_delta():
                state.save_progress(history, schedule=state.build_schedule(sources, index))
        return

    start_index = 0 if fresh_state else state.load_rotation_index() % len(sources)
    index = start_index
    processed = 0
    visited = 0
    try:
        while processed < min(SOURCES_PER_RUN, len(sources)) and visited < len(sources):
            if publisher.quota_exhausted:
                break
            src = sources[index]
            visited += 1
            if reddit_paused and src[0] in ("reddit", "user"):
                index = (index + 1) % len(sources)
                continue
            print(f"Kolejka: {source_label(*src[:2])} ({index + 1}/{len(sources)})")
            process_source(src, publisher, redgifs)
            if publisher.quota_exhausted:
                break
            index = (index + 1) % len(sources)
            processed += 1
        if reddit_paused and processed == 0:
            print("Brak aktywnych źródeł poza wstrzymanym Redditem.")
    finally:
        # Jeden zapis /state na przebieg zamiast 5× (5-krotnie mniejsze zużycie limitu zapisów D1)
        if processed > 0 or history.pending_delta():
            state.save_progress(
                history,
                index if processed > 0 else None,
                state.build_schedule(sources, index) if processed > 0 else None,
            )


if __name__ == "__main__":
    main()
