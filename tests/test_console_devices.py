"""把 P3-1 裝置面板的前端守門(`console_devices.test.cjs`)接進 Python 全套 ——
前端沒有自己的 CI,不接進來就等於沒有人跑它。"""
import _isolation  # noqa: F401
from pathlib import Path
import shutil
import subprocess
import unittest


class ConsoleDevicesPanelTests(unittest.TestCase):
    @unittest.skipUnless(shutil.which("node"), "Node.js is required for Console behavior checks")
    def test_shipped_device_panel_rules(self):
        result = subprocess.run(
            [shutil.which("node"), "--test",
             str(Path(__file__).with_name("console_devices.test.cjs"))],
            capture_output=True, text=True, timeout=30,
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)


if __name__ == "__main__":
    unittest.main()
