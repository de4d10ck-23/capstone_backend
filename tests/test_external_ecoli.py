import json
import unittest
from ml.train_external_ecoli import local_label


class ExternalLabelTests(unittest.TestCase):
    def label(self, *rows):
        return local_label(json.dumps(rows), '2025-11-26')

    def test_coliform_only_does_not_become_ecoli_label(self):
        self.assertIsNone(self.label(dict(source_date='2025-11-26', ecoli='', coliform='POSITIVE')))

    def test_other_date_does_not_supply_label(self):
        self.assertIsNone(self.label(dict(source_date='2025-11-25', ecoli='POSITIVE')))

    def test_disagreement_excluded(self):
        self.assertIsNone(self.label(dict(source_date='2025-11-26', ecoli='POSITIVE'),
                                     dict(source_date='2025-11-26', ecoli='NEGATIVE')))

    def test_explicit_negative_is_zero(self):
        self.assertEqual(self.label(dict(source_date='2025-11-26', ecoli='NEGATIVE')), 0)

    def test_blank_duplicate_does_not_erase_positive(self):
        self.assertEqual(self.label(dict(source_date='2025-11-26', ecoli=''),
                                    dict(source_date='2025-11-26', ecoli='POSITIVE')), 1)


if __name__ == '__main__':
    unittest.main()
