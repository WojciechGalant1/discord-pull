"""Indeks perceptual z D1: kursor rowid, cache przyrostowy, fallback na stary Worker."""

from __future__ import annotations

import os
import tempfile
import unittest

import dedup_client
from media_dedup import perceptual_keys_known


class FakeClient:
    def __init__(self, dhash_rows, frame_rows, rowid=True):
        self.dhash_rows = dhash_rows
        self.frame_rows = frame_rows
        self.rowid = rowid
        self.calls = 0

    def _page(self, rows, after_id, since, ts_field):
        self.calls += 1
        if self.rowid and after_id is not None:
            out = [r for r in rows if r["rid"] > after_id][:2]
            return {"ok": True, "rows": out, "cursor": "rowid"}
        out = [r for r in rows if r[ts_field] > since][:2]
        return {"ok": True, "rows": out}

    def list_perceptual(self, *, after_id=None, since=0, limit=10000):
        return self._page(self.dhash_rows, after_id, since, "updated_at")

    def list_vhash_frames(self, *, after_id=None, since=0, limit=20000):
        return self._page(self.frame_rows, after_id, since, "created_at")


H1 = "f" * 32 + "0" * 32  # 256-bit hex
H2 = "0" * 32 + "f" * 32
H3 = "ab" * 32


def rows():
    d = [
        {"rid": 1, "media_id": "m1", "value": H1, "updated_at": 10},
        {"rid": 2, "media_id": "m2", "value": H2, "updated_at": 20},
        {"rid": 3, "media_id": "m3", "value": H3, "updated_at": 30},
    ]
    f = [
        {"rid": 1, "media_id": "v1", "frame_idx": 0, "hash": H1, "created_at": 1},
        {"rid": 2, "media_id": "v1", "frame_idx": 1, "hash": H2, "created_at": 1},
        {"rid": 3, "media_id": "v1", "frame_idx": 2, "hash": H3, "created_at": 2},
    ]
    return d, f


class TestPerceptualIndex(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        os.environ["DEDUP_CACHE_DIR"] = self.tmp.name
        self._orig_limits = (dedup_client._PERC_PAGE_LIMIT, dedup_client._VHASH_PAGE_LIMIT)
        dedup_client._PERC_PAGE_LIMIT = 2
        dedup_client._VHASH_PAGE_LIMIT = 2

    def tearDown(self):
        dedup_client._PERC_PAGE_LIMIT, dedup_client._VHASH_PAGE_LIMIT = self._orig_limits
        self.tmp.cleanup()
        os.environ.pop("DEDUP_CACHE_DIR", None)

    def test_loads_all_and_matches(self):
        d, f = rows()
        keys = dedup_client.load_perceptual_index(FakeClient(d, f))
        self.assertIn(f"dhash:{H1}", keys)
        self.assertIn(f"vhash:{H1}.{H2}.{H3}", keys)
        # Re-upload: te same klatki w innej kolejności → duplikat
        self.assertTrue(perceptual_keys_known([f"vhash:{H3}.{H1}"], keys))
        self.assertTrue(perceptual_keys_known([f"dhash:{H2}"], keys))

    def test_incremental_cache(self):
        d, f = rows()
        dedup_client.load_perceptual_index(FakeClient(d, f))
        d.append({"rid": 4, "media_id": "m4", "value": "cd" * 32, "updated_at": 40})
        c = FakeClient(d, f)
        keys = dedup_client.load_perceptual_index(c)
        self.assertIn("dhash:" + "cd" * 32, keys)
        self.assertIn(f"dhash:{H1}", keys)  # z cache
        self.assertLessEqual(c.calls, 4)  # tylko przyrost

    def test_old_worker_fallback(self):
        d, f = rows()
        keys = dedup_client.load_perceptual_index(FakeClient(d, f, rowid=False))
        self.assertEqual(len([k for k in keys if k.startswith("dhash:")]), 3)
        self.assertIn(f"vhash:{H1}.{H2}.{H3}", keys)


if __name__ == "__main__":
    unittest.main()
