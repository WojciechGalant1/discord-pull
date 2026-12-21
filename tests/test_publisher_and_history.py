"""Testy jednostkowe po refaktoryzacji: PerceptualIndex, PostedHistory, Publisher (egzekwowanie lease) i cleanup."""

from __future__ import annotations

import os
import unittest
from unittest.mock import patch

import cleanup_channels
from dedup_client import perceptual_payload
from media_dedup import PerceptualIndex, exact_media_keys
from publisher import Publisher
from state_store import PostedHistory, StateStore

H1 = "f" * 32 + "0" * 32
H2 = "0" * 32 + "f" * 32
H3 = "a" * 32 + "5" * 32


class FakeDedupClient:
    def __init__(self, *, claim_res=None, lease_res=None, begin_res=None, finalize_res=None):
        self.claim_res = claim_res or {
            "ok": True,
            "status": "pending",
            "media_id": "m-1",
            "request_hash": "rh-1",
        }
        self.lease_res = lease_res or {"ok": True, "lease_version": 7, "lease_owner": "o"}
        self.begin_res = begin_res or {"ok": True, "status": "publishing"}
        self.finalize_res = finalize_res or {"ok": True, "status": "published"}
        self.calls: list[tuple[str, object]] = []

    def claim(self, operation_id, exact_keys, channel_id, claimed_by):
        self.calls.append(("claim", operation_id))
        return dict(self.claim_res)

    def expire_pending(self):
        self.calls.append(("expire_pending", None))
        return {"ok": True, "expired": 0}

    def acquire_lease(self, channel_id, lease_owner, ttl_ms=180_000):
        self.calls.append(("acquire_lease", channel_id))
        return dict(self.lease_res)

    def release_lease(self, channel_id, lease_owner, lease_version):
        self.calls.append(("release_lease", (channel_id, lease_version)))
        return {"ok": True}

    def release(self, operation_id, request_hash):
        self.calls.append(("release", operation_id))
        return {"ok": True}

    def begin_publish(self, operation_id, request_hash, **kwargs):
        self.calls.append(("begin_publish", kwargs))
        return dict(self.begin_res)

    def finalize(self, **kwargs):
        self.calls.append(("finalize", kwargs["outcome"]))
        return dict(self.finalize_res)

    def remember_exact(self, exact_keys, media_id=None):
        self.calls.append(("remember_exact", (len(exact_keys), media_id)))
        return {"ok": True}

    def decision(self, **kwargs):
        self.calls.append(("decision", kwargs.get("reject_reason")))
        return {"ok": True}


class TestHistoryAndPerceptual(unittest.TestCase):
    def test_perceptual_only_does_not_bloat_delta(self) -> None:
        hist = PostedHistory(["post123"], mark_as_flushed=True)
        added = hist.add_perceptual_only([f"dhash:{H1}", f"vhash:{H1}.{H2}.{H3}"])
        self.assertEqual(added, 2)
        self.assertEqual(hist.pending_delta(), [])
        self.assertTrue(hist.is_duplicate_media([f"dhash:{H1}"]))
        self.assertTrue(hist.is_duplicate_media([f"vhash:{H3}.{H1}"]))

    def test_perceptual_payload_preserves_frame_idx_and_timestamps(self) -> None:
        _perc, frames = perceptual_payload([f"vhash:{H1}..{H3}"])
        self.assertEqual([f["frame_idx"] for f in frames], [0, 2])

        real_frames = [
            {"frame_idx": 0, "hash": H1, "timestamp_ms": 1420},
            {"frame_idx": 2, "hash": H3, "timestamp_ms": 12780},
        ]
        _perc2, frames2 = perceptual_payload([f"vhash:{H1}..{H3}"], vhash_frames=real_frames)
        self.assertEqual(frames2[0]["timestamp_ms"], 1420)
        self.assertEqual(frames2[1]["frame_idx"], 2)
        self.assertEqual(frames2[1]["timestamp_ms"], 12780)

    def test_perceptual_index_hamming(self) -> None:
        idx = PerceptualIndex([f"dhash:{H1}"])
        near = "f" * 31 + "e" + "0" * 32  # 1 bit różnicy
        far = "0" * 32 + "f" * 32
        self.assertTrue(idx.has_dhash(f"dhash:{near}"))
        self.assertFalse(idx.has_dhash(f"dhash:{far}"))


class TestPublisher(unittest.TestCase):
    def test_occupied_lease_aborts_without_sending_or_marking(self) -> None:
        hist = PostedHistory()
        dedup = FakeDedupClient(
            lease_res={"ok": False, "error": "lease_held", "lease_owner": "other"}
        )
        pub = Publisher(hist, dedup=dedup)
        with patch("publisher.post_to_discord") as mock_discord:
            res = pub.publish_files(
                "ch-1",
                "",
                [("a.mp4", b"data", "video/mp4")],
                ["sha256:deadbeef", f"dhash:{H1}"],
            )
            mock_discord.assert_not_called()
        self.assertFalse(res.success)
        self.assertFalse(res.complete)
        self.assertNotIn("sha256:deadbeef", hist)
        names = [c[0] for c in dedup.calls]
        self.assertIn("release", names)
        self.assertNotIn("begin_publish", names)

    def test_happy_path_fences_and_releases_lease(self) -> None:
        hist = PostedHistory()
        dedup = FakeDedupClient()
        pub = Publisher(hist, dedup=dedup)
        with patch("publisher.post_to_discord", return_value=(True, "msg-99", 200)):
            res = pub.publish_files(
                "ch-1",
                "<@&1>",
                [("a.jpg", b"img", "image/jpeg")],
                ["sha256:aa11", f"dhash:{H1}"],
            )
        self.assertTrue(res.success)
        self.assertTrue(res.complete)
        self.assertIn("sha256:aa11", hist)
        self.assertIn(f"dhash:{H1}", hist)
        names = [c[0] for c in dedup.calls]
        self.assertEqual(
            names,
            ["claim", "acquire_lease", "begin_publish", "finalize", "release_lease"],
        )
        bp_kwargs = dict(dedup.calls)[  # type: ignore[arg-type]
            "begin_publish"
        ]
        self.assertEqual(bp_kwargs["lease_version"], 7)

    def test_exact_exists_skips_redundant_remember_and_avoids_perceptual_drift(self) -> None:
        hist = PostedHistory()
        dedup = FakeDedupClient(
            claim_res={"ok": False, "error": "exact_exists", "media_id": "m-existing"}
        )
        pub = Publisher(hist, dedup=dedup)
        with patch("publisher.post_to_discord") as mock_discord:
            res = pub.publish_files(
                "ch-1",
                "",
                [("a.jpg", b"img", "image/jpeg")],
                ["sha256:known", f"dhash:{H2}"],
            )
            mock_discord.assert_not_called()
        self.assertFalse(res.success)
        self.assertTrue(res.complete)
        self.assertIn("sha256:known", hist)
        self.assertNotIn(f"dhash:{H2}", hist)  # brak dryfu perceptual przy soft-skipie!
        names = [c[0] for c in dedup.calls]
        self.assertNotIn("remember_exact", names)
        self.assertNotIn("decision", names)  # brak zapisu do decisions na rutynowym exact_exists

    def test_d1_quota_and_500_fail_closed_never_spam_discord(self) -> None:
        hist = PostedHistory()
        dedup = FakeDedupClient(
            claim_res={
                "ok": False,
                "error": "d1_quota",
                "reason": "D1_ERROR: Your account has exceeded D1's free tier daily row write limit.",
            }
        )
        pub = Publisher(hist, dedup=dedup)
        with patch("publisher.post_to_discord") as mock_discord:
            res = pub.publish_files(
                "ch-1",
                "",
                [("a.mp4", b"vid", "video/mp4")],
                ["sha256:new-item"],
            )
            mock_discord.assert_not_called()
        self.assertFalse(res.success)
        self.assertFalse(res.complete)
        self.assertTrue(pub.quota_exhausted)

        # Kolejne wywołania w tym samym przebiegu są natychmiast przerywane bez pobierania i bez zapytań D1
        calls_before = len(dedup.calls)
        with patch("publisher.download_file_within_limit") as mock_dl:
            res2 = pub.send_media("ch-1", "", ["https://i.redd.it/x.jpg"], "p1")
            mock_dl.assert_not_called()
        self.assertFalse(res2.success)
        self.assertEqual(len(dedup.calls), calls_before)

        # Również błąd HTTP 500 HTML z Cloudflare nie może robić fail-open na Discorda
        dedup_500 = FakeDedupClient(
            claim_res={"ok": False, "error": "bad_json", "http_status": 500, "text": "<!DOCTYPE html>"}
        )
        pub_500 = Publisher(PostedHistory(), dedup=dedup_500)
        with patch("publisher.post_to_discord") as mock_discord_500:
            res_500 = pub_500.publish_files(
                "ch-1", "", [("b.jpg", b"img", "image/jpeg")], ["sha256:item-500"]
            )
            mock_discord_500.assert_not_called()
        self.assertFalse(res_500.success)
        self.assertFalse(res_500.complete)


class TestCleanupFiltering(unittest.TestCase):
    def test_discord_cdn_urls_are_not_recorded_as_source_urls(self) -> None:
        msg = {
            "id": "1",
            "content": "https://www.redgifs.com/watch/CoolTiger",
            "attachments": [
                {
                    "url": "https://cdn.discordapp.com/attachments/111/222/file.jpg",
                    "filename": "file.jpg",
                    "content_type": "image/jpeg",
                }
            ],
        }
        with patch("cleanup_channels.download_file_within_limit", return_value=(b"not-an-img", "image/jpeg")):
            fps = cleanup_channels.fingerprint_message(msg)
        exact = exact_media_keys(fps)
        self.assertTrue(any(k.startswith("sha256:") for k in exact))
        self.assertIn("redgifs:cooltiger", exact)
        self.assertFalse(any("discordapp" in k for k in exact))

    def test_partial_gallery_is_never_deleted_when_one_photo_is_unique(self) -> None:
        seen_exact = {"sha256:old-photo"}
        seen_perc = PerceptualIndex()
        partial_gallery = cleanup_channels.MessageScan(
            message_id="100",
            published_at_ms=1700000000000,
            discord_nonce=None,
            items=[
                cleanup_channels.AttachmentScan(exact_keys=["sha256:old-photo"]),
                cleanup_channels.AttachmentScan(
                    exact_keys=["sha256:brand-new-photo"], perceptual_keys=[f"dhash:{H1}"]
                ),
            ],
            extra_link_keys=[],
            unreadable_attachments=0,
            seed_status="complete",
        )
        msg_dup, evaluated = cleanup_channels.evaluate_message_duplication(
            partial_gallery, seen_exact, seen_perc
        )
        self.assertFalse(msg_dup, "Galeria z choć jednym unikalnym zdjęciem nie może być usunięta")
        self.assertEqual([is_dup for _it, is_dup in evaluated], [True, False])

        # Gdy wszystkie zdjęcia w galerii są już znane -> wiadomość jest duplikatem
        full_dup_gallery = cleanup_channels.MessageScan(
            message_id="101",
            published_at_ms=1700000001000,
            discord_nonce=None,
            items=[
                cleanup_channels.AttachmentScan(exact_keys=["sha256:old-photo"]),
                cleanup_channels.AttachmentScan(exact_keys=["sha256:old-photo"]),
            ],
            extra_link_keys=[],
            unreadable_attachments=0,
            seed_status="complete",
        )
        msg_dup2, _ = cleanup_channels.evaluate_message_duplication(
            full_dup_gallery, seen_exact, seen_perc
        )
        self.assertTrue(msg_dup2)

    def test_exact_only_preserves_visual_near_dups_and_blocks_perceptual_drift_in_seed(self) -> None:
        seen_exact = {"sha256:orig"}
        seen_perc = PerceptualIndex([f"dhash:{H1}"])
        near = "f" * 31 + "e" + "0" * 32  # 1 bit różnicy od H1
        scan = cleanup_channels.MessageScan(
            message_id="202",
            published_at_ms=1700000002000,
            discord_nonce=cleanup_channels.extract_discord_nonce("<@&1>\n-# op:abcdef0123456789"),
            items=[
                cleanup_channels.AttachmentScan(
                    exact_keys=["sha256:different-bytes"],
                    perceptual_keys=[f"dhash:{near}"],
                )
            ],
            extra_link_keys=[],
            unreadable_attachments=0,
            seed_status="complete",
        )
        self.assertEqual(scan.discord_nonce, "abcdef0123456789")

        msg_dup_exact, evaluated = cleanup_channels.evaluate_message_duplication(
            scan, seen_exact, seen_perc, exact_only=True
        )
        self.assertFalse(msg_dup_exact, "--exact-only nie może kasować dopasowań wyłącznie wizualnych")
        # Ale w seedzie D1 ten element ma canonical=False (chroni przed łańcuchem A≈B≈C!)
        entry = cleanup_channels._build_d1_seed_entry(
            "ch-1", scan, evaluated, include_publication=True
        )
        self.assertIsNotNone(entry)
        assert entry is not None
        self.assertFalse(entry["media_items"][0]["canonical"])
        self.assertEqual(entry["media_items"][0]["perceptual"], [])


class TestRedGifsTags(unittest.TestCase):
    def test_fetch_niche_dispatches_tag_search_and_niche(self) -> None:
        from sources_redgifs import RedGifsClient

        client = RedGifsClient()
        calls: list[tuple[str, dict | None]] = []

        def fake_api_get(path: str, params: dict | None = None):
            calls.append((path, params))
            return {"gifs": [{"id": "ClipOne"}], "pages": 5}

        client.api_get = fake_api_get  # type: ignore[method-assign]
        gifs_tag, pages_tag = client.fetch_niche("tag:blacked", order="hot", page=1)
        self.assertEqual(pages_tag, 5)
        self.assertEqual(len(gifs_tag or []), 1)
        self.assertEqual(calls[-1][0], "gifs/search")
        self.assertEqual(
            calls[-1][1],
            {"tags": "blacked", "order": "top7", "count": 40, "page": 1, "type": "g"},
        )

        client.fetch_niche("tag:blacked", order="top", page=2)
        self.assertEqual(calls[-1][1]["order"], "top28")

        client.fetch_niche("femboys", order="hot", page=1)
        self.assertEqual(calls[-1][0], "niches/femboys/gifs")

        client.fetch_niche("user:itsaubreyts", order="hot", page=1)
        self.assertEqual(calls[-1][0], "users/itsaubreyts/search")
        self.assertEqual(
            calls[-1][1],
            {"order": "new", "count": 40, "page": 1, "type": "g"},
        )
        client.fetch_niche("user:itsaubreyts", order="top", page=2)
        self.assertEqual(calls[-1][1]["order"], "top")


class TestRedditPause(unittest.TestCase):
    def test_is_reddit_paused_from_remote_state_and_env_override(self) -> None:
        st = StateStore(api_url="https://example.workers.dev", secret="sec")
        st._remote_cache = {"reddit_paused": True}
        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop("REDDIT_PAUSED", None)
            self.assertTrue(st.is_reddit_paused())
            os.environ["REDDIT_PAUSED"] = "false"
            self.assertFalse(st.is_reddit_paused())
            os.environ["REDDIT_PAUSED"] = "1"
            st._remote_cache = {"reddit_paused": False}
            self.assertTrue(st.is_reddit_paused())
        os.environ.pop("REDDIT_PAUSED", None)


if __name__ == "__main__":
    unittest.main()
