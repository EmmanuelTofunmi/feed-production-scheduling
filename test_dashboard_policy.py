"""Checks that dashboard summary and workbook preserve no-overtime semantics."""
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch, MagicMock
from types import SimpleNamespace

import openpyxl
import feed_scheduling_dashboard as dashboard
import feed_scheduling_cp_des_model as model
from weekly_overtime_policy import WeeklyDecision, WeeklyTrial


class DashboardPolicyTests(unittest.TestCase):
    def setUp(self):
        self.cache_directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.cache_directory.cleanup)
        patcher = patch.object(dashboard, '_run_cache_path', return_value=Path(self.cache_directory.name) / 'runs.json')
        patcher.start()
        self.addCleanup(patcher.stop)
        capacity_patcher = patch.object(dashboard, '_capacity_cache_path', return_value=Path(self.cache_directory.name) / 'capacity.json')
        self.capacity_patcher = capacity_patcher
        capacity_patcher.start()
        self.addCleanup(capacity_patcher.stop)

    def test_packaged_app_stores_user_data_in_local_appdata(self):
        self.capacity_patcher.stop()
        try:
            with tempfile.TemporaryDirectory() as folder, \
                 patch.object(dashboard.sys, 'frozen', True, create=True), \
                 patch.dict(dashboard.os.environ, {'LOCALAPPDATA': folder}):
                self.assertEqual(dashboard._data_directory(), Path(folder) / 'FeedSchedulingPrototype')
                self.assertEqual(dashboard._capacity_cache_path().parent, dashboard._data_directory())
        finally:
            self.capacity_patcher.start()

    def test_main_run_does_not_start_capacity_search_when_not_selected(self):
        holder = SimpleNamespace(log=MagicMock(), root=SimpleNamespace(after=MagicMock()),
                                 _complete_run=MagicMock(), _run_failed=MagicMock())
        with patch.object(dashboard, 'run_analysis', return_value=object()) as analysis, \
             patch.object(dashboard, 'run_capacity_comparison') as capacity:
            dashboard.FeedSchedulingDashboard._run_worker(
                holder, dashboard.DashboardInputs(), 'current', False, False, 4, 14, True)
        analysis.assert_called_once()
        capacity.assert_not_called()
        holder.root.after.assert_called_once()

    def test_main_run_starts_capacity_search_when_selected(self):
        holder = SimpleNamespace(log=MagicMock(), root=SimpleNamespace(after=MagicMock()),
                                 _complete_run=MagicMock(), _run_failed=MagicMock())
        with patch.object(dashboard, 'run_analysis', return_value=object()), \
             patch.object(dashboard, 'run_capacity_comparison', return_value=[]) as capacity:
            dashboard.FeedSchedulingDashboard._run_worker(
                holder, dashboard.DashboardInputs(), 'current', True, False, 4, 14, True)
        capacity.assert_called_once()

    def test_focus_clear_does_not_fail_on_listbox_selection_signature(self):
        class Widget:
            def __init__(self, children=()): self.children = children; self.cleared = False
            def winfo_children(self): return self.children
            def selection_clear(self): self.cleared = True
            def focus_set(self): self.focused = True
        class Listbox(Widget):
            def selection_clear(self, first): pass
        entry = Widget()
        root = Widget([Listbox(), entry])
        class FakeTk: TclError = RuntimeError
        class Holder: pass
        holder = Holder(); holder.root = root; holder.tk = FakeTk()
        dashboard.FeedSchedulingDashboard._clear_input_focus(holder)
        self.assertTrue(entry.cleared)
        self.assertTrue(root.focused)

    def test_built_in_test_cases_are_valid_and_clearly_configured(self):
        cases = dashboard.FeedSchedulingDashboard._report_setup_payloads()
        self.assertEqual(len(cases), 9)
        self.assertEqual(len({case['name'] for case in cases}), len(cases))
        for case in cases:
            raw = dict(case['inputs'])
            raw['product_definitions'] = tuple(dashboard.ProductDefinition(**item) for item in raw['product_definitions'])
            dashboard.DashboardInputs(**raw).validate()
        self.assertTrue(cases[5]['auto_workforce'])
        self.assertTrue(cases[6]['auto_capacity'])
        self.assertEqual(cases[7]['inputs']['overtime_limit_minutes'], 60)
        self.assertEqual(cases[7]['inputs']['shift_minutes'], 105)
        self.assertTrue(all(case['inputs']['overtime_limit_minutes'] == 0 for case in cases if case is not cases[7]))
    def test_average_of_friday_and_monday_uses_working_time(self):
        inputs = dashboard.DashboardInputs()
        friday_finish = 4 * 1440 + 390
        monday_finish = 7 * 1440 + 120
        active = [dashboard._operating_minutes_at(t, inputs) for t in (friday_finish, monday_finish)]
        equivalent = dashboard._calendar_at_operating_minutes(sum(active) / 2, inputs)
        self.assertNotIn('Saturday', model.format_sim_time(equivalent))
        self.assertNotIn('Sunday', model.format_sim_time(equivalent))
        self.assertAlmostEqual(dashboard._operating_minutes_at(equivalent, inputs), sum(active) / 2)

    def test_post_friday_working_time_excludes_weekend(self):
        inputs = dashboard.DashboardInputs()
        friday_close = 4 * 1440 + 480
        monday_finish = 7 * 1440 + 90
        self.assertEqual(dashboard._operating_minutes_at(monday_finish, inputs) -
                         dashboard._operating_minutes_at(friday_close, inputs), 60)

    def test_no_overtime_sensitivity_shows_staffing_instead_of_line_graph(self):
        class FakeCanvas:
            def __init__(self): self.labels = []; self.lines = 0
            def delete(self, *args): pass
            def update_idletasks(self): pass
            def winfo_width(self): return 1000
            def winfo_height(self): return 240
            def create_text(self, *args, **kwargs): self.labels.append(kwargs.get('text', ''))
            def create_line(self, *args, **kwargs): self.lines += 1
            def create_rectangle(self, *args, **kwargs): pass
        class Holder: pass
        holder = Holder(); holder.sensitivity_chart = FakeCanvas()
        rows = [
            {'configuration': 'Standard', 'workers': 4, 'solver_status': 'INFEASIBLE', 'total_overtime_minutes': '', 'overtime_allowance_minutes': 0},
            {'configuration': 'Standard', 'workers': 5, 'solver_status': 'FEASIBLE', 'total_overtime_minutes': 0, 'overtime_allowance_minutes': 0},
        ]
        dashboard.FeedSchedulingDashboard._draw_sensitivity_chart(holder, rows)
        self.assertIn('5 workers', holder.sensitivity_chart.labels)
        self.assertTrue(any('Lowest feasible level in the tested range' in value for value in holder.sensitivity_chart.labels))
        self.assertEqual(holder.sensitivity_chart.lines, 0)
        holder.sensitivity_chart.labels.clear()
        rows[0]['solver_status'] = 'UNKNOWN'
        dashboard.FeedSchedulingDashboard._draw_sensitivity_chart(holder, rows)
        self.assertTrue(any('lower levels are unresolved' in value for value in holder.sensitivity_chart.labels))
        self.assertFalse(any('Lowest feasible level in the tested range' in value for value in holder.sensitivity_chart.labels))
        holder.sensitivity_chart.labels.clear()
        rows[0]['overtime_allowance_minutes'] = rows[1]['overtime_allowance_minutes'] = 60
        rows[1]['total_overtime_minutes'] = 35
        dashboard.FeedSchedulingDashboard._draw_sensitivity_chart(holder, rows)
        self.assertIn('5 workers', holder.sensitivity_chart.labels)
        self.assertTrue(any('35 min' in value for value in holder.sensitivity_chart.labels))
        self.assertEqual(holder.sensitivity_chart.lines, 0)
        holder.sensitivity_chart.labels.clear()
        rows.append({'configuration': 'Standard', 'workers': 6, 'solver_status': 'OPTIMAL',
                     'total_overtime_minutes': 10, 'overtime_allowance_minutes': 60, 'overtime_optimal': True})
        dashboard.FeedSchedulingDashboard._draw_sensitivity_chart(holder, rows)
        self.assertIn('6 workers', holder.sensitivity_chart.labels)
        self.assertTrue(any('10 min' in value for value in holder.sensitivity_chart.labels))
        self.assertEqual(holder.sensitivity_chart.lines, 0)

    def test_cutoff_probability_comes_from_incomplete_count(self):
        inputs = dashboard.DashboardInputs(simulation_replications=1)
        daily = {day: 100 for day in model.DAY_NAMES}
        base = 4 * 1440 + model.PREPARATION_MINS
        schedule = [{'id': 'Layer_1', 'type': 'Layer', 'release_day': 4,
                     'load_start': base, 'load_end': base + 15, 'grind_start': base + 15,
                     'grind_end': base + 45, 'transfer_start': base + 45, 'transfer_end': base + 55,
                     'mix_start': base + 55, 'mix_end': base + 95, 'bag_start': base + 95,
                     'bag_end': base + 118, 'grinder': 2, 'mixer': 3}]
        decision = WeeklyDecision('NORMAL_HOURS_SCHEDULE_FOUND', 'FEASIBLE', None, 0, schedule)
        metrics = {'stoppage_count': 0, 'completion_times_by_scheduled_day': {d: [] for d in model.DAY_NAMES}}
        cutoff = (model.FRIDAY_CUTOFF_MINUTES, 63, 1, 0, metrics)
        # Deliberately different projected value: the cutoff count is authoritative.
        projection = (model.FRIDAY_CUTOFF_MINUTES - 20, 64, 0, 0, metrics)
        with patch.object(dashboard, 'choose_weekly_schedule', return_value=decision), \
             patch.object(dashboard, 'validate_week', return_value=[]), \
             patch.object(model, 'schedule_utilization', return_value={'grinding': 10}), \
             patch.object(model, 'run_simulation', side_effect=[cutoff, projection]):
            result = dashboard.run_analysis(inputs)
        self.assertEqual(result.simulation_summary['probability_extra_time_percent'], 100)
        self.assertIn('no overtime', result.simulation_summary['operating_policy'])
        self.assertIn('elapsed_calendar_hours_after_friday_cutoff', result.simulation_replications[0])
        self.assertNotIn('extra_time_hours', result.simulation_replications[0])

    def test_monday_completion_is_identified_as_next_week(self):
        self.assertIn('Monday (next week)', model.format_sim_time(7 * 1440 + model.PREPARATION_MINS))

    def test_overtime_input_validation_allows_arbitrary_nonnegative_minutes(self):
        dashboard.DashboardInputs(overtime_limit_minutes=37).validate()
        with self.assertRaises(ValueError):
            dashboard.DashboardInputs(overtime_limit_minutes=-1).validate()

    def test_entered_overtime_reaches_weekly_decision(self):
        inputs = dashboard.DashboardInputs(overtime_limit_minutes=37, simulation_replications=1)
        decision = WeeklyDecision('NORMAL_HOURS_UNRESOLVED', 'UNKNOWN', None, 0, None)
        with patch.object(dashboard, 'choose_weekly_schedule', return_value=decision) as solver:
            with self.assertRaisesRegex(RuntimeError, 'does not prove infeasibility'):
                dashboard.run_analysis(inputs)
        self.assertEqual(solver.call_args.kwargs['overtime_limit_minutes'], 37)

    def test_proven_infeasible_normal_hours_is_not_called_unresolved(self):
        decision = WeeklyDecision('NORMAL_HOURS_INFEASIBLE_NO_OVERTIME', 'INFEASIBLE', None, 0)
        with patch.object(dashboard, 'choose_weekly_schedule', return_value=decision):
            with self.assertRaisesRegex(RuntimeError, 'proved.*cannot finish'):
                dashboard.run_analysis(dashboard.DashboardInputs())

    def test_proven_infeasible_overtime_does_not_claim_minimum_needed(self):
        decision = WeeklyDecision('INFEASIBLE_WITH_LIMIT', 'INFEASIBLE', 'INFEASIBLE', 60)
        with patch.object(dashboard, 'choose_weekly_schedule', return_value=decision):
            with self.assertRaisesRegex(RuntimeError, 'does not determine how much additional overtime'):
                dashboard.run_analysis(dashboard.DashboardInputs(overtime_limit_minutes=60))

    def test_unresolved_overtime_message_names_allowance_without_claiming_failure(self):
        decision = WeeklyDecision('OVERTIME_UNRESOLVED', 'UNKNOWN', 'UNKNOWN', 60)
        with patch.object(dashboard, 'choose_weekly_schedule', return_value=decision):
            with self.assertRaisesRegex(RuntimeError, '60 minutes of overtime per day.*does not prove infeasibility'):
                dashboard.run_analysis(dashboard.DashboardInputs(overtime_limit_minutes=60))

    def test_capacity_search_does_not_treat_unknown_as_infeasible(self):
        inputs = dashboard.DashboardInputs()
        def solve(mix, **_kwargs):
            n = sum(mix.values())
            if n == 66: return WeeklyDecision('NORMAL_HOURS_INFEASIBLE_NO_OVERTIME', 'INFEASIBLE', None, 0)
            if n == 65: return WeeklyDecision('NORMAL_HOURS_UNRESOLVED', 'UNKNOWN', None, 0)
            return WeeklyDecision('NORMAL_HOURS_SCHEDULE_FOUND', 'FEASIBLE', None, 0,
                                  [{'grind_end': 75, 'bag_end': 148}])
        with patch.object(dashboard, 'choose_weekly_schedule', side_effect=solve):
            result = dashboard.run_capacity_explorer(inputs)
        self.assertEqual(result['maximum_tested_batches'], 64)
        self.assertEqual(result['unresolved_larger_workloads'], [65])
        self.assertIn('unresolved', result['status'])

    def test_release_day_bound_rejects_excess_friday_work(self):
        dashboard.apply_inputs(dashboard.DashboardInputs())
        allocation = {day: {'Layer': 0} for day in model.DAY_NAMES}
        allocation['Friday']['Layer'] = 23
        with patch.object(model, 'distribute_mix_to_days', return_value=allocation):
            self.assertTrue(dashboard._capacity_bounds_exceeded({'Layer': 23}, False, 14))
            allocation['Friday']['Layer'] = 1
            self.assertFalse(dashboard._capacity_bounds_exceeded({'Layer': 1}, False, 14))

    def test_capacity_steps_label_larger_untested_workloads(self):
        inputs = dashboard.DashboardInputs()
        def solve(mix, **_kwargs):
            if sum(mix.values()) == 45:
                return WeeklyDecision('NORMAL_HOURS_INFEASIBLE_NO_OVERTIME', 'INFEASIBLE', None, 0)
            return WeeklyDecision('NORMAL_HOURS_SCHEDULE_FOUND', 'FEASIBLE', None, 0,
                                  [{'grind_end': 75, 'bag_end': 148}])
        with patch.object(dashboard, 'choose_weekly_schedule', side_effect=solve), \
             patch.object(dashboard, '_capacity_bounds_exceeded', return_value=False):
            result = dashboard.run_capacity_explorer(inputs)
        self.assertEqual(result['maximum_tested_batches'], 44)
        self.assertIn('did not check all larger workloads', result['status'])

    def test_capacity_search_steps_up_then_refines_first_interval(self):
        inputs = dashboard.DashboardInputs()
        calls = []
        def solve(mix, **_kwargs):
            n = sum(mix.values()); calls.append(n)
            if n > 56: return WeeklyDecision('NORMAL_HOURS_INFEASIBLE_NO_OVERTIME', 'INFEASIBLE', None, 0)
            return WeeklyDecision('NORMAL_HOURS_SCHEDULE_FOUND', 'FEASIBLE', None, 0,
                                  [{'grind_end': 75, 'bag_end': 148}])
        with patch.object(dashboard, 'choose_weekly_schedule', side_effect=solve), \
             patch.object(dashboard, '_capacity_bounds_exceeded', return_value=False):
            result = dashboard.run_capacity_explorer(inputs)
        self.assertEqual(calls, [40, 45, 50, 55, 60, 59, 58, 57, 56])
        self.assertEqual(result['maximum_tested_batches'], 56)
        self.assertIn('local search', result['status'])

    def test_capacity_search_can_go_above_old_150_limit(self):
        inputs = dashboard.DashboardInputs(product_definitions=tuple(
            replace(product, batches=count)
            for product, count in zip(dashboard.DEFAULT_PRODUCT_DEFINITIONS, (20, 40, 60, 40))))
        calls = []
        def solve(mix, **_kwargs):
            n = sum(mix.values()); calls.append(n)
            if n > 165: return WeeklyDecision('NORMAL_HOURS_INFEASIBLE_NO_OVERTIME', 'INFEASIBLE', None, 0)
            return WeeklyDecision('NORMAL_HOURS_SCHEDULE_FOUND', 'FEASIBLE', None, 0,
                                  [{'grind_end': 75, 'bag_end': 148}])
        with patch.object(dashboard, 'choose_weekly_schedule', side_effect=solve), \
             patch.object(dashboard, '_capacity_bounds_exceeded', return_value=False):
            result = dashboard.run_capacity_explorer(inputs)
        self.assertEqual(calls, [160, 165, 170, 169, 168, 167, 166])
        self.assertEqual(result['maximum_tested_batches'], 165)

    def test_resource_bound_eventually_rules_out_very_large_workload(self):
        inputs = dashboard.DashboardInputs()
        dashboard.apply_inputs(inputs)
        mix = model.scaled_mix(inputs.mix(), 1000000)
        self.assertTrue(dashboard._capacity_bounds_exceeded(mix, False, inputs.workers))

    def test_capacity_search_steps_down_when_start_is_infeasible(self):
        inputs = dashboard.DashboardInputs()
        calls = []
        def solve(mix, **_kwargs):
            n = sum(mix.values()); calls.append(n)
            if n > 33: return WeeklyDecision('NORMAL_HOURS_INFEASIBLE_NO_OVERTIME', 'INFEASIBLE', None, 0)
            return WeeklyDecision('NORMAL_HOURS_SCHEDULE_FOUND', 'FEASIBLE', None, 0,
                                  [{'grind_end': 75, 'bag_end': 148}])
        with patch.object(dashboard, 'choose_weekly_schedule', side_effect=solve), \
             patch.object(dashboard, '_capacity_bounds_exceeded', return_value=False):
            result = dashboard.run_capacity_explorer(inputs)
        self.assertEqual(calls, [40, 35, 30, 34, 33])
        self.assertEqual(result['maximum_tested_batches'], 33)

    def test_capacity_unknown_boundary_remains_unresolved(self):
        inputs = dashboard.DashboardInputs()
        def solve(mix, **_kwargs):
            n = sum(mix.values())
            if n == 40: return WeeklyDecision('NORMAL_HOURS_UNRESOLVED', 'UNKNOWN', None, 0)
            if n > 36: return WeeklyDecision('NORMAL_HOURS_INFEASIBLE_NO_OVERTIME', 'INFEASIBLE', None, 0)
            return WeeklyDecision('NORMAL_HOURS_SCHEDULE_FOUND', 'FEASIBLE', None, 0,
                                  [{'grind_end': 75, 'bag_end': 148}])
        with patch.object(dashboard, 'choose_weekly_schedule', side_effect=solve), \
             patch.object(dashboard, '_capacity_bounds_exceeded', return_value=False):
            result = dashboard.run_capacity_explorer(inputs)
        self.assertEqual(result['maximum_tested_batches'], 36)
        self.assertEqual(result['unresolved_larger_workloads'], [40])
        self.assertIn('1 tested higher workloads unresolved', result['status'])

    def test_proposed_capacity_starts_from_present_result(self):
        with patch.object(dashboard, 'run_capacity_explorer',
                          side_effect=[{'maximum_tested_batches': 56}, {'maximum_tested_batches': 70}]) as explorer:
            dashboard.run_capacity_comparison(dashboard.DashboardInputs(), compare_both=True)
        self.assertIsNone(explorer.call_args_list[0].kwargs['start_from'])
        self.assertEqual(explorer.call_args_list[1].kwargs['start_from'], 56)

    def test_capacity_search_tests_proposed_seed_before_stepping_up(self):
        inputs = dashboard.DashboardInputs()
        calls = []
        def solve(mix, **_kwargs):
            n = sum(mix.values()); calls.append(n)
            if n > 56: return WeeklyDecision('NORMAL_HOURS_INFEASIBLE_NO_OVERTIME', 'INFEASIBLE', None, 0)
            return WeeklyDecision('NORMAL_HOURS_SCHEDULE_FOUND', 'FEASIBLE', None, 0,
                                  [{'grind_end': 75, 'bag_end': 148}])
        with patch.object(dashboard, 'choose_weekly_schedule', side_effect=solve), \
             patch.object(dashboard, '_capacity_bounds_exceeded', return_value=False):
            result = dashboard.run_capacity_explorer(inputs, upgraded=True, start_from=56)
        self.assertEqual(calls, [56, 61, 60, 59, 58, 57])
        self.assertEqual(result['maximum_tested_batches'], 56)

    def test_capacity_cache_respects_local_search_start(self):
        inputs = dashboard.DashboardInputs()
        feasible = WeeklyDecision('NORMAL_HOURS_SCHEDULE_FOUND', 'FEASIBLE', None, 0,
                                  [{'grind_end': 75, 'bag_end': 148}])
        infeasible = WeeklyDecision('NORMAL_HOURS_INFEASIBLE_NO_OVERTIME', 'INFEASIBLE', None, 0)
        with patch.object(dashboard, 'choose_weekly_schedule', side_effect=lambda mix, **kw: feasible if sum(mix.values()) <= 50 else infeasible) as solver, \
             patch.object(dashboard, '_capacity_bounds_exceeded', return_value=False):
            first = dashboard.run_capacity_explorer(inputs, start_from=40)
            first_calls = solver.call_count
            repeated = dashboard.run_capacity_explorer(inputs, start_from=40)
            self.assertTrue(repeated['cache_used'])
            self.assertEqual(solver.call_count, first_calls)
            different = dashboard.run_capacity_explorer(inputs, start_from=45)
        self.assertFalse(first['cache_used'])
        self.assertFalse(different['cache_used'])
        self.assertGreater(solver.call_count, first_calls)

    def test_no_feasible_local_result_does_not_rule_out_untested_workloads(self):
        inputs = dashboard.DashboardInputs()
        failed = WeeklyDecision('NORMAL_HOURS_INFEASIBLE_NO_OVERTIME', 'INFEASIBLE', None, 0)
        with patch.object(dashboard, 'choose_weekly_schedule', return_value=failed), \
             patch.object(dashboard, '_capacity_bounds_exceeded', return_value=False):
            result = dashboard.run_capacity_explorer(inputs)
        self.assertEqual(result['maximum_tested_batches'], '')
        self.assertIn('other workloads were not necessarily tested', result['status'])

    def test_complete_capacity_search_is_reused_only_for_matching_settings(self):
        inputs = dashboard.DashboardInputs()
        feasible = WeeklyDecision('NORMAL_HOURS_SCHEDULE_FOUND', 'FEASIBLE', None, 0,
                                  [{'grind_end': 75, 'bag_end': 148}])
        infeasible = WeeklyDecision('NORMAL_HOURS_INFEASIBLE_NO_OVERTIME', 'INFEASIBLE', None, 0)
        with tempfile.TemporaryDirectory() as folder, \
             patch.object(dashboard, '_capacity_cache_path', return_value=Path(folder) / 'cache.json'), \
             patch.object(dashboard, 'choose_weekly_schedule', side_effect=lambda mix, **kw: feasible if sum(mix.values()) <= 60 else infeasible) as solver:
            first = dashboard.run_capacity_explorer(inputs)
            initial_calls = solver.call_count
            second = dashboard.run_capacity_explorer(inputs)
            self.assertFalse(first['cache_used'])
            self.assertTrue(second['cache_used'])
            self.assertEqual(solver.call_count, initial_calls)
            inputs.workers = 13
            third = dashboard.run_capacity_explorer(inputs)
            self.assertFalse(third['cache_used'])
            self.assertGreater(solver.call_count, initial_calls)
            after_worker_change = solver.call_count
            inputs.solver_time_limit_seconds += 1
            fourth = dashboard.run_capacity_explorer(inputs)
            self.assertFalse(fourth['cache_used'])
            self.assertGreater(solver.call_count, after_worker_change)

    def test_workforce_results_reused_only_for_same_range(self):
        inputs = dashboard.DashboardInputs()
        feasible = WeeklyDecision('NORMAL_HOURS_SCHEDULE_FOUND', 'FEASIBLE', None, 0,
                                  [{'grind_end': 75, 'bag_end': 148}])
        with patch.object(dashboard, 'choose_weekly_schedule', return_value=feasible) as solver:
            first = dashboard.run_workforce_sensitivity(inputs, 5, 5)
            second = dashboard.run_workforce_sensitivity(inputs, 5, 5)
            self.assertEqual(solver.call_count, 1)
            self.assertTrue(second[0]['cache_used'])
            self.assertEqual(first[0]['total_overtime_minutes'], second[0]['total_overtime_minutes'])
            dashboard.run_workforce_sensitivity(inputs, 6, 6)
            self.assertEqual(solver.call_count, 2)

    def test_workforce_resource_proof_skips_sweep_for_permitted_hours(self):
        inputs = dashboard.DashboardInputs(overtime_limit_minutes=60)
        with patch.object(dashboard, '_capacity_bounds_exceeded', return_value=True) as bound, \
             patch.object(dashboard, 'choose_weekly_schedule') as normal, \
             patch.object(dashboard, 'solve_weekly_with_carryover') as overtime:
            rows = dashboard.run_workforce_sensitivity(inputs, 4, 14)
        bound.assert_called_once_with(inputs.mix(), False, 14, overtime_minutes=60)
        normal.assert_not_called(); overtime.assert_not_called()
        self.assertTrue(rows[0]['range_bound_proved'])
        self.assertEqual(rows[0]['solver_status'], 'INFEASIBLE')

    def test_workforce_max_worker_proof_skips_lower_levels(self):
        inputs = dashboard.DashboardInputs()
        proof = WeeklyDecision('NORMAL_HOURS_INFEASIBLE_NO_OVERTIME', 'INFEASIBLE', None, 0)
        with patch.object(dashboard, '_capacity_bounds_exceeded', return_value=False), \
             patch.object(dashboard, 'choose_weekly_schedule', return_value=proof) as solve:
            rows = dashboard.run_workforce_sensitivity(inputs, 4, 14)
        self.assertEqual(solve.call_count, 1)
        self.assertEqual(solve.call_args.kwargs['workers'], 14)
        self.assertTrue(rows[0]['range_bound_proved'])

    def test_workforce_max_worker_overtime_proof_skips_lower_levels(self):
        inputs = dashboard.DashboardInputs(overtime_limit_minutes=60)
        with patch.object(dashboard, '_capacity_bounds_exceeded', return_value=False), \
             patch.object(dashboard, 'solve_weekly_with_carryover', return_value=WeeklyTrial('INFEASIBLE')) as solve:
            rows = dashboard.run_workforce_sensitivity(inputs, 4, 14)
        self.assertEqual(solve.call_count, 1)
        self.assertEqual(solve.call_args.kwargs['workers'], 14)
        self.assertEqual(solve.call_args.kwargs['daily_overtime_minutes'], 60)
        self.assertTrue(rows[0]['range_bound_proved'])

    def test_workforce_max_worker_unknown_does_not_skip_lower_levels(self):
        inputs = dashboard.DashboardInputs()
        unknown = WeeklyDecision('NORMAL_HOURS_UNRESOLVED', 'UNKNOWN', None, 0)
        feasible = WeeklyDecision('NORMAL_HOURS_SCHEDULE_FOUND', 'FEASIBLE', None, 0,
                                  [{'grind_end': 75, 'bag_end': 148}])
        with patch.object(dashboard, '_capacity_bounds_exceeded', return_value=False), \
             patch.object(dashboard, 'choose_weekly_schedule', side_effect=[unknown, feasible]) as solve:
            rows = dashboard.run_workforce_sensitivity(inputs, 4, 14)
        self.assertEqual([c.kwargs['workers'] for c in solve.call_args_list], [14, 4])
        self.assertEqual(rows[0]['workers'], 4)
        self.assertEqual(rows[0]['solver_status'], 'FEASIBLE')

    def test_workforce_overtime_search_optimises_each_worker_level(self):
        inputs = dashboard.DashboardInputs(overtime_limit_minutes=60)
        def solve(_mix, **kwargs):
            end = model.PREPARATION_MINS + model.STANDARD_WORK_MINS + (30 if kwargs['workers'] == 4 else 10)
            return WeeklyTrial('OPTIMAL' if kwargs['workers'] == 5 else 'FEASIBLE',
                               [{'grind_end': 75, 'bag_end': end}])
        with patch.object(dashboard, '_capacity_bounds_exceeded', return_value=False), \
             patch.object(dashboard, 'solve_weekly_with_carryover', side_effect=solve) as solver:
            rows = dashboard.run_workforce_sensitivity(inputs, 4, 5, stop_at_first_zero_overtime=False)
        self.assertTrue(all(call.kwargs['minimise_overtime'] for call in solver.call_args_list))
        self.assertEqual([row['total_overtime_minutes'] for row in rows], [30, 10])
        self.assertEqual([row['overtime_optimal'] for row in rows], [False, True])

    def test_workforce_equal_overtime_stops_and_keeps_first_worker_level(self):
        inputs = dashboard.DashboardInputs(overtime_limit_minutes=60)
        def solve(_mix, **kwargs):
            end = model.PREPARATION_MINS + model.STANDARD_WORK_MINS + 55
            return WeeklyTrial('FEASIBLE', [{'grind_end': 75, 'bag_end': end}])
        with patch.object(dashboard, '_capacity_bounds_exceeded', return_value=False), \
             patch.object(dashboard, 'solve_weekly_with_carryover', side_effect=solve) as solver:
            rows = dashboard.run_workforce_sensitivity(inputs, 12, 14)
        self.assertEqual([r['workers'] for r in rows], [12, 13])
        self.assertEqual([r['total_overtime_minutes'] for r in rows], [55, 55])
        self.assertEqual(min(rows, key=lambda r: (r['total_overtime_minutes'], r['workers']))['workers'], 12)
        self.assertEqual([c.kwargs['workers'] for c in solver.call_args_list], [14, 12, 13])

    def test_workforce_unknown_breaks_equal_overtime_sequence(self):
        inputs = dashboard.DashboardInputs(overtime_limit_minutes=60)
        def solve(_mix, **kwargs):
            if kwargs['workers'] == 13:
                return WeeklyTrial('UNKNOWN')
            end = model.PREPARATION_MINS + model.STANDARD_WORK_MINS + 55
            return WeeklyTrial('FEASIBLE', [{'grind_end': 75, 'bag_end': end}])
        with patch.object(dashboard, '_capacity_bounds_exceeded', return_value=False), \
             patch.object(dashboard, 'solve_weekly_with_carryover', side_effect=solve):
            rows = dashboard.run_workforce_sensitivity(inputs, 12, 15)
        self.assertEqual([r['workers'] for r in rows], [12, 13, 14, 15])
        self.assertEqual(rows[1]['solver_status'], 'UNKNOWN')

    def test_workforce_retains_better_maximum_worker_precheck(self):
        inputs = dashboard.DashboardInputs(overtime_limit_minutes=60)
        def solve(_mix, **kwargs):
            overtime = 20 if kwargs['workers'] == 14 else 55
            end = model.PREPARATION_MINS + model.STANDARD_WORK_MINS + overtime
            return WeeklyTrial('FEASIBLE', [{'grind_end': 75, 'bag_end': end}])
        with patch.object(dashboard, '_capacity_bounds_exceeded', return_value=False), \
             patch.object(dashboard, 'solve_weekly_with_carryover', side_effect=solve):
            rows = dashboard.run_workforce_sensitivity(inputs, 12, 14)
        self.assertEqual([(r['workers'], r['total_overtime_minutes']) for r in rows], [(12, 55), (13, 55), (14, 20)])

    def test_workforce_full_range_ignores_equal_overtime(self):
        inputs = dashboard.DashboardInputs(overtime_limit_minutes=60)
        def solve(_mix, **kwargs):
            end = model.PREPARATION_MINS + model.STANDARD_WORK_MINS + 55
            return WeeklyTrial('FEASIBLE', [{'grind_end': 75, 'bag_end': end}])
        with patch.object(dashboard, '_capacity_bounds_exceeded', return_value=False), \
             patch.object(dashboard, 'solve_weekly_with_carryover', side_effect=solve):
            rows = dashboard.run_workforce_sensitivity(inputs, 12, 14, stop_at_first_zero_overtime=False)
        self.assertEqual([r['workers'] for r in rows], [12, 13, 14])

    def test_reused_plan_places_cleaning_in_normal_time_when_available(self):
        inputs = dashboard.DashboardInputs(overtime_limit_minutes=30)
        inputs.product_definitions = tuple(replace(product, batches=1 if product.name in ('Layer', 'Breeder') else 0)
                                           for product in inputs.product_definitions)
        dashboard.apply_inputs(inputs)
        def row(product, day, transfer):
            load_end = model.LOADING_MINS
            grind_end = load_end + model.PROCESS_TIMES[product]['grind']
            transfer_end = transfer + model.TRANSFER_DOSING_MINS
            mix_end = transfer_end + model.PROCESS_TIMES[product]['mix']
            return {'id': f'{product}_1', 'type': product, 'day_index': day,
                    'grinder': 2, 'mixer': 3, 'load_start': 0, 'load_end': load_end,
                    'grind_start': load_end, 'grind_end': grind_end,
                    'transfer_start': transfer, 'transfer_end': transfer_end,
                    'mix_start': transfer_end, 'mix_end': mix_end,
                    'bag_start': mix_end, 'bag_end': mix_end + model.BAGGING_MINS}
        layer_transfer = model.STANDARD_WORK_MINS - 5 - model.TRANSFER_DOSING_MINS - model.PROCESS_TIMES['Layer']['mix']
        breeder_transfer = model.LOADING_MINS + model.PROCESS_TIMES['Breeder']['grind']
        plan = SimpleNamespace(inputs=inputs, schedule=[row('Layer', 0, layer_transfer), row('Breeder', 1, breeder_transfer)])
        witness = dashboard._workforce_plan_witness(inputs, plan, False, inputs.workers)
        self.assertIsNotNone(witness)
        self.assertEqual(witness.cleaning_intervals, ((1440 + inputs.preparation_minutes,
                                                       1440 + inputs.preparation_minutes + inputs.cleaning_minutes),))

    def test_matching_active_limits_share_cache_across_configuration_labels(self):
        inputs = dashboard.DashboardInputs(standard_grinding_limit=3, standard_mixing_limit=6,
                                         upgraded_grinding_limit=3, upgraded_mixing_limit=6)
        feasible = WeeklyDecision('NORMAL_HOURS_SCHEDULE_FOUND', 'FEASIBLE', None, 0,
                                  [{'grind_end': 75, 'bag_end': 148}])
        infeasible = WeeklyDecision('NORMAL_HOURS_INFEASIBLE_NO_OVERTIME', 'INFEASIBLE', None, 0)
        with tempfile.TemporaryDirectory() as folder, \
             patch.object(dashboard, '_capacity_cache_path', return_value=Path(folder) / 'cache.json'), \
             patch.object(dashboard, 'choose_weekly_schedule', side_effect=lambda mix, **kw: feasible if sum(mix.values()) <= 60 else infeasible) as solver:
            dashboard.run_capacity_explorer(inputs, upgraded=False)
            initial_calls = solver.call_count
            proposed = dashboard.run_capacity_explorer(inputs, upgraded=True)
            self.assertTrue(proposed['cache_used'])
            self.assertEqual(proposed['configuration'], 'Proposed capacity scenario')
            self.assertEqual(solver.call_count, initial_calls)

    def test_unresolved_search_remains_unresolved_when_cached(self):
        inputs = dashboard.DashboardInputs()
        unknown = WeeklyDecision('NORMAL_HOURS_UNRESOLVED', 'UNKNOWN', None, 0)
        feasible = WeeklyDecision('NORMAL_HOURS_SCHEDULE_FOUND', 'FEASIBLE', None, 0,
                                  [{'grind_end': 75, 'bag_end': 148}])
        with tempfile.TemporaryDirectory() as folder, \
             patch.object(dashboard, '_capacity_cache_path', return_value=Path(folder) / 'cache.json'), \
             patch.object(dashboard, 'choose_weekly_schedule', side_effect=lambda mix, **kw: unknown if sum(mix.values()) == 65 else feasible) as solver:
            first = dashboard.run_capacity_explorer(inputs)
            initial_calls = solver.call_count
            second = dashboard.run_capacity_explorer(inputs)
            self.assertFalse(first['cache_used'])
            self.assertTrue(second['cache_used'])
            self.assertIn('unresolved', second['status'])
            self.assertEqual(second['unresolved_larger_workloads'], [65])
            self.assertEqual(solver.call_count, initial_calls)

    def test_selected_overtime_reaches_both_simulation_runs(self):
        inputs = dashboard.DashboardInputs(overtime_limit_minutes=37, simulation_replications=1)
        base = 3 * 1440 + model.PREPARATION_MINS + 350
        row = {'id':'Layer_1', 'type':'Layer', 'release_day':3, 'grinder':2, 'mixer':3,
               'load_start':base, 'load_end':base+15, 'grind_start':base+15, 'grind_end':base+45,
               'transfer_start':base+45, 'transfer_end':base+55, 'mix_start':base+55,
               'mix_end':base+95, 'bag_start':base+95, 'bag_end':base+118}
        decision = WeeklyDecision('OVERTIME_SCHEDULE_FOUND', 'INFEASIBLE', 'FEASIBLE', 37, [row])
        metrics = {'stoppage_count':0, 'completion_times_by_scheduled_day':{d:[] for d in model.DAY_NAMES}}
        outcome = (base + 118, 1, 0, 0, metrics)
        with patch.object(dashboard, 'choose_weekly_schedule', return_value=decision), \
             patch.object(dashboard, 'validate_week', return_value=[]), \
             patch.object(model, 'run_simulation', return_value=outcome) as simulate:
            result = dashboard.run_analysis(inputs)
        self.assertEqual(result.simulation_summary['overtime_allowance_used_minutes'], 37)
        self.assertEqual(len(simulate.call_args_list), 2)
        self.assertTrue(all(call.kwargs['overtime_minutes'] == 37 for call in simulate.call_args_list))

    def test_cross_day_batch_is_displayed_on_actual_operation_days(self):
        inputs = dashboard.DashboardInputs(simulation_replications=1, use_bearing_failure=False)
        start = 3 * 1440 + 30
        transfer = 4 * 1440 + 30
        row = {'id':'Layer_1', 'type':'Layer', 'release_day':3, 'grinder':2, 'mixer':3,
               'load_start':start, 'load_end':start+12, 'grind_start':start+12,
               'grind_end':start+40, 'transfer_start':transfer, 'transfer_end':transfer+8,
               'mix_start':transfer+8, 'mix_end':transfer+46, 'bag_start':transfer+46,
               'bag_end':transfer+66}
        decision = WeeklyDecision('NORMAL_HOURS_SCHEDULE_FOUND', 'FEASIBLE', None, 0, [row])
        with patch.object(dashboard, 'choose_weekly_schedule', return_value=decision), \
             patch.object(dashboard, 'validate_week', return_value=[]):
            result = dashboard.run_analysis(inputs)
        self.assertEqual(result.daily_makespans['Thursday'], 40)
        self.assertEqual(result.daily_makespans['Friday'], 66)
        self.assertEqual(result.simulation_summary['mean_projected_finish_minutes'], transfer + 66)
        thursday = dashboard._day_operation_rows(result.schedule, 3, inputs)
        friday = dashboard._day_operation_rows(result.schedule, 4, inputs)
        self.assertEqual(set(thursday[0]['_operations']), {'loading', 'grinding'})
        self.assertEqual(set(friday[0]['_operations']), {'transfer', 'mixing', 'bagging'})
        self.assertIn('Friday', dashboard._operation_window(result.schedule[0],
                      result.schedule[0]['transfer_start'], result.schedule[0]['transfer_end'], inputs))


if __name__ == '__main__':
    unittest.main()

