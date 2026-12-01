from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import Mock

from main import open_notification_results


class NotificationOpeningTests(TestCase):
    """The old Hongguo tabs were retired; any notification link opens the remaining Hongguo tab."""

    def test_any_link_opens_the_hg_tab(self):
        for request in ({"view": "auto"}, {"view": "updates", "event_keys": ["season:x:5"]},
                        {"view": "movies", "series_ids": ["456"]}, {"view": "hot"}):
            app = SimpleNamespace(notebook=Mock(), hongguo_daily_panel=Mock())
            open_notification_results(app, request)
            app.notebook.select.assert_called_once_with(app.hongguo_daily_panel)

    def test_missing_tab_is_ignored(self):
        app = SimpleNamespace(notebook=Mock(), hongguo_daily_panel=None)
        open_notification_results(app, {"view": "auto"})
        app.notebook.select.assert_not_called()

    def test_update_notification_opens_saved_update_list_even_if_already_seen(self):
        from hongguo_daily_ui import MODE_SEASONS
        panel = Mock()
        app = SimpleNamespace(notebook=Mock(), hongguo_daily_panel=panel)
        open_notification_results(app, {"view": "updates"})
        panel.mode_var.set.assert_called_once_with(MODE_SEASONS)
        panel.show_seen_var.set.assert_called_once_with(True)
        panel.excluded_var.set.assert_called_once_with(False)
        panel._mode_changed.assert_called_once()
