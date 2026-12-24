"""Small real-solver checks across the weekly model, simulation and export."""
import tempfile
import unittest
from dataclasses import replace
from unittest.mock import patch
from pathlib import Path
import openpyxl
import feed_scheduling_dashboard as dashboard
import feed_scheduling_cp_des_model as model
from weekly_overtime_policy import WeeklyTrial


def short_shift_inputs(batch_count, overtime):
    product = dashboard.ProductDefinition('Layer', batch_count, 30, 40, '1', '1', (0, 0, 0, 100, 0))
    return dashboard.DashboardInputs(
        product_definitions=(product,), grinder_count=1, mixer_count=1,
        standard_grinding_limit=1, standard_mixing_limit=1,
        upgraded_grinding_limit=1, upgraded_mixing_limit=1,
        shift_end_time='10:45 AM', shift_minutes=105,
        overtime_limit_minutes=overtime, cleanout_rules={},
        simulation_replications=1, use_bearing_failure=False, solver_time_limit_seconds=10)


class WeeklyIntegrationTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        patcher = patch.object(dashboard, '_run_cache_path', return_value=Path(folder.name) / 'runs.json')
        patcher.start()
        self.addCleanup(patcher.stop)

    def tearDown(self):
        dashboard.apply_inputs(dashboard.DashboardInputs())

    def test_daily_schedule_can_minimise_finish_with_normal_hours_bound(self):
        dashboard.apply_inputs(dashboard.DashboardInputs())
        result = model.solve_daily_schedule('Monday', {'Layer': 1}, makespan_limit=450,
                                            optimize_with_limit=True, time_limit=5)
        self.assertEqual(result['status'], 'OPTIMAL')
        self.assertEqual(result['makespan'], 106)

    def test_carryover_is_solved_simulated_and_exported_with_actual_weekdays(self):
        inputs = short_shift_inputs(1, 0)
        result = dashboard.run_analysis(inputs)
        self.assertEqual(result.validation_status, 'PASS')
        self.assertEqual(result.daily_makespans['Thursday'], 42)
        self.assertEqual(result.daily_makespans['Friday'], 68)
        self.assertEqual(result.simulation_summary['thursday_median_observed_finish_minutes'],
                         3 * 1440 + inputs.preparation_minutes + 42)
        self.assertEqual(result.simulation_summary['mean_projected_finish_minutes'], 4 * 1440 + 30 + 68)
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / 'results.xlsx'
            dashboard.export_workbook(path, result)
            workbook = openpyxl.load_workbook(path, read_only=True, data_only=True)
            sheet = workbook['Schedule']
            headings = [cell.value for cell in sheet[1]]
            values = [cell.value for cell in sheet[2]]
            self.assertIn('Friday', values[headings.index('transfer_clock_window')])
            workbook.close()

    def test_daily_typical_finish_tracks_delayed_operation_before_next_day_completion(self):
        inputs = short_shift_inputs(1, 0)
        inputs.use_material_delay = True
        inputs.material_delay_probability = 1.0
        inputs.material_delay_min_minutes = inputs.material_delay_max_minutes = 10
        inputs.mix_material_delay_probability = 0.0
        result = dashboard.run_analysis(inputs)
        baseline = 3 * 1440 + inputs.preparation_minutes + result.daily_makespans['Thursday']
        self.assertEqual(result.simulation_replications[0]['grinding_material_delays'], 1)
        self.assertEqual(result.simulation_summary['thursday_median_observed_finish_minutes'], baseline + 10)

    def test_complete_run_reused_only_for_identical_setup(self):
        inputs = short_shift_inputs(1, 0)
        inputs.simulation_replications = 2
        first = dashboard.run_analysis(inputs)
        second = dashboard.run_analysis(inputs)
        self.assertFalse(first.cache_used)
        self.assertTrue(second.cache_used)
        self.assertEqual(first.simulation_replications, second.simulation_replications)
        inputs.confidence_level = 90
        third = dashboard.run_analysis(inputs)
        self.assertFalse(third.cache_used)

    def test_entered_overtime_is_used_after_normal_infeasibility(self):
        result = dashboard.run_analysis(short_shift_inputs(2, 60))
        self.assertEqual(result.validation_status, 'PASS')
        self.assertEqual(result.simulation_summary['weekly_decision'], 'OVERTIME_SCHEDULE_FOUND')
        self.assertEqual(result.simulation_summary['overtime_allowance_used_minutes'], 60)
        self.assertGreater(result.planned_overtime_minutes, 0)
        self.assertEqual(result.simulation_summary['mean_projected_finish_minutes'], 4 * 1440 + 30 + 68)

    def test_friday_overtime_keeps_normal_cutoff_as_separate_measure(self):
        inputs = short_shift_inputs(1, 60)
        inputs.product_definitions = (replace(inputs.product_definitions[0], weekday_percentages=(0, 0, 0, 0, 100)),)
        result = dashboard.run_analysis(inputs)
        self.assertEqual(result.validation_status, 'PASS')
        self.assertGreater(result.daily_makespans['Friday'], 75)
        self.assertEqual(result.simulation_summary['mean_completed_by_cutoff'], 0)
        self.assertEqual(result.simulation_summary['mean_projected_finish_minutes'],
                         4 * 1440 + 30 + result.daily_makespans['Friday'])

    def test_workforce_reuses_valid_existing_overtime_plan_when_optimizer_times_out(self):
        inputs = short_shift_inputs(2, 60)
        plan = dashboard.run_analysis(inputs)
        self.assertGreater(plan.planned_overtime_minutes, 0)
        with patch.object(dashboard, 'solve_weekly_with_carryover', return_value=WeeklyTrial('UNKNOWN')):
            first = dashboard.run_workforce_sensitivity(inputs, 12, 12)
            with_plan = dashboard.run_workforce_sensitivity(inputs, 12, 12, existing_results={'current': plan})
        self.assertEqual(first[0]['solver_status'], 'UNKNOWN')
        self.assertEqual(with_plan[0]['solver_status'], 'FEASIBLE')
        self.assertTrue(with_plan[0]['reused_existing_plan'])
        self.assertEqual(with_plan[0]['optimisation_status'], 'UNKNOWN')
        self.assertGreater(with_plan[0]['total_overtime_minutes'], 0)
        self.assertFalse(with_plan[0]['overtime_optimal'])

    def test_workforce_does_not_reuse_plan_after_input_change(self):
        inputs = short_shift_inputs(2, 60)
        plan = dashboard.run_analysis(inputs)
        changed = replace(inputs, shift_end_time='10:46 AM', shift_minutes=106)
        with patch.object(dashboard, 'solve_weekly_with_carryover', return_value=WeeklyTrial('UNKNOWN')):
            rows = dashboard.run_workforce_sensitivity(changed, 12, 12, existing_results={'current': plan})
        self.assertEqual(rows[0]['solver_status'], 'UNKNOWN')
        self.assertFalse(rows[0]['reused_existing_plan'])

    def test_workforce_can_reuse_plan_after_solver_limit_changes(self):
        inputs = short_shift_inputs(2, 60)
        plan = dashboard.run_analysis(inputs)
        changed = replace(inputs, solver_time_limit_seconds=inputs.solver_time_limit_seconds + 1)
        with patch.object(dashboard, 'solve_weekly_with_carryover', return_value=WeeklyTrial('UNKNOWN')):
            rows = dashboard.run_workforce_sensitivity(changed, 12, 12, existing_results={'current': plan})
        self.assertEqual(rows[0]['solver_status'], 'FEASIBLE')
        self.assertTrue(rows[0]['reused_existing_plan'])

    def test_workforce_rejects_infeasibility_conflicting_with_valid_plan(self):
        inputs = short_shift_inputs(2, 60)
        plan = dashboard.run_analysis(inputs)
        with patch.object(dashboard, '_capacity_bounds_exceeded', return_value=False), \
             patch.object(dashboard, 'solve_weekly_with_carryover', return_value=WeeklyTrial('INFEASIBLE')):
            with self.assertRaisesRegex(RuntimeError, 'despite an independently validated existing schedule'):
                dashboard.run_workforce_sensitivity(inputs, 12, 12, existing_results={'current': plan})


if __name__ == '__main__':
    unittest.main()
