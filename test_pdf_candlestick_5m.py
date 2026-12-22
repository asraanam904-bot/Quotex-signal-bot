import unittest

from pdf_candlestick_5m import detect_patterns


def candle(open_, high, low, close):
    return {"open": open_, "high": high, "low": low, "close": close}


def downtrend_context():
    bars = []
    for i in range(25):
        close = 110.0 - i * 0.5
        bars.append(candle(close + 0.2, close + 0.5, close - 0.2, close))
    return bars


def uptrend_context():
    bars = []
    for i in range(25):
        close = 90.0 + i * 0.5
        bars.append(candle(close - 0.2, close + 0.2, close - 0.5, close))
    return bars


class ThreeInsidePatternTests(unittest.TestCase):
    def test_three_inside_up_requires_bullish_third_candle_confirmation(self):
        bars = downtrend_context()
        bars.extend([
            candle(100.0, 100.2, 97.8, 98.0),
            candle(98.5, 99.6, 98.3, 99.5),
            candle(99.5, 100.8, 99.3, 100.5),
        ])
        names = {p["pattern"] for p in detect_patterns(bars)}
        self.assertIn("Three Inside Up", names)

    def test_three_inside_down_requires_bearish_third_candle_confirmation(self):
        bars = uptrend_context()
        bars.extend([
            candle(100.0, 102.2, 99.8, 102.0),
            candle(101.5, 101.7, 100.4, 100.5),
            candle(100.5, 100.7, 99.2, 99.5),
        ])
        names = {p["pattern"] for p in detect_patterns(bars)}
        self.assertIn("Three Inside Down", names)


if __name__ == "__main__":
    unittest.main()
