"""Offline tests for the token store:
  .venv/bin/python -m unittest discover -s tests

Mostly one bug's worth. The SDK keeps an access token's expiry in memory
only, so a process that loads a token from disk thinks an hour-old one
is still good, sends it, is told 401, and runs a full browser
authorization -- while a perfectly valid refresh token sits unused.
Storing the expiry and handing it back to the provider is what makes an
unattended fetch possible at all, so it is worth a test that fails
loudly if either half is lost.
"""
import json
import os
import sys
import tempfile
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from mcp.shared.auth import OAuthToken  # noqa: E402

from src import auth  # noqa: E402


def token(expires_in=3600, refresh="r-1"):
    return OAuthToken(access_token="a-1", token_type="Bearer",
                      expires_in=expires_in, refresh_token=refresh, scope="portfolio:read")


class Base(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.path = Path(self.dir.name) / "oauth.json"
        self.storage = auth.FileTokenStorage(self.path)

    def tearDown(self):
        self.dir.cleanup()


class StorageTests(Base):
    async def test_tokens_survive_a_restart(self):
        await self.storage.set_tokens(token())
        self.assertEqual((await auth.FileTokenStorage(self.path).get_tokens()).refresh_token, "r-1")

    async def test_the_expiry_is_recorded_as_a_wall_clock_time(self):
        before = time.time()
        await self.storage.set_tokens(token(expires_in=3600))
        expiry = self.storage.expires_at()
        self.assertIsNotNone(expiry)
        self.assertAlmostEqual(expiry - before, 3600, delta=5)

    async def test_a_rotated_refresh_token_replaces_the_one_it_used(self):
        """The server issues a new refresh token on every refresh and
        retires the old one at once, so the saved copy has to move with
        it or the next run is locked out."""
        await self.storage.set_tokens(token(refresh="r-1"))
        await self.storage.set_tokens(token(refresh="r-2"))
        self.assertEqual((await self.storage.get_tokens()).refresh_token, "r-2")

    async def test_the_client_registration_is_kept_alongside(self):
        await self.storage.set_tokens(token())
        data = json.loads(self.path.read_text())
        self.assertIn("tokens", data)
        self.assertIsNone(await self.storage.get_client_info())   # none saved yet, not a crash

    async def test_the_file_is_private(self):
        await self.storage.set_tokens(token())
        self.assertEqual(oct(os.stat(self.path).st_mode & 0o777), "0o600")

    async def test_a_corrupt_file_reads_as_no_session_rather_than_crashing(self):
        self.path.write_text("{ not json")
        self.assertIsNone(await self.storage.get_tokens())
        self.assertFalse(auth.have_token(self.path))

    def test_no_file_means_not_signed_in(self):
        self.assertFalse(auth.have_token(self.path))


class ProviderTests(Base):
    async def test_the_provider_is_told_when_the_saved_token_dies(self):
        await self.storage.set_tokens(token(expires_in=3600))
        client = auth.provider(interactive=False, storage=self.storage)
        self.assertAlmostEqual(client.context.token_expiry_time, self.storage.expires_at(), delta=1)

    async def test_an_expired_token_is_seen_as_expired_after_a_restart(self):
        """The whole point: without this the SDK reads a missing expiry
        as "no expiry" and never offers the refresh token."""
        await self.storage.set_tokens(token(expires_in=-10))
        client = auth.provider(interactive=False, storage=self.storage)
        client.context.current_tokens = await self.storage.get_tokens()
        self.assertFalse(client.context.is_token_valid())

    async def test_a_fresh_token_is_not_thrown_away(self):
        await self.storage.set_tokens(token(expires_in=3600))
        client = auth.provider(interactive=False, storage=self.storage)
        client.context.current_tokens = await self.storage.get_tokens()
        self.assertTrue(client.context.is_token_valid())

    def test_without_a_saved_expiry_nothing_is_claimed(self):
        client = auth.provider(interactive=False, storage=self.storage)
        self.assertIsNone(client.context.token_expiry_time)

    async def test_an_unattended_run_never_waits_on_a_browser(self):
        with self.assertRaises(Exception) as caught:
            await auth._refuse_browser("https://example.invalid/authorize")
        self.assertIn("indmoney-login", str(caught.exception))


if __name__ == "__main__":
    unittest.main()
