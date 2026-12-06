"""Testy jednostkowe bez D1 — hash payloadu i klasyfikacja błędów Discord."""

from __future__ import annotations

import unittest

from dedup_client import classify_discord_error, keys_from_fingerprint_list, request_hash_for_claim


class TestDedupClient(unittest.TestCase):
    def test_keys_from_fingerprint_list(self):
        keys = keys_from_fingerprint_list(
            ["sha256:abc", "url:i.redd.it/x.jpg", "redgifs:Foo", "dhash:dead"]
        )
        types = {k["type"] for k in keys}
        self.assertEqual(types, {"sha256", "url", "redgifs"})
        red = next(k for k in keys if k["type"] == "redgifs")
        self.assertEqual(red["value"], "foo")
        self.assertEqual(red["key_strength"], "strong")
        url = next(k for k in keys if k["type"] == "url")
        self.assertEqual(url["key_strength"], "weak")

    def test_request_hash_stable(self):
        keys = [
            {"type": "sha256", "value": "aa", "key_strength": "strong", "algo": ""},
            {"type": "url", "value": "host/path", "key_strength": "weak", "algo": ""},
        ]
        a = request_hash_for_claim(keys, "123", None)
        b = request_hash_for_claim(list(reversed(keys)), "123", None)
        self.assertEqual(a, b)
        c = request_hash_for_claim(keys, "999", None)
        self.assertNotEqual(a, c)

    def test_classify_discord_error(self):
        self.assertEqual(classify_discord_error(400, after_send=True), "hard_fail")
        self.assertEqual(classify_discord_error(403, after_send=False), "hard_fail")
        self.assertEqual(classify_discord_error(429, after_send=True), "retry")
        self.assertEqual(classify_discord_error(500, after_send=True), "ambiguous")
        self.assertEqual(classify_discord_error(None, after_send=True), "ambiguous")


if __name__ == "__main__":
    unittest.main()
