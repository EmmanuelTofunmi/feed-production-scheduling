"""Regression checks for the case firm's Monday-Friday, no-overtime policy."""
import unittest
from unittest.mock import patch

import simpy
import feed_scheduling_cp_des_model as model


class WorkingWindowTests(unittest.TestCase):
    def test_material_delays_apply_independently_at_both_stages(self):
        row = {'id': 'Layer_1', 'type': 'Layer', 'day_index': 0,
               'load_start': 0, 'grinder': 2, 'mixer': 3}
        daily = {day: 0 for day in model.DAY_NAMES}
        with patch.multiple(model, MATERIAL_DELAY_MIN_MINS=10, MATERIAL_DELAY_MAX_MINS=10,
                            MIX_MATERIAL_DELAY_MIN_MINS=15, MIX_MATERIAL_DELAY_MAX_MINS=15):
            def run(grind, mix, disruption='material_delay'):
                with patch.multiple(model, MATERIAL_DELAY_PROBABILITY=grind,
                                    MIX_MATERIAL_DELAY_PROBABILITY=mix):
                    return model.run_simulation([row], daily, disruption_type=disruption,
                                                allow_friday_overtime=True)
            baseline = run(0, 0)
            grinding = run(1, 0)
            mixing = run(0, 1)
            both = run(1, 1)
            disabled = run(1, 1, 'none')
        self.assertEqual(grinding[0] - baseline[0], 10)
        self.assertEqual(mixing[0] - baseline[0], 15)
        self.assertEqual(both[0] - baseline[0], 25)
        self.assertEqual(disabled[0], baseline[0])
        for result, counts in ((grinding, (1, 0)), (mixing, (0, 1)),
                               (both, (1, 1)), (disabled, (0, 0))):
            self.assertEqual((result[4]['grinding_material_delay_count'],
                              result[4]['mixing_material_delay_count']), counts)

    def start_time(self, now, duration, original_day, active_limit, projection):
        env = simpy.Environment(initial_time=now)
        event = env.process(model.wait_for_full_operation_window(
            env, duration, original_day, active_limit, projection
        ))
        env.run(until=event)
        return env.now

    def test_weekday_operation_fitting_before_close_starts_now(self):
        self.assertEqual(self.start_time(450, 20, 0, 480, False), 450)

    def test_no_overtime_ignores_unlimited_planned_daily_finish(self):
        self.assertEqual(self.start_time(470, 20, 0, 540, False), 1440 + 30)

    def test_permitted_overtime_extends_first_thursday(self):
        env = simpy.Environment(initial_time=3 * 1440 + 470)
        event = env.process(model.wait_for_full_operation_window(env, 20, 3, 480, False, 60))
        env.run(until=event)
        self.assertEqual(env.now, 3 * 1440 + 470)

    def test_permitted_overtime_extends_friday(self):
        env = simpy.Environment(initial_time=4 * 1440 + 470)
        event = env.process(model.wait_for_full_operation_window(env, 20, 4, 480, True, 60))
        env.run(until=event)
        self.assertEqual(env.now, 4 * 1440 + 470)

    def test_simulation_uses_optional_thursday_overtime(self):
        row = {'id': 'Layer_1', 'type': 'Layer', 'day_index': 3,
               'load_start': 390, 'grinder': 2, 'mixer': 3}
        daily = {day: 0 for day in model.DAY_NAMES}
        no_overtime = model.run_simulation([row], daily, disruption_type='none',
                                           allow_friday_overtime=True)[0]
        with_overtime = model.run_simulation([row], daily, disruption_type='none',
                                             allow_friday_overtime=True, overtime_minutes=60)[0]
        self.assertGreaterEqual(no_overtime, 4 * 1440 + 30)
        self.assertLess(with_overtime, 4 * 1440)
        self.assertGreater(with_overtime, 3 * 1440 + 480)

    def test_simulation_respects_planned_transfer_on_the_next_day(self):
        row = {'id': 'Layer_1', 'type': 'Layer', 'day_index': 0,
               'load_start': 0, 'transfer_start': 1440,
               'grinder': 2, 'mixer': 3}
        daily = {day: 0 for day in model.DAY_NAMES}
        finish, completed, incomplete, _, _ = model.run_simulation(
            [row], daily, disruption_type='none', allow_friday_overtime=True)
        self.assertEqual((completed, incomplete), (1, 0))
        self.assertEqual(finish, 1440 + model.PREPARATION_MINS +
                         model.TRANSFER_DOSING_MINS + model.PROCESS_TIMES['Layer']['mix'] + model.BAGGING_MINS)

    def test_friday_projection_resumes_on_monday_not_friday_overtime(self):
        friday = 4 * 1440
        next_monday = 7 * 1440 + 30
        self.assertEqual(self.start_time(friday + 470, 20, 4, 480, True), next_monday)

    def test_friday_cutoff_counts_batch_that_cannot_start_before_close(self):
        row = {'id': 'Layer_1', 'type': 'Layer', 'day_index': 4,
               'load_start': 440, 'grinder': 2, 'mixer': 3}
        makespans = {day: 0 for day in model.DAY_NAMES}
        _, complete, incomplete, _, _ = model.run_simulation(
            [row], makespans, disruption_type='none', allow_friday_overtime=False
        )
        self.assertEqual((complete, incomplete), (0, 1))

    def test_next_monday_is_not_labelled_weekend(self):
        self.assertIn('Monday (next week)', model.format_sim_time(7 * 1440 + 30))
        self.assertIn('Monday (in 2 weeks)', model.format_sim_time(14 * 1440 + 30))

    def test_friday_projected_batch_completes_next_monday(self):
        row = {'id': 'Layer_1', 'type': 'Layer', 'day_index': 4,
               'load_start': 440, 'grinder': 2, 'mixer': 3}
        makespans = {day: 0 for day in model.DAY_NAMES}
        finish, complete, incomplete, _, _ = model.run_simulation(
            [row], makespans, disruption_type='none', allow_friday_overtime=True
        )
        self.assertEqual((complete, incomplete), (1, 0))
        self.assertGreaterEqual(finish, 7 * 1440 + model.PREPARATION_MINS)

    def test_queued_grinder_work_does_not_start_without_time_to_finish(self):
        rows = [
            {'id': 'Layer_1', 'type': 'Layer', 'day_index': 0, 'load_start': 400, 'grinder': 2, 'mixer': 3},
            {'id': 'Layer_2', 'type': 'Layer', 'day_index': 0, 'load_start': 405, 'grinder': 2, 'mixer': 4},
        ]
        makespans = {day: 0 for day in model.DAY_NAMES}
        starts = []
        original = model.shift_aware_work

        def traced(env, duration, *args, **kwargs):
            if duration == model.LOADING_MINS:
                starts.append(env.now)
            yield from original(env, duration, *args, **kwargs)

        with patch.object(model, 'shift_aware_work', traced):
            model.run_simulation(rows, makespans, disruption_type='none', allow_friday_overtime=True)
        self.assertEqual(len(starts), 2)
        for start in starts:
            self.assertLessEqual((start % 1440) + model.LOADING_MINS + model.PROCESS_TIMES['Layer']['grind'],
                                 model.PREPARATION_MINS + model.STANDARD_WORK_MINS)

    def test_worker_wait_rechecks_remaining_window(self):
        rows = [
            {'id': 'Layer_1', 'type': 'Layer', 'day_index': 0, 'load_start': 400, 'grinder': 2, 'mixer': 3},
            {'id': 'Layer_2', 'type': 'Layer', 'day_index': 0, 'load_start': 405, 'grinder': 3, 'mixer': 4},
        ]
        starts = []
        original = model.shift_aware_work
        def traced(env, duration, *args, **kwargs):
            if duration == model.LOADING_MINS:
                starts.append(env.now)
            yield from original(env, duration, *args, **kwargs)
        with patch.object(model, 'shift_aware_work', traced):
            model.run_simulation(rows, {d: 0 for d in model.DAY_NAMES}, workers=3,
                                 disruption_type='none', allow_friday_overtime=True)
        self.assertEqual(len(starts), 2)
        for start in starts:
            self.assertLessEqual(start % 1440 + model.LOADING_MINS + model.PROCESS_TIMES['Layer']['grind'],
                                 model.PREPARATION_MINS + model.STANDARD_WORK_MINS)

    def test_mixer_wait_rechecks_remaining_window(self):
        rows = [
            {'id': 'Layer_1', 'type': 'Layer', 'day_index': 0, 'load_start': 330, 'grinder': 2, 'mixer': 3},
            {'id': 'Layer_2', 'type': 'Layer', 'day_index': 0, 'load_start': 335, 'grinder': 3, 'mixer': 3},
        ]
        starts = []
        original = model.shift_aware_work
        def traced(env, duration, *args, **kwargs):
            if duration == model.TRANSFER_DOSING_MINS:
                starts.append(env.now)
            yield from original(env, duration, *args, **kwargs)
        with patch.object(model, 'shift_aware_work', traced):
            model.run_simulation(rows, {d: 0 for d in model.DAY_NAMES},
                                 disruption_type='none', allow_friday_overtime=True)
        self.assertEqual(len(starts), 2)
        for start in starts:
            self.assertLessEqual(start % 1440 + model.TRANSFER_DOSING_MINS + model.PROCESS_TIMES['Layer']['mix'],
                                 model.PREPARATION_MINS + model.STANDARD_WORK_MINS)

    def test_selected_disruptions_finish_and_respect_cutoff(self):
        row = {'id': 'Layer_1', 'type': 'Layer', 'day_index': 4,
               'load_start': 360, 'grinder': 2, 'mixer': 3}
        makespans = {day: 0 for day in model.DAY_NAMES}
        for disruption in ('none', 'material_delay', 'worker_fatigue', 'bearing_failure',
                           'material_delay+worker_fatigue+bearing_failure'):
            with self.subTest(disruption=disruption):
                cutoff = model.run_simulation([row], makespans, disruption_type=disruption,
                                              fail_prob=1.0, allow_friday_overtime=False)
                projected = model.run_simulation([row], makespans, disruption_type=disruption,
                                                 fail_prob=1.0, allow_friday_overtime=True)
                self.assertEqual(cutoff[1] + cutoff[2], 1)
                self.assertEqual((projected[1], projected[2]), (1, 0))
                if projected[0] > model.FRIDAY_CUTOFF_MINUTES:
                    self.assertGreaterEqual(projected[0], 7 * 1440 + model.PREPARATION_MINS)

    def test_cleanout_is_applied_for_layer_to_breeder_transition(self):
        rows = [
            {'id': 'Layer_1', 'type': 'Layer', 'day_index': 0, 'load_start': 0, 'grinder': 2, 'mixer': 3},
            {'id': 'Breeder_1', 'type': 'Breeder', 'day_index': 0, 'load_start': 100, 'grinder': 3, 'mixer': 3},
        ]
        durations = []
        original = model.shift_aware_work
        def traced(env, duration, *args, **kwargs):
            durations.append(duration)
            yield from original(env, duration, *args, **kwargs)
        with patch.object(model, 'shift_aware_work', traced):
            result = model.run_simulation(rows, {d: 0 for d in model.DAY_NAMES},
                                          disruption_type='none', allow_friday_overtime=True)
        self.assertEqual(result[1], 2)
        # Two ten-minute transfers plus the required ten-minute cleanout.
        self.assertEqual(durations.count(model.MIXER_CLEANING_MINS), 3)

    def test_cleaning_in_available_gap_does_not_delay_planned_transfer(self):
        grind = model.PROCESS_TIMES['Breeder']['grind']
        transfer_start = model.LOADING_MINS + grind
        rows = [
            {'id': 'Layer_1', 'type': 'Layer', 'day_index': 0, 'load_start': 0, 'grinder': 2, 'mixer': 3},
            {'id': 'Breeder_1', 'type': 'Breeder', 'day_index': 1, 'load_start': 0,
             'transfer_start': transfer_start, 'grinder': 3, 'mixer': 3},
        ]
        finish = model.run_simulation(rows, {day:0 for day in model.DAY_NAMES},
                                      disruption_type='none', allow_friday_overtime=True)[0]
        planned = 1440 + model.PREPARATION_MINS + transfer_start + model.TRANSFER_DOSING_MINS + model.PROCESS_TIMES['Breeder']['mix'] + model.BAGGING_MINS
        self.assertEqual(finish, planned)

    def test_failed_grinder_remains_unavailable_during_repair(self):
        rows = [
            {'id': 'Layer_1', 'type': 'Layer', 'day_index': 0, 'load_start': 0, 'grinder': 2, 'mixer': 3},
            {'id': 'Layer_2', 'type': 'Layer', 'day_index': 0, 'load_start': 5, 'grinder': 2, 'mixer': 4},
        ]
        starts = []
        original = model.shift_aware_work
        def traced(env, duration, *args, **kwargs):
            if duration == model.LOADING_MINS:
                starts.append(env.now)
            yield from original(env, duration, *args, **kwargs)
        with patch.object(model, 'shift_aware_work', traced):
            model.run_simulation(rows, {d: 0 for d in model.DAY_NAMES}, disruption_type='bearing_failure',
                                 fail_prob=1.0, allow_friday_overtime=True)
        self.assertGreaterEqual(starts[1], starts[0] + model.LOADING_MINS + model.REPAIR_MINS)


if __name__ == '__main__':
    unittest.main()
