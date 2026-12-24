"""Tests for agentkit.redact. All secrets here are fake, built at runtime so no file in the repo
contains a complete secret-shaped string."""

import os
import time
import unittest
from unittest import mock

from agentkit.redact import redact

AWS_ID = "AKIA" + "Q7XZ3KJ5M2N8P4R6"
GH = "ghp_" + "a1B2c3D4e5F6g7H8i9J0k1L2m3N4o5P6q7R8"
ANT = "sk-ant-" + "api03-" + "x" * 40
OPENAI = "sk-" + "proj-" + "Y" * 40
SLACK = "xox" + "b-1234567890-abcdefghijkl"
JWT = "eyJ" + "hbGciOiJIUzI1NiJ9" + ".eyJ" + "zdWIiOiIxMjM0In0" + "." + "s" * 30
PEM = "-----BEGIN RSA PRIVATE KEY-----\nMIIEpAIBAAKCAQEA" + "Z" * 64 + "\n-----END RSA PRIVATE KEY-----"


class RedactTests(unittest.TestCase):
    def assertGone(self, secret, text):
        out = redact(text)
        self.assertNotIn(secret, out)
        self.assertIn("[REDACTED", out)
        return out

    def test_token_shapes(self):
        for name, secret in [("aws", AWS_ID), ("github", GH), ("anthropic", ANT), ("openai", OPENAI),
                             ("slack", SLACK), ("jwt", JWT)]:
            with self.subTest(name):
                self.assertGone(secret, f"before {secret} after")

    def test_private_key_block(self):
        out = self.assertGone("MIIEpAIBAAKCAQEA", f"start\n{PEM}\nend")
        self.assertIn("start", out)
        self.assertIn("end", out)

    def test_truncated_private_key_block_redacted_to_end(self):
        cut = PEM[: PEM.index("-----END")]
        self.assertGone("MIIEpAIBAAKCAQEA", f"start\n{cut}")

    def test_key_value_pairs_keep_the_key(self):
        cases = [("password=hunter2pass", "password"), ("PASSWORD: hunter2pass", "PASSWORD"),
                 ('api_key = "hunter2pass"', "api_key"), ("client_secret='hunter2pass'", "client_secret"),
                 ("token=hunter2pass", "token"), ("AWS_SECRET_ACCESS_KEY=hunter2pass", "AWS_SECRET_ACCESS_KEY")]
        for text, key in cases:
            with self.subTest(text):
                out = self.assertGone("hunter2pass", text)
                self.assertTrue(out.startswith(key), out)

    def test_xml_credentials(self):
        text = "<server><username>me</username><password>hunter2pass</password>" \
               "<passphrase>other-secret</passphrase></server>"
        out = redact(text)
        self.assertNotIn("hunter2pass", out)
        self.assertNotIn("other-secret", out)
        self.assertIn("<username>me</username>", out)

    def test_bearer_and_url_credentials(self):
        self.assertGone("tok3nvalue123", "Authorization: Bearer tok3nvalue123")
        out = self.assertGone("s3cretpw", "fetching https://deploy:s3cretpw@repo.example.test/x")
        self.assertIn("repo.example.test", out)

    def test_env_values_redacted(self):
        value = "zq-" + "9" * 20
        with mock.patch.dict(os.environ, {"SOME_SERVICE_TOKEN": value}):
            self.assertGone(value, f"leaked {value} here")

    def test_short_env_values_ignored(self):
        with mock.patch.dict(os.environ, {"MY_KEY": "abc"}):
            self.assertEqual(redact("abc def"), "abc def")

    def test_extra_patterns(self):
        out = redact("id=ACME-123456 ok", extra=(r"ACME-\d{6}",))
        self.assertNotIn("ACME-123456", out)
        self.assertIn("ok", out)

    def test_plain_text_untouched_and_idempotent(self):
        text = "BUILD SUCCESS\nTests run: 11, Failures: 0\npasswordless login is fine"
        self.assertEqual(redact(text), text)
        once = redact(f"a {AWS_ID} b password=xyz123456")
        self.assertEqual(redact(once), once)

    def test_large_input_is_fast(self):
        text = ("x" * 1000 + "\n") * 5000 + "password=" + "=" * 100_000
        start = time.perf_counter()
        redact(text)
        self.assertLess(time.perf_counter() - start, 3.0)


if __name__ == "__main__":
    unittest.main()
