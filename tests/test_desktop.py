import json
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch
from urllib.error import HTTPError
from tests.test_futures import archive
from windows import desk, market


class LocalBook(unittest.TestCase):
    @unittest.skipUnless(shutil.which("pwsh"), "PowerShell not installed")
    def test_launcher_flow(self):
        subprocess.run(
            [
                "pwsh",
                "-NoProfile",
                "-NonInteractive",
                "-File",
                str(Path(__file__).with_name("desktop_script.ps1")),
            ],
            check=True,
            timeout=20,
        )

    def test_local_lock_identity_and_login_survive_restart(self):
        import os

        with tempfile.TemporaryDirectory() as d, patch.dict(os.environ, {}):
            root = Path(d)
            with desk.exclusive(root):
                desk.initialize(root)
                key = (root / "operator.key").read_bytes()
                with self.assertRaises(RuntimeError), desk.exclusive(root):
                    pass
            with desk.exclusive(root):
                desk.initialize(root)
                self.assertEqual((root / "operator.key").read_bytes(), key)
                self.assertNotEqual((root / "viewer.key").read_bytes(), key)

    def test_foreign_ledger_never_adopted(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            (root / desk.DB).touch()
            with self.assertRaises(RuntimeError):
                desk.initialize(root)
            self.assertFalse((root / "operator.key").exists())

    def test_preflight_three_lanes_and_event_ages(self):
        rows = archive()
        now = rows[-1][0] / 1000 + 1800
        start = rows[-1][0]
        t = int(now * 1000)
        rest = MagicMock(
            side_effect=[rows, {"symbol": "ETHUSDT", "time": t, "markPrice": "2302"}]
        )
        ws = MagicMock()

        def msg(lane, e, age, **kw):
            return json.dumps(
                dict(
                    stream="ethusdt@" + lane,
                    data=dict(s="ETHUSDT", E=t - age * 1000, e=e, **kw),
                )
            )

        ws.return_value.__enter__.return_value.recv.side_effect = [
            msg("aggTrade", "aggTrade", 1, T=t - 1000, a=1, p=2301),
            msg("markPrice@1s", "markPriceUpdate", 2, p=2302),
            msg(
                "kline_4h",
                "kline",
                1,
                k=dict(
                    s="ETHUSDT",
                    i="4h",
                    t=start,
                    T=start + 14400000 - 1,
                    o=2300,
                    h=2310,
                    l=2299,
                    c=2301,
                    x=False,
                ),
            ),
        ]
        r = market.check(rest, ws, lambda: now)
        self.assertEqual(r["closed_bars"], 500)
        self.assertEqual(
            r["age_seconds"], {"aggTrade": 1, "markPriceUpdate": 2, "kline": 1}
        )
        self.assertNotEqual(r["ws_mark"], r["trade"])
        ws.assert_called_once_with(market.futures.STREAM)

    def test_preflight_restriction_stale_mark_and_missing_stream(self):
        ws = MagicMock()
        rows = archive()
        t = rows[-1][0] + 60000
        now = lambda: t / 1000
        with self.assertRaises(HTTPError):
            market.check(
                MagicMock(side_effect=HTTPError("url", 451, "restricted", {}, None)),
                ws,
                now,
            )
        with self.assertRaisesRegex(ValueError, "stale REST mark"):
            market.check(
                MagicMock(
                    side_effect=[
                        rows,
                        dict(symbol="ETHUSDT", time=t - 16000, markPrice=1),
                    ]
                ),
                ws,
                now,
            )
        ws.assert_not_called()
        with self.assertRaisesRegex(ValueError, "Timed out"):
            market.check(
                MagicMock(
                    side_effect=[rows, dict(symbol="ETHUSDT", time=t, markPrice=1)]
                ),
                ws,
                now,
                seconds=0,
            )
