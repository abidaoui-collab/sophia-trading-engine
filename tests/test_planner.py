import unittest

from app.engine import Config
from app.planner import Draft, H4, preview, swings


class PlannerMath(unittest.TestCase):
    def calc(self, side="LONG", stop=96, band=108, mode="band", rr=2, target=None):
        d = Draft(
            side=side, entry=100, stop=stop, mode=mode, desired_rr=rr, target=target
        )
        return preview(d, Config(), 1000, band)

    def test_gross_net_and_fee_aware_quantity(self):
        for side, stop, band, sign in [("LONG", 96, 108, 1), ("SHORT", 104, 92, -1)]:
            r = self.calc(side, stop, band)
            q = r["quantity"]
            f = 0.0005
            self.assertLessEqual(q * 100, 1000)
            self.assertLessEqual(r["risk_usd"], 40)
            self.assertAlmostEqual(r["risk_usd"], q * (4 + f * (100 + stop)))
            self.assertAlmostEqual(r["risk_pct"], r["risk_usd"] / 10)
            self.assertAlmostEqual(r["reward_usd"], q * (8 - f * (100 + band)))
            self.assertEqual(r["gross_rr"], 2)
            self.assertLess(r["net_rr"], 2)
            self.assertAlmostEqual(r["net_rr"], r["reward_usd"] / r["risk_usd"])
            self.assertAlmostEqual(
                r["beyond_bb_pct"], 100 * sign * (r["desired_target"] - band) / band
            )
            rr = self.calc(side, stop, band, "ratio")
            self.assertAlmostEqual(rr["net_rr"], 2)
            self.assertAlmostEqual(rr["target"], r["desired_target"])
        self.assertEqual(self.calc(stop=99.9)["quantity"], 10)
        self.assertEqual(self.calc(band=150)["beyond_bb_pct"], 0)
        self.assertEqual(self.calc(mode="price", target=107)["target"], 107)

    def test_unreachable_short_ratio_and_invalid_orientation(self):
        r = self.calc("SHORT", 104, 92, rr=100)
        self.assertIsNone(r["desired_target"])
        self.assertIsNone(r["beyond_bb_pct"])
        for kw in [
            dict(stop=100),
            dict(stop=101),
            dict(mode="price", target=99),
            dict(side="SHORT", stop=104, band=92, mode="ratio", rr=100),
        ]:
            with self.assertRaises(ValueError):
                self.calc(**kw)


class ConfirmedLevels(unittest.TestCase):
    def bars(self, n):
        return [dict(open_ts=i * H4, high=10, low=5) for i in range(n)]

    def test_four_hour_pivot_not_published_until_second_right_close(self):
        c = self.bars(9)
        c[3].update(high=15, low=1)
        self.assertFalse(swings(c, 6 * H4 - 1))
        r = swings(c, 6 * H4)
        self.assertEqual({s["kind"] for s in r}, {"support", "resistance"})
        self.assertTrue(
            all(s["confirmed"] == 6 * H4 and s["pivot"] == 3 * H4 for s in r)
        )
        self.assertEqual(r, swings(c[:6], 6 * H4))
        c[4]["high"] = 15
        self.assertEqual(len(swings(c, 6 * H4)), 1)

    def test_daily_requires_contiguous_complete_utc_days(self):
        c = self.bars(36)
        c[15].update(high=30, low=2)
        daily = lambda bars, t: [s for s in swings(bars, t) if s["frame"] == "1D"]
        self.assertFalse(daily(c, 30 * H4 - 1))
        self.assertEqual(len(daily(c, 30 * H4)), 2)
        self.assertTrue(all(s["confirmed"] == 5 * 86400 for s in daily(c, 30 * H4)))
        self.assertFalse(daily(c[:25] + c[26:], 36 * H4))
        self.assertFalse(daily(c[1:], 36 * H4))
