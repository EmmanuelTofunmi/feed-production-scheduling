import unittest
from weekly_schedule_validation import validate_week


def batch(name, grinder=2, mixer=3):
    return dict(id=name, type='Layer', release_day=0, grinder=grinder, mixer=mixer,
                load_start=30, load_end=42, grind_start=42, grind_end=70,
                transfer_start=70, transfer_end=78, mix_start=78, mix_end=116,
                bag_start=116, bag_end=136)


class WeeklyValidationTests(unittest.TestCase):
    def test_valid_batch_passes(self):
        self.assertEqual(validate_week([batch('a')], {'Layer': 1}), [])

    def test_overlapping_same_mixer_is_rejected(self):
        errors = validate_week([batch('a', 2, 3), batch('b', 3, 3)], {'Layer': 2})
        self.assertIn('mixer:3: capacity exceeded', errors)

    def test_batch_after_friday_close_is_rejected(self):
        row = batch('a')
        row['release_day'] = 4
        for key in ('load_start', 'load_end', 'grind_start', 'grind_end', 'transfer_start',
                    'transfer_end', 'mix_start', 'mix_end', 'bag_start', 'bag_end'):
            row[key] += 4 * 1440 + 420
        self.assertTrue(any('outside' in error for error in validate_week([row], {'Layer': 1}, overtime_minutes=60)))


if __name__ == '__main__':
    unittest.main()
