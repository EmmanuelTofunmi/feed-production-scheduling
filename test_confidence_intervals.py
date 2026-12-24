import unittest
from confidence_intervals import mean_ci95, wilson_ci95, mean_ci, wilson_ci


class ConfidenceTests(unittest.TestCase):
    def test_higher_confidence_produces_wider_intervals(self):
        data = list(range(50))
        mean_widths = [mean_ci(data, level)[1] - mean_ci(data, level)[0] for level in (90, 95, 99)]
        risk_widths = [wilson_ci(1, 50, level)[1] - wilson_ci(1, 50, level)[0] for level in (90, 95, 99)]
        self.assertLess(mean_widths[0], mean_widths[1]); self.assertLess(mean_widths[1], mean_widths[2])
        self.assertLess(risk_widths[0], risk_widths[1]); self.assertLess(risk_widths[1], risk_widths[2])

    def test_unsupported_confidence_rejected(self):
        with self.assertRaises(ValueError): mean_ci([1, 2], 92)
        with self.assertRaises(ValueError): wilson_ci(1, 50, 92)

    def test_constant_values_produce_zero_width_interval(self):
        self.assertEqual(mean_ci95([10.0] * 50), (10.0, 10.0))

    def test_single_replication_has_no_mean_interval(self):
        self.assertIsNone(mean_ci95([10.0]))

    def test_zero_late_runs_does_not_imply_zero_upper_bound(self):
        lower, upper = wilson_ci95(0, 50)
        self.assertAlmostEqual(lower, 0, places=12)
        self.assertGreater(upper, 0.07)
        self.assertLess(upper, 0.072)

    def test_one_late_run_is_within_its_wilson_interval(self):
        lower, upper = wilson_ci95(1, 50)
        self.assertLess(lower, 0.02)
        self.assertGreater(upper, 0.02)

    def test_invalid_counts_rejected(self):
        with self.assertRaises(ValueError): wilson_ci95(2, 1)


if __name__ == '__main__':
    unittest.main()
