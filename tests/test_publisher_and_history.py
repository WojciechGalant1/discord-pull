"""Testy jednostkowe po refaktoryzacji: PerceptualIndex, PostedHistory, Publisher (egzekwowanie lease) i cleanup."""

from __future__ import annotations

import unittest
from unittest.mock import patch

import cleanup_channels
from dedup_client import perceptual_payload
from media_dedup import PerceptualIndex, exact_media_keys
from publisher import Publisher
from state_store import PostedHistory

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


if __name__ == "__main__":
    unittest.main()
