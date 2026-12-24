import unittest
from weekly_overtime_policy import WeeklyTrial, decide_weekly_policy


class WeeklyPolicyTests(unittest.TestCase):
    def test_normal_hours_found_never_calls_overtime(self):
        calls = []
        def solve(limit):
            calls.append(limit)
            return WeeklyTrial('FEASIBLE', ['schedule'])
        d = decide_weekly_policy(solve, 60)
        self.assertEqual((d.status, calls, d.overtime_limit_minutes), ('NORMAL_HOURS_SCHEDULE_FOUND', [0], 0))

    def test_proven_infeasible_then_overtime_found(self):
        calls = []
        def solve(limit):
            calls.append(limit)
            return WeeklyTrial('INFEASIBLE') if limit == 0 else WeeklyTrial('FEASIBLE', ['schedule'])
        d = decide_weekly_policy(solve, 60)
        self.assertEqual((d.status, calls), ('OVERTIME_SCHEDULE_FOUND', [0, 60]))

    def test_timeout_does_not_claim_infeasibility_and_tests_overtime(self):
        calls = []
        def solve(limit):
            calls.append(limit)
            return WeeklyTrial('UNKNOWN')
        d = decide_weekly_policy(solve, 60)
        self.assertEqual((d.status, calls), ('OVERTIME_UNRESOLVED', [0, 60]))

    def test_overtime_schedule_preserves_unknown_normal_status(self):
        result = decide_weekly_policy(lambda limit: WeeklyTrial('UNKNOWN') if not limit else WeeklyTrial('FEASIBLE', ['schedule']), 60)
        self.assertEqual(result.status, 'OVERTIME_SCHEDULE_FOUND_NORMAL_UNRESOLVED')
        self.assertEqual(result.normal_status, 'UNKNOWN')

    def test_no_overtime_setting_stops_after_proven_infeasibility(self):
        self.assertEqual(decide_weekly_policy(lambda _: WeeklyTrial('INFEASIBLE')).status,
                         'NORMAL_HOURS_INFEASIBLE_NO_OVERTIME')

    def test_overtime_limit_can_still_be_insufficient(self):
        self.assertEqual(decide_weekly_policy(lambda _: WeeklyTrial('INFEASIBLE'), 60).status,
                         'INFEASIBLE_WITH_LIMIT')

    def test_overtime_timeout_is_not_infeasibility(self):
        d = decide_weekly_policy(lambda n: WeeklyTrial('INFEASIBLE' if not n else 'UNKNOWN'), 60)
        self.assertEqual(d.status, 'OVERTIME_UNRESOLVED')

    def test_invalid_limit_and_missing_schedule_rejected(self):
        with self.assertRaises(ValueError): decide_weekly_policy(lambda _: WeeklyTrial('INFEASIBLE'), -1)
        with self.assertRaises(ValueError): decide_weekly_policy(lambda _: WeeklyTrial('FEASIBLE'), 60)


if __name__ == '__main__':
    unittest.main()
