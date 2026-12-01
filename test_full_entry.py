"""The distributable Full entry point must explicitly select unrestricted downloads."""
from pathlib import Path
import runpy
import unittest
from unittest.mock import patch


class FullEntryTests(unittest.TestCase):
    def test_full_entry_enables_downloads_without_sell_limit(self):
        with patch("main.main") as launch:
            runpy.run_path(str(Path(__file__).with_name("main_full.py")), run_name="__main__")
        launch.assert_called_once_with(downloads_enabled=True, sell_mode=False)


if __name__ == "__main__":
    unittest.main()
