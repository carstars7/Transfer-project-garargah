"""CLI integration tests for independent destination preflight checks."""

from __future__ import annotations

import unittest
from types import SimpleNamespace
from unittest import mock

from eitaa2bale import __main__ as cli
from eitaa2bale.bale import BaleError
from eitaa2bale.config import ChannelPair, Settings
from eitaa2bale.rubika import RubikaError


class CliPreflightTests(unittest.TestCase):
    def _run_with_preflight(self, bale_error=None, rubika_error=None):
        settings = Settings(
            channels=[ChannelPair("source", "@bale", "rubika-chat")],
            bale_token="bale-token",
            rubika_token="rubika-token",
            state_path="unused-state.json",
        )
        stats = {
            "sent": 0, "rubika_sent": 0, "rubika_failed": 0,
            "edited": 0, "deleted": 0, "skipped": 0, "failed": 0,
        }
        fake_syncer = SimpleNamespace(
            eitaa=SimpleNamespace(close=mock.Mock()),
            run=mock.Mock(return_value=stats),
        )
        bale_get_me = (
            mock.patch.object(cli.BaleClient, "get_me", side_effect=bale_error)
            if bale_error else mock.patch.object(
                cli.BaleClient, "get_me", return_value={"username": "bale_bot"}
            )
        )
        rubika_get_me = (
            mock.patch.object(cli.RubikaClient, "get_me", side_effect=rubika_error)
            if rubika_error else mock.patch.object(
                cli.RubikaClient, "get_me", return_value={"username": "rubika_bot"}
            )
        )
        with mock.patch.object(cli, "load_settings", return_value=settings), \
                mock.patch.object(cli.State, "load", return_value=object()), \
                mock.patch.object(cli, "Syncer", return_value=fake_syncer), \
                bale_get_me, rubika_get_me:
            result = cli.main(["--config", "unused.json"])
        return result, fake_syncer

    def test_bale_preflight_failure_does_not_block_rubika_or_sync(self):
        result, syncer = self._run_with_preflight(bale_error=BaleError("Bale unavailable"))
        self.assertEqual(result, 0)
        syncer.run.assert_called_once_with()

    def test_rubika_preflight_failure_does_not_block_bale_or_sync(self):
        result, syncer = self._run_with_preflight(rubika_error=RubikaError("Rubika unavailable"))
        self.assertEqual(result, 0)
        syncer.run.assert_called_once_with()


if __name__ == "__main__":
    unittest.main()
