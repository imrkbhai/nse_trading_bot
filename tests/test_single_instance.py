import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


class SingleInstanceLockTest(unittest.TestCase):
    def test_second_process_cannot_take_the_lock(self):
        import main

        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / ".bot.lock"
            held = main._single_instance_lock(path)
            self.assertIsNotNone(held)
            try:
                code = f"import main; print(main._single_instance_lock(__import__('pathlib').Path(r'{path}')) is None)"
                out = subprocess.run([sys.executable, "-c", code], cwd=ROOT, capture_output=True, text=True, timeout=60)
                self.assertEqual(out.stdout.strip().splitlines()[-1], "True", out.stderr)
            finally:
                held.close()
            self.assertIsNotNone(main._single_instance_lock(path))   # free again once released
