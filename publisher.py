"""Orkiestracja publikacji mediów: dedup lokalny + D1 claim → channel lease → Discord → finalize."""

from __future__ import annotations

import os
import time
from typing import Callable

from config import MAX_FILES_PER_MESSAGE, MAX_UPLOAD_BYTES, ROLE_ID, is_d1_quota_message
from dedup_client import (
    DedupClient,
    classify_discord_error,
    keys_from_fingerprint_list,
    new_lease_owner,
    new_operation_id,
    perceptual_payload,
    request_hash_for_claim,
)
from http_client import SendResult, download_file_within_limit, media_file, post_to_discord
from media_dedup import (
    analyze_media,
    exact_media_keys,
    is_unsupported_video_hint,
    normalized_media_url,
)
from state_store import PostedHistory


class Publisher:
    """Jednolita ścieżka wysyłki plików na Discorda z obsługą trybów `json` oraz `d1`."""

    def __init__(
        self,
        history: PostedHistory,
        dedup: DedupClient | None = None,
        *,
        role_id: str = ROLE_ID,
    ) -> None:
        self.history = history
        self.dedup = dedup
        self.role_id = role_id
        self.quota_exhausted: bool = False

    def _claimed_by(self) -> str:
        return f"bot:{os.environ.get('GITHUB_RUN_ID', 'local')}"

    def _soft_skip(
        self,
        keys: list[str],
        message: str,
        *,
        media_id: str | None = None,
        remember_d1: bool = True,
    ) -> SendResult:
        """Wspólny soft-skip: zapisuje wyłącznie klucze dokładne (bez dryfu perceptual)."""
        exact_str = exact_media_keys(keys)
        self.history.mark(exact_str)
        if self.dedup and remember_d1:
            exact_objs = keys_from_fingerprint_list(exact_str)
            if exact_objs:
                self.dedup.remember_exact(exact_objs, media_id=media_id)
        if message:
            print(message)
        return SendResult(success=False, complete=True)

    def _publish_plain(
        self,
        channel_id: str,
        content: str,
        files: list[tuple],
        keys: list[str],
    ) -> SendResult:
        """Wysyłka bez transakcji D1 (tryb json lub awaryjny fallback przy braku limitu zapisów D1)."""
        ok, _mid, _status = post_to_discord(
            channel_id, content, files=files, embeds=False, role_id=self.role_id
        )
        if ok:
            self.history.mark(keys)
            return SendResult(success=True, complete=True)
        return SendResult(success=False, complete=False)

    def _claim_with_retry(
        self, exact: list[dict], channel_id: str
    ) -> tuple[str, str, dict]:
        op_id = new_operation_id()
        claim = self.dedup.claim(op_id, exact, str(channel_id), claimed_by=self._claimed_by())
        if (
            not claim.get("ok")
            and claim.get("error") == "claim_conflict"
            and not is_d1_quota_message(claim)
        ):
            try:
                exp = self.dedup.expire_pending()
                if exp.get("expired"):
                    print(f"D1 expire before retry: {exp}")
                op_id = new_operation_id()
                claim = self.dedup.claim(
                    op_id, exact, str(channel_id), claimed_by=self._claimed_by()
                )
            except Exception as exc:
                print(f"D1 expire/retry failed: {exc}")
        req_hash = claim.get("request_hash") or request_hash_for_claim(exact, str(channel_id), None)
        return op_id, req_hash, claim

    def publish_files(
        self,
        channel_id: str,
        header: str,
        files: list[tuple],
        keys: list[str],
        *,
        vhash_frames: list[dict] | None = None,
        source_label: str = "",
        extra_exact: list[str] | None = None,
    ) -> SendResult:
        """Publikuje jedną paczkę plików: w trybie D1 egzekwuje claim → channel lease → send → finalize."""
        if self.quota_exhausted:
            return SendResult.empty()
        all_keys = list(dict.fromkeys([*(extra_exact or []), *keys]))

        if not self.dedup:
            if self.history.is_duplicate_media(all_keys):
                sample = (exact_media_keys(all_keys) or all_keys)[0][:48]
                return self._soft_skip(
                    all_keys, f"Pominięto duplikat (json): {sample}…", remember_d1=False
                )
            return self._publish_plain(channel_id, header, files, all_keys)

        exact = keys_from_fingerprint_list(all_keys)
        if not exact:
            return self._publish_plain(channel_id, header, files, all_keys)

        op_id, req_hash, claim = self._claim_with_retry(exact, str(channel_id))
        if not claim.get("ok"):
            return self._handle_failed_claim(channel_id, all_keys, exact, op_id, claim)

        return self._publish_claimed(
            channel_id=str(channel_id),
            header=header,
            files=files,
            all_keys=all_keys,
            exact=exact,
            vhash_frames=vhash_frames,
            source_label=source_label,
            op_id=op_id,
            req_hash=req_hash,
            media_id=claim.get("media_id"),
        )

    def _handle_failed_claim(
        self,
        channel_id: str,
        all_keys: list[str],
        exact: list[dict],
        op_id: str,
        claim: dict,
    ) -> SendResult:
        err = claim.get("error")
        reason = str(claim.get("reason") or "")

        if is_d1_quota_message(claim):
            # Fail-closed: na efemerycznym runnerze GitHub Actions wysyłka bez zapisu do D1
            # powodowała wysyłanie tych samych postów w pętli przy każdym kolejnym cronie.
            self.quota_exhausted = True
            print(
                f"D1 daily write limit wyczerpany — przerywam publikację do resetu limitu (00:00 UTC): "
                f"{reason[:140]}"
            )
            return SendResult(success=False, complete=False)

        if err in ("exact_exists", "identity_conflict"):
            if err == "identity_conflict":
                self.dedup.decision(
                    operation_id=op_id,
                    media_id=claim.get("media_id"),
                    decision="skip",
                    decision_tier="exact",
                    reject_reason=err,
                    channel_id=str(channel_id),
                )
            # Dopisz pozostałe klucze exact tylko gdy jest ich więcej niż jeden (i brak konfliktu tożsamości)
            need_remember = err == "exact_exists" and len(exact) > 1
            return self._soft_skip(
                all_keys,
                f"D1 skip ({err}): {exact[0]['type']}:{exact[0]['value'][:32]}…",
                media_id=claim.get("media_id"),
                remember_d1=need_remember,
            )

        if err == "claim_conflict":
            # Aktywny hold innego procesu — complete=False, żeby nie zamknąć posta Reddita na stałe
            print(
                f"D1 claim_conflict (transient): {exact[0]['type']}:{exact[0]['value'][:32]}… "
                f"held={claim.get('held_by')} status={claim.get('held_status')} reason={reason[:80]}"
            )
            return SendResult(success=False, complete=False)

        # Błąd sieci / HTTP 5xx Workera w trybie D1: nigdy nie wysyłaj bez claimu (spróbujemy w kolejnym runie)
        print(f"D1 claim niedostępny ({err or claim.get('http_status')}) — pomijam wysyłkę w tym przebiegu: {claim}")
        return SendResult(success=False, complete=False)

    def _publish_claimed(
        self,
        *,
        channel_id: str,
        header: str,
        files: list[tuple],
        all_keys: list[str],
        exact: list[dict],
        vhash_frames: list[dict] | None,
        source_label: str,
        op_id: str,
        req_hash: str,
        media_id: str | None,
    ) -> SendResult:
        owner = new_lease_owner()
        lease = self.dedup.acquire_lease(channel_id, owner)
        if not lease.get("ok"):
            if is_d1_quota_message(lease):
                self.quota_exhausted = True
            # Egzekwowanie channel lease (pkt 5 planu): brak lease → nie wolno publikować
            print(
                f"D1 channel lease zajęty lub niedostępny dla #{channel_id} "
                f"({lease.get('error')}, owner={lease.get('lease_owner')}) — zwalniam claim"
            )
            self.dedup.release(op_id, req_hash)
            return SendResult(success=False, complete=False)

        lease_version = int(lease["lease_version"])
        try:
            if self.history.perceptual.matches(all_keys):
                self.dedup.release(op_id, req_hash)
                self.dedup.decision(
                    operation_id=op_id,
                    media_id=media_id,
                    decision="skip",
                    decision_tier="perceptual",
                    reject_reason="perceptual_match",
                    channel_id=channel_id,
                )
                return self._soft_skip(
                    all_keys,
                    "Pominięto duplikat perceptual — release claim, exact only",
                    media_id=media_id,
                    remember_d1=True,
                )

            nonce = op_id.replace("-", "")[:32]
            bp = self.dedup.begin_publish(
                op_id,
                req_hash,
                discord_nonce=nonce,
                lease_owner=owner,
                lease_version=lease_version,
            )
            if not bp.get("ok"):
                if is_d1_quota_message(bp):
                    self.quota_exhausted = True
                print(f"D1 begin-publish nieudany ({bp.get('error')}) — release, spróbujemy później")
                self.dedup.release(op_id, req_hash)
                return SendResult(success=False, complete=False)

            content = f"{header}\n-# op:{nonce}" if header else f"-# op:{nonce}"
            ok, message_id, status = post_to_discord(
                channel_id, content, files=files, embeds=False, role_id=self.role_id
            )
            perc, frames = perceptual_payload(all_keys, vhash_frames=vhash_frames)

            if ok and message_id:
                fin = self.dedup.finalize(
                    operation_id=op_id,
                    request_hash=req_hash,
                    outcome="published",
                    channel_id=channel_id,
                    discord_message_id=message_id,
                    source_label=source_label,
                    lease_owner=owner,
                    lease_version=lease_version,
                    perceptual=perc,
                    vhash_frames=frames,
                )
                if not fin.get("ok"):
                    print(f"Ostrzeżenie: D1 finalize published nieudany: {fin.get('error')} (op {op_id})")
                self.history.mark(all_keys)
                return SendResult(success=True, complete=True)

            kind = classify_discord_error(status, after_send=True)
            if kind == "ambiguous" or (not ok and status is None):
                self.dedup.finalize(
                    operation_id=op_id,
                    request_hash=req_hash,
                    outcome="uncertain",
                    channel_id=channel_id,
                    lease_owner=owner,
                    lease_version=lease_version,
                )
                print(f"Discord ambiguous — operation {op_id} → uncertain (no republish yet)")
                return SendResult(success=False, complete=False)

            self.dedup.finalize(
                operation_id=op_id,
                request_hash=req_hash,
                outcome="hard_fail",
                channel_id=channel_id,
            )
            print("Upload nieudany (hard_fail) — claim released")
            return SendResult(success=False, complete=False)
        finally:
            self.dedup.release_lease(channel_id, owner, lease_version)

    def send_media(
        self,
        channel_id: str,
        header: str,
        urls: list[str],
        name_prefix: str,
        *,
        source_label: str = "",
    ) -> SendResult:
        """Pobiera, waliduje i wysyła obrazy/wideo w paczkach do 10 załączników / 9.5 MiB."""
        if not urls or self.quota_exhausted:
            return SendResult.empty()

        items: list[tuple[tuple, list[str], list[dict]]] = []
        hard_fails = 0

        for i, url in enumerate(urls):
            media_key = normalized_media_url(url)
            url_key = f"url:{media_key}" if media_key else ""
            if url_key and url_key in self.history:
                continue

            downloaded = download_file_within_limit(url)
            if not downloaded:
                print(f"Pominięto niedostępne media: {url[:120]}")
                hard_fails += 1
                if url_key:
                    self.history.mark([url_key])
                continue

            data, content_type = downloaded
            if is_unsupported_video_hint(name=url, content_type=content_type):
                print(f"Pominięto nieobsługiwany format wideo (tylko MP4): {url[:120]}")
                hard_fails += 1
                if url_key:
                    self.history.mark([url_key])
                continue

            analysis = analyze_media(data, name=url, content_type=content_type, source_url=url)
            if analysis is None:
                print(f"Pominięto nieprawidłowe media (HTML/placeholder/uszkodzony): {url[:120]}")
                hard_fails += 1
                if url_key:
                    self.history.mark([url_key])
                continue

            if self.history.is_duplicate_media(analysis.keys):
                label = next(
                    (k for k in analysis.keys if k.startswith(("dhash:", "vhash:", "sha256:"))),
                    analysis.keys[0],
                )[:48]
                self._soft_skip(analysis.keys, f"Pominięto duplikat obrazu/pliku: {label}…")
                continue

            discord_file = media_file(url, data, f"{name_prefix}_{i + 1}", kind=analysis.kind)
            items.append((discord_file, analysis.keys, analysis.vhash_frames))

        if not items:
            # Gdy wystąpiły martwe media, nie zamykaj ID posta Reddita (spróbujemy innego kandydata)
            return SendResult(success=False, complete=(hard_fails == 0))

        batches: list[list[tuple[tuple, list[str], list[dict]]]] = []
        current: list[tuple[tuple, list[str], list[dict]]] = []
        size = 0
        for item in items:
            file_bytes_len = len(item[0][1])
            if current and (
                len(current) == MAX_FILES_PER_MESSAGE or size + file_bytes_len > MAX_UPLOAD_BYTES
            ):
                batches.append(current)
                current, size = [], 0
            current.append(item)
            size += file_bytes_len
        if current:
            batches.append(current)

        any_ok = False
        all_batches_ok = True
        for idx, batch in enumerate(batches):
            files = [file for file, _keys, _frames in batch]
            batch_keys = [k for _file, keys, _frames in batch for k in keys]
            # Timestampy klatek przekazujemy tylko dla pojedynczego wideo w paczce (1 media_id)
            batch_frames = batch[0][2] if len(batch) == 1 else None
            result = self.publish_files(
                channel_id,
                header if idx == 0 else "",
                files,
                batch_keys,
                vhash_frames=batch_frames,
                source_label=source_label,
            )
            if result.success:
                any_ok = True
            elif not result.complete:
                all_batches_ok = False
                print(f"Nieudana paczka załączników {idx + 1}/{len(batches)}")
            if idx + 1 < len(batches):
                time.sleep(1)

        return SendResult(success=any_ok, complete=all_batches_ok)

    def send_redgifs(
        self,
        channel_id: str,
        gif_id: str,
        header: str,
        resolve_mp4: Callable[[str, dict | None], bytes | None],
        urls: dict | None = None,
    ) -> SendResult:
        """Pobiera i publikuje pojedynczy film RedGifs."""
        if self.quota_exhausted:
            return SendResult.empty()
        gif_id = (gif_id or "").strip().lower()
        if not gif_id:
            return SendResult.empty()
        gif_key = f"redgifs:{gif_id}"
        if gif_key in self.history:
            return SendResult(success=False, complete=True)

        video_bytes = resolve_mp4(gif_id, urls)
        if not video_bytes:
            self.history.mark([gif_key])
            print(f"Pominięto RedGifs bez pliku mp4: {gif_id}")
            return SendResult(success=False, complete=True)

        analysis = analyze_media(video_bytes, name=f"{gif_id}.mp4", content_type="video/mp4")
        content_keys = analysis.keys if analysis else []
        vhash_frames = analysis.vhash_frames if analysis else []
        combined_keys = [gif_key, *content_keys]

        if self.history.is_duplicate_media(combined_keys):
            return self._soft_skip(combined_keys, f"Pominięto duplikat wideo RedGifs: {gif_id}")

        return self.publish_files(
            channel_id,
            header,
            [(f"{gif_id}.mp4", video_bytes, "video/mp4")],
            content_keys,
            vhash_frames=vhash_frames,
            source_label=f"redgifs:{gif_id}",
            extra_exact=[gif_key],
        )
