import importlib.util
import json
import subprocess
import sys
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[2]
spec = importlib.util.spec_from_file_location('controller_dev', ROOT / 'scripts/plasma_controller_dev.py')
dev = importlib.util.module_from_spec(spec)
spec.loader.exec_module(dev)


class ControllerDevTests(unittest.TestCase):
    def test_import_does_not_replace_interpreter(self):
        script = ROOT / 'scripts/plasma_controller_dev.py'
        code = ("import importlib.util; s=importlib.util.spec_from_file_location('dev', "
                + repr(str(script)) + "); m=importlib.util.module_from_spec(s); "
                "s.loader.exec_module(m); print('import returned')")
        result = subprocess.run([sys.executable, '-c', code], capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout.strip(), 'import returned')

    def test_cli_relative_path_help(self):
        result = subprocess.run([sys.executable, 'scripts/plasma_controller_dev.py', '--help'],
                                cwd=ROOT, capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn('prepare', result.stdout)

    def test_setup_rejects_mismatched_inputs_before_execution(self):
        with tempfile.TemporaryDirectory() as tmp:
            cache = Path(tmp)
            (cache / 'manifest.json').write_text(json.dumps({'inputs': {}, 'abi': dev.abi()}))
            with patch.object(dev, 'run') as run, self.assertRaisesRegex(ValueError, 'digest'):
                dev.setup(ROOT, cache)
            run.assert_not_called()

    def test_setup_rejects_unrecorded_wheel_before_execution(self):
        with tempfile.TemporaryDirectory() as tmp:
            cache = Path(tmp)
            (cache / 'wheels').mkdir()
            (cache / 'wheels/extra.whl').write_bytes(b'extra')
            (cache / 'manifest.json').write_text(json.dumps(
                {'inputs': dev.inputs(ROOT), 'abi': dev.abi(), 'wheels': {}}))
            with patch.object(dev, 'run') as run, self.assertRaisesRegex(ValueError, 'inventory'):
                dev.setup(ROOT, cache)
            run.assert_not_called()

    def test_prepare_uses_project_data_and_disables_scripts(self):
        with tempfile.TemporaryDirectory() as tmp, patch.object(dev, 'run') as run:
            dev.prepare(ROOT, Path(tmp))
            pip, npm = [call.args[0] for call in run.call_args_list]
            self.assertIn('--only-binary=:all:', pip)
            self.assertIn('--ignore-scripts', npm)
            self.assertNotIn(str(ROOT / 'software/python'), list(map(str, pip)))


if __name__ == '__main__':
    unittest.main()
