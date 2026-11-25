import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock
from test_push_delivery import load_functions


class ModelActivationTests(unittest.TestCase):
    def test_replacement_reloads_and_missing_file_does_not_serve_cached_model(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'model.pkl'
            path.write_bytes(b'old')
            loader = Mock(side_effect=[{'pipeline': 'old'}, {'pipeline': 'new'}])
            scope = load_functions('services/forecast_service.py', {'load_model_payload'},
                os=os, MODEL_PATH=str(path), joblib=Mock(load=loader),
                _cached_model_payload=None, _cached_model_signature=None)
            load = scope['load_model_payload']
            self.assertEqual(load()['pipeline'], 'old')
            self.assertEqual(load()['pipeline'], 'old')
            self.assertEqual(loader.call_count, 1)
            path.write_bytes(b'new model')
            self.assertEqual(load()['pipeline'], 'new')
            self.assertEqual(loader.call_count, 2)
            path.unlink()
            self.assertEqual(load(), {})


if __name__ == '__main__':
    unittest.main()
