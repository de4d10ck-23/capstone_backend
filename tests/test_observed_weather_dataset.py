import unittest

from ml.build_observed_weather_dataset import select_samples, weather_features


class ObservedWeatherTests(unittest.TestCase):
    def test_prior_days_exclude_sample_day_and_cross_month(self):
        daily = dict(time=['2026-01-30', '2026-01-31', '2026-02-01'],
                     precipitation_sum=[2, 3, 99], temperature_2m_mean=[25, 26, 30],
                     relative_humidity_2m_mean=[80, 81, 90])
        result = weather_features(daily, '2026-02-01')
        self.assertEqual(result['cumulative_48h_rainfall_mm'], 5)
        self.assertEqual(result['rainfall_intensity_mm'], 3)
        self.assertEqual(result['temperature_celsius'], 26)
        self.assertEqual(result['sample_day_precipitation_mm'], 99)
        daily['precipitation_sum'][0] = None
        with self.assertRaises(ValueError):
            weather_features(daily, '2026-02-01')

    def test_no_missing_day_or_fabricated_default(self):
        with self.assertRaises(ValueError):
            weather_features({'time': ['2026-01-31', '2026-02-01']}, '2026-02-01')

    def test_deduplicates_and_excludes_conflicting_or_untested_labels(self):
        loc = {'a': dict(latitude=10, longitude=124)}
        base = dict(location_id='a', sample_date='2026-01-01', bacteriological_exam='passed')
        samples, skipped = select_samples([base, base], loc)
        self.assertEqual(len(samples), 1)
        self.assertEqual(samples[0]['target_unsafe'], 0)
        self.assertEqual(skipped['duplicate_station_day_result'], 1)
        samples, skipped = select_samples([base, dict(base, bacteriological_exam='failed'),
                                           dict(base, bacteriological_exam='untested')], loc)
        self.assertEqual(samples, [])
        self.assertEqual(skipped['conflicting_station_day_results'], 2)
        self.assertEqual(skipped['untested_or_unknown_result'], 1)

    def test_never_uses_entry_date_when_sample_date_missing(self):
        samples, skipped = select_samples([dict(location_id='a', created_at='2026-01-01',
                                                bacteriological_exam='failed')],
                                           {'a': dict(latitude=10, longitude=124)})
        self.assertEqual(samples, [])
        self.assertEqual(skipped['missing_or_invalid_sample_date'], 1)


if __name__ == '__main__':
    unittest.main()
