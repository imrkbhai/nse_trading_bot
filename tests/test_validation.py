import unittest

from performance.validation import (analyze, bootstrap_expectancy, drawdown_episodes, monte_carlo, tail_risk,
                                    walk_forward)


class ValidationTests(unittest.TestCase):
    def test_small_sample_is_flagged_insufficient(self):
        result = analyze([1.0, -1.0, 2.0])
        self.assertEqual(result["verdict"]["level"], "insufficient")

    def test_clear_edge_is_promising_and_clear_loser_is_negative(self):
        winners = [2.0, -1.0, 2.0, 3.0] * 15
        self.assertEqual(analyze(winners)["verdict"]["level"], "promising")
        losers = [-1.0, -1.0, 0.5, -2.0] * 15
        self.assertEqual(analyze(losers)["verdict"]["level"], "negative")

    def test_coin_flip_is_unproven(self):
        self.assertEqual(analyze([1.0, -1.0] * 20)["verdict"]["level"], "unproven")

    def test_bootstrap_and_monte_carlo_are_deterministic(self):
        rs = [1.5, -1.0, 0.5, -1.0, 2.0, -1.0] * 6
        self.assertEqual(bootstrap_expectancy(rs), bootstrap_expectancy(rs))
        self.assertEqual(monte_carlo(rs), monte_carlo(rs))

    def test_monte_carlo_of_all_losses_always_loses(self):
        mc = monte_carlo([-1.0] * 12, runs=200)
        self.assertEqual((mc["prob_loss"], mc["final_r_median"], mc["max_dd_median"]), (100.0, -12.0, 12.0))

    def test_tail_risk_and_walk_forward(self):
        rs = [-3.0] + [1.0] * 19
        self.assertEqual(tail_risk(rs)["worst_r"], 3.0)
        folds = walk_forward(rs, folds=4)
        self.assertEqual([f["trades"] for f in folds], [5, 5, 5, 5])
        self.assertEqual(walk_forward([1.0] * 5), [])

    def test_drawdown_episodes_track_depth_and_recovery(self):
        eps = drawdown_episodes([1, -1, -1, 3, -2, -1])
        self.assertEqual(eps[0]["depth_r"], 3.0)
        self.assertFalse(eps[0]["recovered"])               # the final slide is still open
        recovered = [e for e in eps if e["recovered"]][0]
        self.assertEqual((recovered["depth_r"], recovered["trades_down"], recovered["trades_to_recover"]), (2.0, 2, 1))


if __name__ == "__main__":
    unittest.main()
