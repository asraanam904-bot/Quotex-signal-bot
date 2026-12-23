import unittest
from unittest.mock import patch
from dual_timeframe_engine import analyze_timeframe


def bars(n=80, step=1.0, start=100.0):
    rows=[]
    price=start
    for i in range(n):
        o=price
        c=o+step
        rows.append({"time":i*60,"open":o,"high":c+0.3,"low":o-0.2,"close":c})
        price=c
    return rows


class IndependentTimeframeTests(unittest.TestCase):
    def test_requires_30_closed_bars(self):
        result=analyze_timeframe(bars(29))
        self.assertIsNone(result["direction"])
        self.assertEqual(result["confirmations"],0)

    @patch("dual_timeframe_engine.detect_patterns", return_value=[])
    @patch("dual_timeframe_engine.analyze_five_concepts")
    def test_five_buy_votes_qualify_with_one_opposing_vote(self, mock_analyze, _patterns):
        keys=("support_resistance","ema_9_21","engulfing","pin_bar","fake_breakout",
              "trap_setup","momentum_3_candle","rsi_14","liquidity_sweep",
              "breakout_retest","five_candle_pattern")
        alignment={key:{"buy":i<6,"sell":i==6} for i,key in enumerate(keys)}
        mock_analyze.return_value=(None,None,None,{"strategy_alignment":alignment})
        with patch("dual_timeframe_engine._strong_sr_vote", return_value=None):
            result=analyze_timeframe(bars())
        self.assertEqual(result["direction"],"BUY")
        self.assertEqual(result["buy_confirmations"],5)
        self.assertEqual(result["sell_confirmations"],1)

    @patch("dual_timeframe_engine.detect_patterns", return_value=[])
    @patch("dual_timeframe_engine.analyze_five_concepts")
    def test_four_votes_do_not_qualify(self, mock_analyze, _patterns):
        keys=("support_resistance","ema_9_21","engulfing","pin_bar","fake_breakout",
              "trap_setup","momentum_3_candle","rsi_14","liquidity_sweep",
              "breakout_retest","five_candle_pattern")
        alignment={key:{"buy":i<5,"sell":False} for i,key in enumerate(keys)}
        mock_analyze.return_value=(None,None,None,{"strategy_alignment":alignment})
        with patch("dual_timeframe_engine._strong_sr_vote", return_value=None):
            result=analyze_timeframe(bars())
        self.assertIsNone(result["direction"])
        self.assertEqual(result["buy_confirmations"],4)

    @patch("dual_timeframe_engine.detect_patterns", return_value=[
        {"pattern":"Bullish Engulfing","direction":"BUY"}])
    @patch("dual_timeframe_engine.analyze_five_concepts")
    def test_pdf_engulfing_does_not_duplicate_existing_vote(self, mock_analyze, _patterns):
        mock_analyze.return_value=(None,None,None,{"strategy_alignment":{}})
        with patch("dual_timeframe_engine._strong_sr_vote", return_value=None):
            result=analyze_timeframe(bars())
        self.assertNotIn("pdf:Bullish Engulfing",result["votes"])

    @patch("dual_timeframe_engine.detect_patterns", return_value=[
        {"pattern":"Bearish Harami","direction":"SELL"},
        {"pattern":"Bearish Counterattack","direction":"SELL"}])
    @patch("dual_timeframe_engine.analyze_five_concepts")
    def test_overlapping_pdf_patterns_count_as_one_confirmation(self, mock_analyze, _patterns):
        mock_analyze.return_value=(None,None,None,{"strategy_alignment":{}})
        with patch("dual_timeframe_engine._strong_sr_vote", return_value=None):
            result=analyze_timeframe(bars())
        self.assertEqual(result["sell_confirmations"],1)
        self.assertEqual(result["votes"]["pdf:pattern_cluster"],"SELL")
        self.assertEqual(len(result["pdf_patterns"]),2)

    @patch("dual_timeframe_engine.detect_patterns", return_value=[
        {"pattern":"Hammer","direction":"BUY"},
        {"pattern":"Evening Star","direction":"SELL"}])
    @patch("dual_timeframe_engine.analyze_five_concepts")
    def test_conflicting_pdf_patterns_add_no_confirmation(self, mock_analyze, _patterns):
        mock_analyze.return_value=(None,None,None,{"strategy_alignment":{}})
        with patch("dual_timeframe_engine._strong_sr_vote", return_value=None):
            result=analyze_timeframe(bars())
        self.assertEqual(result["buy_confirmations"],0)
        self.assertEqual(result["sell_confirmations"],0)
        self.assertNotIn("pdf:pattern_cluster",result["votes"])


if __name__=="__main__":
    unittest.main()
