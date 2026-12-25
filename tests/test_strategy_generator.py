import unittest

from src.agents.llm_strategy_generator import StrategyGenerator


class StrategyGeneratorBacktestTests(unittest.TestCase):
    def test_missing_backtester_cannot_mark_proposal_successful(self):
        generator = StrategyGenerator.__new__(StrategyGenerator)
        generator.backtester = None

        result = generator._backtest_strategy({"name": "unverified"})

        self.assertFalse(result["available"])
        self.assertFalse(generator._evaluate_strategy(result))

    def test_adapter_cannot_override_an_unavailable_backtest(self):
        class UnavailableBacktester:
            @staticmethod
            def backtest_strategy(_strategy):
                return {"available": False, "reason": "No historical data"}

        generator = StrategyGenerator.__new__(StrategyGenerator)
        generator.backtester = UnavailableBacktester()

        result = generator._backtest_strategy({"name": "unverified"})

        self.assertFalse(result["available"])
        self.assertFalse(generator._evaluate_strategy(result))


if __name__ == "__main__":
    unittest.main()
