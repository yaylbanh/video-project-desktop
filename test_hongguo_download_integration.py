"""Normal entry points prepare selected movies; an explicit missing action can enqueue."""
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from hongguo_daily_ui import HongguoDailyPanel
from main import ProjectManagerApp, open_download_request, resume_download_request


class DownloadIntegrationTests(unittest.TestCase):
    def test_movie_button_passes_all_selected_movies_with_scanned_count(self):
        movie = {"series_id": "123", "title": "Bộ phim", "episode_count": 695}
        callback = Mock()
        panel = SimpleNamespace(_selected=lambda: [movie, {"series_id": "456"}],
                                on_download=callback, progress_var=Mock())
        HongguoDailyPanel.download_selected_movie(panel)
        self.assertEqual([call.args[0] for call in callback.call_args_list], [movie, {"series_id": "456"}])
        self.assertIsNot(callback.call_args_list[0].args[0], movie)

    def test_no_selected_movie_does_not_open_an_old_selection(self):
        panel = SimpleNamespace(_selected=lambda: [], on_download=Mock(), progress_var=Mock())
        HongguoDailyPanel.download_selected_movie(panel)
        panel.on_download.assert_not_called()
        panel.progress_var.set.assert_called_once()

    def test_find_movie_entry_uses_query_without_requiring_scanned_selection(self):
        callback = Mock()
        panel = SimpleNamespace(on_download=callback, query_var=Mock())
        panel.query_var.get.return_value = "  大道为巅  "
        HongguoDailyPanel.find_movie_to_download(panel)
        callback.assert_called_once_with({"search_query": "大道为巅"})

    def test_open_download_selects_tab_and_only_loads_metadata(self):
        panel = Mock()
        app = SimpleNamespace(hongguo_download_panel=panel, notebook=Mock(), status_var=Mock())
        movie = {"series_id": "123", "episode_count": 695}
        ProjectManagerApp.open_hongguo_download(app, movie)
        app.notebook.select.assert_called_once_with(panel)
        panel.load_movie.assert_called_once_with(movie)
        panel.download_selected.assert_not_called()

    def test_command_line_only_opens_link_for_analysis(self):
        app = SimpleNamespace(open_hongguo_download=Mock(), status_var=Mock())
        self.assertTrue(open_download_request(app, ["--download-url", "https://novelquickapp.com/s/example/"]))
        app.open_hongguo_download.assert_called_once_with({"url": "https://novelquickapp.com/s/example/"})

    def test_incomplete_command_line_does_not_open_source(self):
        app = SimpleNamespace(open_hongguo_download=Mock(), status_var=Mock())
        for args in ([], ["--download-url"], ["--download-url", "--hongguo-tab"]):
            self.assertFalse(open_download_request(app, args))
        app.open_hongguo_download.assert_not_called()

    def test_explicit_resume_opens_queue_and_continues_without_adding_movies(self):
        panel = Mock()
        app = SimpleNamespace(hongguo_download_panel=panel, notebook=Mock())
        self.assertFalse(resume_download_request(app, ["--hongguo-tab"]))
        panel.start_queue.assert_not_called()
        self.assertTrue(resume_download_request(app, ["--resume-downloads"]))
        app.notebook.select.assert_called_once_with(panel)
        panel.start_queue.assert_called_once_with()
        panel.load_movie.assert_not_called()

    @patch("main.messagebox.askokcancel", return_value=False)
    def test_cancel_close_keeps_active_download_and_window(self, confirm):
        panel = Mock(busy=True)
        app = SimpleNamespace(_deleting_folders=False, hongguo_download_panel=panel, root=Mock())
        ProjectManagerApp._request_close(app)
        confirm.assert_called_once()
        panel.close.assert_not_called()
        app.root.destroy.assert_not_called()

    @patch("main.messagebox.askokcancel", return_value=True)
    def test_confirm_close_signals_download_before_destroy(self, confirm):
        calls = Mock()
        panel = Mock(busy=True)
        app = SimpleNamespace(_deleting_folders=False, hongguo_download_panel=panel, root=Mock())
        calls.attach_mock(panel.close, "cancel")
        calls.attach_mock(app.root.destroy, "destroy")
        ProjectManagerApp._request_close(app)
        self.assertEqual([call[0] for call in calls.mock_calls], ["cancel", "destroy"])

    @patch("main.messagebox.askokcancel")
    def test_idle_download_panel_closes_without_confirmation(self, confirm):
        panel = Mock(busy=False)
        app = SimpleNamespace(_deleting_folders=False, hongguo_download_panel=panel, root=Mock())
        ProjectManagerApp._request_close(app)
        confirm.assert_not_called()
        panel.close.assert_called_once()
        app.root.destroy.assert_called_once()


if __name__ == "__main__":
    unittest.main()
