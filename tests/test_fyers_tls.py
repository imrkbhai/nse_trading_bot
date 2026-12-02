import subprocess
import sys
import unittest
from pathlib import Path


class FyersTLSSettingsTests(unittest.TestCase):
    def test_importing_fyers_modules_does_not_replace_requests_send(self):
        project_root = Path(__file__).resolve().parents[1]
        script = """
import requests
original_send = requests.Session.send
import data.fyers_client
assert requests.Session.send is original_send
import fyers_token_manager
assert requests.Session.send is original_send
"""
        result = subprocess.run(
            [sys.executable, "-c", script],
            cwd=project_root,
            capture_output=True,
            text=True,
            timeout=30,
        )
        self.assertEqual(result.returncode, 0, result.stderr)


if __name__ == "__main__":
    unittest.main()
