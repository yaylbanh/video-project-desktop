"""One desktop writer per shared data directory; scheduled scans stay independent."""
from pathlib import Path
import json
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch

import main
from hongguo_download_state import _raw_file_lock


class DesktopInstanceTests(unittest.TestCase):
    def test_independent_process_cannot_load_shared_queue_until_owner_exits(self):
        script = r'''
import json,sys
from pathlib import Path
from unittest.mock import Mock,patch
import main
main.APP_DIR=Path(sys.argv[1])
with patch.object(main.tk,'Tk',return_value=Mock()) as root, \
     patch.object(main,'TkGarbageCollector'), \
     patch.object(main,'ProjectManagerApp') as app, \
     patch.object(main.messagebox,'showinfo') as message, \
     patch('hongguo_windows.parse_notification_request',return_value=None):
    main.main()
    print(json.dumps({'app':app.call_count,'root':root.call_count,'message':message.call_count,
        'text':message.call_args.args[1] if message.called else ''},ensure_ascii=True))
'''
        with tempfile.TemporaryDirectory() as directory:
            data = Path(directory) / 'data/hongguo'
            data.mkdir(parents=True)
            def launch():
                result = subprocess.run([sys.executable, '-c', script, directory],
                    cwd=Path(main.__file__).parent, capture_output=True, text=True, timeout=15)
                self.assertEqual(result.returncode, 0, result.stderr)
                return json.loads(result.stdout)
            with _raw_file_lock(data / 'desktop.lock'):
                rejected = launch()
                self.assertEqual((rejected['app'], rejected['root'], rejected['message']), (0, 0, 1))
                self.assertIn('đã mở', rejected['text'])
            for _ in range(2):
                accepted = launch()
                self.assertEqual((accepted['app'], accepted['root'], accepted['message']), (1, 1, 0))

    def test_scheduled_scan_does_not_acquire_desktop_lock(self):
        with tempfile.TemporaryDirectory() as directory, \
                patch.object(main, 'APP_DIR', Path(directory)), \
                patch.object(main, 'RotatingFileHandler', return_value=Mock()), \
                patch.object(main.logging, 'basicConfig'), \
                patch.object(main, 'run_hongguo_scan', return_value=0) as scan, \
                patch('hongguo_download_state._raw_file_lock') as lock, \
                patch.object(main.tk, 'Tk') as root, \
                patch.object(sys, 'argv', ['app', '--hongguo-scan']):
            with self.assertRaises(SystemExit) as result:
                main.main()
            self.assertEqual(result.exception.code, 0)
            scan.assert_called_once()
            lock.assert_not_called()
            root.assert_not_called()


if __name__ == '__main__':
    unittest.main()
