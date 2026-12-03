"""No network, production secrets, database connection or trading functions used."""

import json
import os
import secrets
import time
import unittest
from unittest.mock import MagicMock, patch

from fastapi.testclient import TestClient
from app import main, um_diagnostic as diag


class Diagnostics(unittest.TestCase):
    def test_restricted_no_fallback(self):
        ws = MagicMock()
        http = MagicMock(side_effect=[(451, None), (451, None)])
        r = diag.capture(http, ws)
        self.assertEqual(
            r,
            dict(
                klines_http=451,
                premium_index_http=451,
                state="http_451",
                ws="not_attempted",
            ),
        )
        self.assertEqual(
            [x.args[0] for x in http.call_args_list], [diag.KLINES, diag.MARK]
        )
        ws.assert_not_called()
        with patch.object(diag, "run_once", return_value="http_451") as probe:
            diag.worker()
            probe.assert_called_once_with()

    def test_unusable_history_never_opens_ws(self):
        ws = MagicMock()
        r = diag.capture(MagicMock(side_effect=[(200, []), (200, {})]), ws)
        self.assertEqual(r["state"], "unverified")
        ws.assert_not_called()

    def test_all_three_fresh_lanes(self):
        n = int(time.time() * 1000)
        start = n // diag.H4 * diag.H4
        rows = []
        for i in range(500):
            t = start - (500 - i) * diag.H4
            rows.append([t, 11, 12, 9, 10, 0, t + diag.H4 - 1])
        http = MagicMock(
            side_effect=[
                (200, rows),
                (200, dict(symbol="ETHUSDT", time=n, markPrice=11)),
            ]
        )
        ws = MagicMock()

        def msg(lane, event, **kw):
            return json.dumps(
                dict(
                    stream="ethusdt@" + lane, data=dict(s="ETHUSDT", E=n, e=event, **kw)
                )
            )

        ws.return_value.__enter__.return_value.recv.side_effect = [
            msg("aggTrade", "aggTrade", T=n, p=10),
            msg("markPrice@1s", "markPriceUpdate", p=11),
            msg(
                "kline_4h",
                "kline",
                k=dict(
                    s="ETHUSDT",
                    i="4h",
                    t=start,
                    T=start + diag.H4 - 1,
                    o=11,
                    h=12,
                    l=9,
                    c=10,
                    x=False,
                ),
            ),
        ]
        result = diag.capture(http, ws)
        self.assertEqual(result["state"], "verified")
        self.assertEqual(result["exchange_mark"][1], 11)
        self.assertEqual(result["last_trade"][1], 10)
        self.assertEqual(ws.call_args.args, (diag.STREAM,))

    def test_private_result_only_never_triggers(self):
        token = secrets.token_hex(32)
        with (
            patch.dict(os.environ, SOPHIA_JOURNAL_API_TOKEN=token),
            patch.object(main, "PILOT", object()),
            patch.object(diag, "worker") as run,
        ):
            client = TestClient(main.app)  # deliberately no lifespan or pilot
            self.addCleanup(client.close)
            path = "/api/diagnostics/usdm"
            self.assertEqual(client.get(path).status_code, 401)
            r = client.get(path, headers={"Authorization": "Bearer " + token})
            self.assertEqual(r.status_code, 200)
            self.assertEqual(r.headers["cache-control"], "no-store")
            self.assertEqual(r.json(), diag.RESULT)
            self.assertEqual(client.post(path).status_code, 405)
            run.assert_not_called()
