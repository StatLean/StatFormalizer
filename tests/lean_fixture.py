"""Run verification tests with installed Lean and Mathlib packages."""
import os
from pathlib import Path
import shutil
import tempfile
import unittest

from workflow import AGENT, config
from workflow.common import atomic_json, sha256_file
from workflow.lean import libraries
from workflow.lean.sandbox import LocalLake
from workflow.lean.verify import PINNED, Verifier

TOOLS = os.path.join(AGENT, 'checks')


def prepared_project():
    for flags in ({}, {'statlean': 'off'}):
        cfg = config.load_config(config.DEFAULT_CONFIG, flags)
        src = libraries.project(cfg)
        mathlib = src / '.lake/packages/mathlib/.lake/build/lib/lean/Mathlib.olean'
        if (src / 'lake-manifest.json').is_file() and mathlib.is_file() and (src / '.lake/build/lib/lean/Formal.olean').is_file():
            return src, LocalLake(src, TOOLS)
    return None, None


SOURCE, BACKEND = prepared_project()


@unittest.skipUnless(SOURCE or os.getenv('TEST_LOCAL_LEAN') == '1',
                     'run python3 -m workflow.cli init')
class RealLeanCase(unittest.TestCase):
    def setUp(self):
        if SOURCE is None:
            self.fail('TEST_LOCAL_LEAN=1 requires local Mathlib. Run python3 -m workflow.cli init')
        self.sb = BACKEND
        self.pins = {n: sha256_file(SOURCE / n) for n in PINNED}
        temp = tempfile.TemporaryDirectory(prefix='lw-verify-')
        self.addCleanup(temp.cleanup)
        self.tmp = temp.name

    def workspace(self, name, basic, mapping):
        work = Path(self.tmp, name)
        (work / 'Formal').mkdir(parents=True)
        for n in PINNED + ('Formal.lean',):
            shutil.copy2(SOURCE / n, work / n)
        (work / 'Formal/Basic.lean').write_text(basic, encoding='utf-8')
        atomic_json(work / 'Task/mapping.json', mapping)
        return str(work)

    def verifier(self, name):
        return Verifier(self.sb, os.path.join(self.tmp, 'scratch-' + name), self.pins, [{'id': 'T1'}])
