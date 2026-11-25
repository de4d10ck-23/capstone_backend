import unittest
import numpy as np
from ml.audit_observed_records import parse_date, match_sources
from ml.train_observed_model import chronological_split, forward_folds


class ObservedTrainingTests(unittest.TestCase):
    def test_matching_keeps_prefixed_duplicate_sheet_evidence(self):
        row = dict(latitude=10, longitude=124, source_name='Ms Sandajong exist (1 SAMPLE)')
        sources = [dict(latitude=10, longitude=124, source_name=n) for n in
                   ['Ms Sandajong exist (1 SAMPLE)', 'C. Ms Sandajong exist', 'Another spring']]
        self.assertEqual(len(match_sources(row, sources)), 2)

    def test_nearby_no_sample_source_does_not_inherit_positive_neighbor(self):
        row = dict(latitude=10, longitude=124, source_name='Spring (no sample)')
        sources = [dict(latitude=10, longitude=124, source_name='Spring (no sample)'),
                   dict(latitude=10.000005, longitude=124, source_name='Spring (1 sample)')]
        self.assertEqual(match_sources(row, sources), sources[:1])

    def test_source_date_formats_and_invalid_dates(self):
        self.assertEqual(parse_date('NOV. 26, 2025'), '2025-11-26')
        self.assertEqual(parse_date('NOV. 26 2025'), '2025-11-26')
        self.assertEqual(parse_date('NOV. 28 2025'), '2025-11-28')
        self.assertEqual(parse_date('46002.0'), '2025-12-11')
        self.assertEqual(parse_date('NOV. 26 2029'), '2029-11-26')
        self.assertEqual(parse_date('11 Dec 2025'), '2025-12-11')
        self.assertEqual(parse_date('46048'), '2026-01-26')
        self.assertIsNone(parse_date('NO SAMPLE'))

    def test_date_group_never_split_between_train_and_test(self):
        dates = np.array(['2025-01-01'] * 5 + ['2025-01-02'] * 10 + ['2025-01-03'] * 4)
        train, test = chronological_split(dates)
        self.assertEqual(len(test), 4)
        self.assertLess(max(dates[train]), min(dates[test]))
        self.assertFalse(set(train) & set(test))

    def test_forward_validation_uses_only_earlier_dates(self):
        dates = np.repeat(['2025-01-01', '2025-01-02', '2025-01-03', '2025-01-04'], 10)
        y = np.tile([0, 1], 20)
        folds = forward_folds(dates, y)
        self.assertEqual(len(folds), 2)
        for train, val in folds:
            self.assertLess(max(dates[train]), min(dates[val]))


if __name__ == '__main__':
    unittest.main()
