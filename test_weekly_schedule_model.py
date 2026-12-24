import unittest
from unittest.mock import patch
import feed_scheduling_cp_des_model as case
from weekly_schedule_model import solve_weekly_with_carryover, choose_weekly_schedule, _worker_time_proves_infeasible


class WeeklyScheduleTests(unittest.TestCase):
    def test_parallel_bagging_is_not_mistaken_for_serial_work(self):
        mix = {'Starter': 5, 'Grower': 10, 'Layer': 15, 'Breeder': 10}
        self.assertFalse(_worker_time_proves_infeasible(mix, 14, 0))

    def test_single_worker_stage_still_has_serial_time_bound(self):
        with patch.object(case, 'LOADING_WORKERS', 3), \
             patch.object(case, 'TRANSFER_WORKERS', 3), \
             patch.object(case, 'BAGGING_WORKERS', 3), \
             patch.object(case, 'STANDARD_WORK_MINS', 100):
            self.assertTrue(_worker_time_proves_infeasible({'Layer': 25}, 5, 0))

    def test_manual_work_bound_does_not_overstate_infeasibility(self):
        mix = {'Starter': 5, 'Grower': 10, 'Layer': 15, 'Breeder': 10}
        # The aggregate bound alone cannot prove infeasibility: operations
        # requiring two workers may overlap when four workers are available.
        self.assertFalse(_worker_time_proves_infeasible(mix, 4, 0))
        self.assertFalse(_worker_time_proves_infeasible(mix, 5, 0))
        # Sixty permitted minutes on each of Monday–Thursday changes the bound;
        # this does not itself prove the overtime schedule is feasible.
        self.assertFalse(_worker_time_proves_infeasible(mix, 4, 60))

    def allocation(self, **day_quantities):
        return {d: {'Layer': day_quantities.get(d, 0)} for d in case.DAY_NAMES}

    def run_with(self, targets, **kwargs):
        with patch.object(case, 'distribute_mix_to_days', return_value=targets), \
             patch.object(case, 'PRODUCTS', ['Layer']), \
             patch.object(case, 'GRINDERS', 1), patch.object(case, 'MIXERS', 1), \
             patch.object(case, 'GRINDER_ELIGIBILITY', {'Layer': (1,)}), \
             patch.object(case, 'MIXER_ELIGIBILITY', {'Layer': (1,)}), \
             patch.object(case, 'STD_GEN_GRIND', 1), patch.object(case, 'STD_GEN_MIX', 1), \
             patch.object(case, 'CLEANOUT_TRANSITIONS', {}), \
             patch.object(case, 'STANDARD_WORK_MINS', 75):
            return choose_weekly_schedule({'Layer':sum(t['Layer'] for t in targets.values())},
                                          time_limit=10, **kwargs)

    def test_normal_week_finishes_with_carryover_without_overtime(self):
        result = self.run_with(self.allocation(Thursday=1), overtime_limit_minutes=60)
        self.assertEqual(result.status, 'NORMAL_HOURS_SCHEDULE_FOUND')
        self.assertEqual(result.overtime_limit_minutes, 0)
        self.assertGreaterEqual(result.schedule[0]['transfer_start'], 4*1440+case.PREPARATION_MINS)

    def test_only_after_normal_infeasible_may_early_week_overtime_help(self):
        result = self.run_with(self.allocation(Thursday=2), overtime_limit_minutes=60)
        self.assertEqual(result.status, 'OVERTIME_SCHEDULE_FOUND')
        self.assertEqual(result.normal_status, 'INFEASIBLE')
        self.assertTrue(any(b['bag_end'] > 3*1440+case.PREPARATION_MINS+75 for b in result.schedule))
        self.assertTrue(all(b['bag_end'] <= 4*1440+case.PREPARATION_MINS+75 for b in result.schedule))

    def test_friday_overtime_can_finish_after_normal_closing(self):
        result = self.run_with(self.allocation(Friday=1), overtime_limit_minutes=60)
        self.assertEqual(result.status, 'OVERTIME_SCHEDULE_FOUND')
        self.assertGreater(result.schedule[0]['bag_end'], 4*1440+case.PREPARATION_MINS+75)

    def test_overtime_objective_proves_minimum_for_a_single_friday_batch(self):
        targets = self.allocation(Friday=1)
        with patch.object(case, 'distribute_mix_to_days', return_value=targets), \
             patch.object(case, 'PRODUCTS', ['Layer']), \
             patch.object(case, 'GRINDERS', 1), patch.object(case, 'MIXERS', 1), \
             patch.object(case, 'GRINDER_ELIGIBILITY', {'Layer': (1,)}), \
             patch.object(case, 'MIXER_ELIGIBILITY', {'Layer': (1,)}), \
             patch.object(case, 'STD_GEN_GRIND', 1), patch.object(case, 'STD_GEN_MIX', 1), \
             patch.object(case, 'CLEANOUT_TRANSITIONS', {}), \
             patch.object(case, 'STANDARD_WORK_MINS', 75):
            result = solve_weekly_with_carryover({'Layer': 1}, daily_overtime_minutes=60,
                                                  time_limit=10, minimise_overtime=True)
            expected = (case.LOADING_MINS + case.PROCESS_TIMES['Layer']['grind'] +
                        case.TRANSFER_DOSING_MINS + case.PROCESS_TIMES['Layer']['mix'] + case.BAGGING_MINS - 75)
            actual = result.schedule[0]['bag_end'] - (4*1440 + case.PREPARATION_MINS + 75)
            self.assertEqual(result.status, 'OPTIMAL')
            self.assertEqual(actual, expected)

    def test_overtime_objective_handles_overlapping_batches(self):
        targets = self.allocation(Friday=2)
        with patch.object(case, 'distribute_mix_to_days', return_value=targets), \
             patch.object(case, 'PRODUCTS', ['Layer']), \
             patch.object(case, 'GRINDERS', 1), patch.object(case, 'MIXERS', 1), \
             patch.object(case, 'GRINDER_ELIGIBILITY', {'Layer': (1,)}), \
             patch.object(case, 'MIXER_ELIGIBILITY', {'Layer': (1,)}), \
             patch.object(case, 'STD_GEN_GRIND', 1), patch.object(case, 'STD_GEN_MIX', 1), \
             patch.object(case, 'CLEANOUT_TRANSITIONS', {}), \
             patch.object(case, 'STANDARD_WORK_MINS', 75):
            result = solve_weekly_with_carryover({'Layer': 2}, workers=12, daily_overtime_minutes=100,
                                                  time_limit=10, minimise_overtime=True)
            grind = case.LOADING_MINS + case.PROCESS_TIMES['Layer']['grind']
            mix = case.TRANSFER_DOSING_MINS + case.PROCESS_TIMES['Layer']['mix']
            expected = grind + max(grind, mix) + mix + case.BAGGING_MINS - 75
            actual = max(row['bag_end'] for row in result.schedule) - (4*1440 + case.PREPARATION_MINS + 75)
            self.assertEqual(result.status, 'OPTIMAL')
            self.assertEqual(actual, expected)

    def test_overtime_objective_accounts_for_required_cleaning(self):
        targets = {day: {'Layer': int(day == 'Friday'), 'Breeder': int(day == 'Friday')}
                   for day in case.DAY_NAMES}
        with patch.object(case, 'distribute_mix_to_days', return_value=targets), \
             patch.object(case, 'PRODUCTS', ['Layer', 'Breeder']), \
             patch.object(case, 'GRINDERS', 1), patch.object(case, 'MIXERS', 1), \
             patch.object(case, 'GRINDER_ELIGIBILITY', {'Layer': (1,), 'Breeder': (1,)}), \
             patch.object(case, 'MIXER_ELIGIBILITY', {'Layer': (1,), 'Breeder': (1,)}), \
             patch.object(case, 'STD_GEN_GRIND', 1), patch.object(case, 'STD_GEN_MIX', 1), \
             patch.object(case, 'CLEANOUT_TRANSITIONS', {('Layer','Breeder'): 8, ('Breeder','Layer'): 8}), \
             patch.object(case, 'STANDARD_WORK_MINS', 75):
            result = solve_weekly_with_carryover({'Layer': 1, 'Breeder': 1}, workers=12,
                                                  daily_overtime_minutes=120, time_limit=10,
                                                  minimise_overtime=True)
            grind = case.LOADING_MINS + case.PROCESS_TIMES['Layer']['grind']
            mix = case.TRANSFER_DOSING_MINS + case.PROCESS_TIMES['Layer']['mix']
            expected = grind + max(grind, mix + 8) + mix + case.BAGGING_MINS - 75
            latest = max([row['bag_end'] for row in result.schedule] + [end for _, end in result.cleaning_intervals])
            self.assertEqual(result.status, 'OPTIMAL')
            self.assertTrue(result.cleaning_intervals)
            self.assertEqual(latest - (4*1440 + case.PREPARATION_MINS + 75), expected)


if __name__ == '__main__':
    unittest.main()
