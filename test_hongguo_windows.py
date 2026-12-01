from pathlib import Path
from datetime import datetime, timezone
from types import SimpleNamespace
import subprocess
import tempfile
import unittest
from unittest.mock import patch
import xml.etree.ElementTree as ET

import hongguo_windows as windows


class WindowsIntegrationTests(unittest.TestCase):
    def test_manual_watch_toast_shows_reference_number_and_channel(self):
        event = {"title": "未来仙途第三季", "kind": "new_season",
                 "tracking_serial": "Bộ 908", "tracking_channels": ["Phúc"]}
        root = ET.fromstring(windows._toast_xml([event]))
        text = " ".join(node.text or "" for node in root.iter("text"))
        self.assertIn("Bộ 908", text)
        self.assertIn("未来仙途第三季", text)
        self.assertIn("Phúc", text)
        self.assertNotIn("908.3", text)

    def test_season_toast_identifies_saved_update_and_button_matches_body(self):
        event = {"title": "清冷师尊的白月光第五季", "kind": "new_season",
                 "series_id": "7683155931336559678", "event_key": "season:清冷师尊的白月光:5"}
        root = ET.fromstring(windows._toast_xml([event]))
        uri = root.attrib["launch"]
        self.assertEqual(root.find("actions/action").attrib["arguments"], uri)
        self.assertEqual(windows.parse_notification_request(["--hongguo-tab", uri]),
                         {"view": "updates", "event_keys": [event["event_key"]], "series_ids": []})

    def test_mixed_toast_routes_to_watched_season_and_retains_multiple_identities(self):
        events = [{"kind": "new_movie", "series_id": "123"},
                  {"kind": "new_season", "event_key": "season:甲:2"},
                  {"kind": "episode_update", "notification_key": "update:episodes:乙:50"}]
        uri = windows.notification_activation_uri(events)
        self.assertEqual(windows.parse_notification_request([uri]),
                         {"view": "updates", "event_keys": ["season:甲:2", "episodes:乙:50"], "series_ids": []})

    def test_new_movie_toast_carries_series_identity_and_legacy_links_still_work(self):
        uri = windows.notification_activation_uri([{"kind": "new_movie", "series_id": "1234567890123456789"}])
        self.assertEqual(windows.parse_notification_request([uri]),
                         {"view": "movies", "event_keys": [], "series_ids": ["1234567890123456789"]})
        expected = {"view": "auto", "event_keys": [], "series_ids": []}
        self.assertEqual(windows.parse_notification_request(["videoproject-hongguo://new/"]), expected)
        self.assertEqual(windows.parse_notification_request(["--hongguo-tab"]), expected)
        self.assertIsNone(windows.parse_notification_request(["https://example.com/results?view=updates"]))
        self.assertIsNone(windows.parse_notification_request(["videoproject-hongguo://[broken-host"]))

    def test_activation_uri_stays_bounded_for_many_unicode_events(self):
        events = [{"kind": "new_season", "event_key": f"season:清冷师尊的白月光{i}:5"} for i in range(100)]
        uri = windows.notification_activation_uri(events)
        self.assertLessEqual(len(uri), 1800)
        request = windows.parse_notification_request([uri])
        self.assertEqual(request["event_keys"][0], events[0]["event_key"])
        self.assertTrue(all(key in [event["event_key"] for event in events] for key in request["event_keys"]))

    def test_next_run_time_preserves_scheduler_local_wall_clock(self):
        com_date = datetime(2026, 10, 27, 21, 0, tzinfo=timezone.utc)
        task = SimpleNamespace(Xml=f'<Task xmlns="{windows.TASK_NS}"/>', Enabled=True,
                               NextRunTime=com_date, LastTaskResult=0)
        status = windows._read_task(task, "test")
        expected = datetime(2026, 10, 27, 21, 0).astimezone().isoformat()
        self.assertEqual(status["next_run"], expected)

    def test_times_are_strict_unique_and_sorted(self):
        self.assertEqual(windows.validate_times(["21:00", "09:00"]), ["09:00", "21:00"])
        for value in [["9:00", "21:00"], ["09:00", "09:00"], ["24:00", "21:00"], ["09:00"], []]:
            with self.subTest(value=value), self.assertRaises(ValueError):
                windows.validate_times(value)

    def test_task_xml_escapes_paths_and_uses_safe_run_settings(self):
        with tempfile.TemporaryDirectory(prefix="hongguo & test ") as folder:
            app_dir = Path(folder)
            executable = app_dir / "VideoProjectManagerPortable.exe"
            executable.touch()
            xml = windows._task_xml(app_dir, ["21:00", "09:00"], "S-1-5-21-test")
            root = ET.fromstring(xml)
            ns = {"t": windows.TASK_NS}
            self.assertEqual(root.findtext("t:Actions/t:Exec/t:Command", namespaces=ns), str(executable.resolve()))
            self.assertEqual(root.findtext("t:Actions/t:Exec/t:Arguments", namespaces=ns), "--hongguo-scan")
            self.assertEqual(root.findtext("t:Principals/t:Principal/t:LogonType", namespaces=ns), "InteractiveToken")
            self.assertEqual(root.findtext("t:Principals/t:Principal/t:RunLevel", namespaces=ns), "LeastPrivilege")
            for key, value in [("StartWhenAvailable", "true"), ("WakeToRun", "false"), ("DisallowStartIfOnBatteries", "false"), ("StopIfGoingOnBatteries", "false"), ("MultipleInstancesPolicy", "IgnoreNew"), ("ExecutionTimeLimit", "PT1H")]:
                self.assertEqual(root.findtext("t:Settings/t:" + key, namespaces=ns), value)
            starts = root.findall("t:Triggers/t:CalendarTrigger/t:StartBoundary", ns)
            self.assertEqual([node.text[11:16] for node in starts], ["09:00", "21:00"])

    def test_source_launch_uses_pythonw_and_quotes_script(self):
        with tempfile.TemporaryDirectory(prefix="hongguo source ") as folder:
            app_dir = Path(folder)
            (app_dir / "main.py").touch()
            (app_dir / "pythonw.exe").touch()
            with patch.object(windows.sys, "executable", str(app_dir / "python.exe")):
                executable, arguments = windows._launch_command(app_dir, "--hongguo-scan")
            self.assertEqual(executable, str((app_dir / "pythonw.exe").resolve()))
            self.assertEqual(arguments, [str((app_dir / "main.py").resolve()), "--hongguo-scan"])
            self.assertTrue(subprocess.list2cmdline(arguments).startswith('"'))

    def test_toast_escapes_titles_and_has_protocol_activation(self):
        root = ET.fromstring(windows._toast_xml([{"title": "A < B & C \"test\""}]))
        self.assertEqual(root.attrib["activationType"], "protocol")
        self.assertEqual(root.attrib["launch"], "videoproject-hongguo://new")
        self.assertEqual(root.findall("visual/binding/text")[1].text, 'Bộ mới · A < B & C "test"')
        self.assertEqual(root.find("actions/action").attrib["arguments"], windows.ACTIVATION_URI)

    def test_toast_distinguishes_new_titles_seasons_and_episode_updates(self):
        events = [
            {"title": "Một bộ mới", "kind": "new_movie", "notification_key": "a"},
            {"title": "Phần 2", "kind": "new_season", "source_season": 2, "local_season": 1},
            {"title": "Bộ đang làm", "kind": "episode_update", "old_episode_count": 35, "new_episode_count": 40},
            {"title": "Một bộ khác", "kind": "new_movie"},
        ]
        root = ET.fromstring(windows._toast_xml(events))
        text = root.findall("visual/binding/text")
        self.assertEqual(text[0].text, "Hongguo: 4 cập nhật mới")
        self.assertEqual(text[1].text, "Bộ mới · Một bộ mới\nMùa mới · Phần 2\nThêm tập · Bộ đang làm (35 → 40)\nVà 1 cập nhật khác.")
        self.assertNotIn("người đóng", ET.tostring(root, encoding="unicode"))

    def test_toast_strips_control_characters_and_does_not_invent_counts(self):
        self.assertEqual(windows._toast_preview({"title": "A\x00\nB", "kind": "episode_update"}), "Thêm tập · A B")
        self.assertEqual(windows._toast_preview({"title": "A", "kind": "unknown"}), "Cập nhật · A")

    def test_no_movies_means_no_toast_registration_or_process(self):
        with patch.object(windows, "ensure_notification_registration") as register, patch.object(windows, "_powershell") as run:
            windows.show_notification(Path("."), [])
        register.assert_not_called()
        run.assert_not_called()

    def test_finished_scan_toast_reports_the_summary(self):
        root = ET.fromstring(windows._toast_xml([], summary="Dò xong 1962 bộ; thêm 0 bộ trên nguồn."))
        text = root.findall("visual/binding/text")
        self.assertEqual((text[0].text, text[1].text), ("Hongguo: quét xong", "Dò xong 1962 bộ; thêm 0 bộ trên nguồn."))
        self.assertEqual(root.attrib["launch"], windows.ACTIVATION_URI)
        with patch.object(windows, "ensure_notification_registration"), \
                patch.object(windows, "_powershell", return_value="accepted") as run:
            windows.show_notification(Path("."), [], summary="Dò xong.")
        self.assertIn("$toast.Tag = 'scan'", run.call_args.args[0])

    def test_powershell_uses_guarded_stdin_and_surfaces_errors(self):
        result = subprocess.CompletedProcess([], 0, "accepted\n", "")
        with patch.object(windows.subprocess, "run", return_value=result) as run:
            self.assertEqual(windows._powershell("Write-Output 'accepted'"), "accepted")
        args, kwargs = run.call_args
        self.assertEqual(args[0][-2:], ["-Command", "-"])
        self.assertNotIn("-EncodedCommand", args[0])
        self.assertIn("try {", kwargs["input"])
        self.assertIn("exit 1", kwargs["input"])
        with patch.object(windows.subprocess, "run", return_value=subprocess.CompletedProcess([], 1, "", "notifications disabled")):
            with self.assertRaisesRegex(RuntimeError, "notifications disabled"):
                windows._powershell("throw 'notifications disabled'")


if __name__ == "__main__":
    unittest.main()
