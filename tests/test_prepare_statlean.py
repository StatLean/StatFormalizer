"""Check metadata from the pinned StatLean revision without network access."""
import io
import json
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from workflow.lean import libraries


class Pins(unittest.TestCase):
    def test_official_metadata(self):
        sha = '1' * 40
        toolchain = 'leanprover/lean4:v4.35.0'
        data = {'lean-toolchain': toolchain, 'lake-manifest.json': json.dumps(
            {'packages': [{'name': 'mathlib', 'rev': '2' * 40}]})}

        def read(url, timeout):
            self.assertIn('/' + sha + '/', url)
            return io.BytesIO(data[url.split('/')[-1]].encode())

        with patch.object(libraries, 'urlopen', side_effect=read):
            self.assertEqual(libraries.official_pins(sha), (toolchain, '2' * 40))
            data['lake-manifest.json'] = data['lake-manifest.json'].replace('2' * 40, 'main')
            with self.assertRaisesRegex(ValueError, 'mathlib'):
                libraries.official_pins(sha)

    def test_oversized_metadata_rejected(self):
        with patch.object(libraries, 'urlopen', return_value=io.BytesIO(b'x' * 1025)):
            with self.assertRaisesRegex(ValueError, 'exceeds'):
                libraries.official_pins('1' * 40)
