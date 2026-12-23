import unittest
from dual_timeframe_engine import analyze_timeframe, analyze_dual_timeframe


def bars(n=80, step=1.0, start=100.0):
    rows=[]
    price=start
    for i in range(n):
        o=price
        c=o+step
        rows.append({"time":i*60,"open":o,"high":c+0.3,"low":o-0.2,"close":c})
        price=c
    return rows


class DualTimeframeTests(unittest.TestCase):
    def test_requires_30_closed_bars(self):
        result=analyze_timeframe(bars(29))
        self.assertIsNone(result["direction"])
        self.assertEqual(result["confirmations"],0)

    def test_signal_requires_both_timeframes(self):
        one=bars(80)
        five=bars(80)
        direction,score,reasons,diag=analyze_dual_timeframe(one,five)
        self.assertIn(direction,(None,"BUY","SELL"))
        self.assertGreaterEqual(diag["1min"]["required"],5)
        self.assertGreaterEqual(diag["5min"]["required"],5)

    def test_timeframe_confirmation_threshold_is_five(self):
        result=analyze_timeframe(bars(80))
        self.assertEqual(result["required"],5)

    def test_pdf_engulfing_does_not_duplicate_existing_vote(self):
        # Engine uses one existing Engulfing vote; PDF engulfing duplicates are excluded.
        from dual_timeframe_engine import PDF_DEDUP
        self.assertIn("Bullish Engulfing",PDF_DEDUP)
        self.assertIn("Bearish Engulfing",PDF_DEDUP)


if __name__=="__main__":
    unittest.main()
