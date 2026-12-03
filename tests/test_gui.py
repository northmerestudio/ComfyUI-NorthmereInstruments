"""Run on a GTK4 desktop or using xvfb-run. Tests actual widgets, not mocks."""
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch
import os
import pytest
gi = pytest.importorskip('gi')
try:
    gi.require_version('Gtk', '4.0')
    gi.require_version('Adw', '1')
except ValueError:
    pytest.skip('GTK4/libadwaita unavailable', allow_module_level=True)
if not (os.environ.get('DISPLAY') or os.environ.get('WAYLAND_DISPLAY')):
    pytest.skip('No graphical display', allow_module_level=True)
from tools import weight_tuner_gui as ui
from gi.repository import Adw, GLib, Gtk
from collections.abc import Iterator
DEMO = Path(__file__).resolve().parents[1] / 'examples' / 'weight_tuner.txt'


class GuiTests(unittest.TestCase):

    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        config = patch.object(ui, 'CONFIG', Path(self.temp.name) / 'appearance.json')
        config.start()
        self.addCleanup(config.stop)
        self.app = ui.Application(DEMO)
        self.app.register(None)
        self.app.activate()
        self.w = self.app.get_active_window()
        self.pump()
        self.w.jobs.set_text('2')
        self.w.groups.select(0)
        self.w.select_group()
        self.pump()

    def pump(self) -> None:
        c = GLib.MainContext.default()
        while c.pending():
            c.iteration(False)

    def wait(self) -> None:
        until = time.monotonic() + 45
        while self.w.running and time.monotonic() < until:
            self.pump()
            time.sleep(0.02)
        self.assertFalse(self.w.running)
        self.pump()

    def tearDown(self) -> None:
        if self.w.running:
            self.w.stop()
            self.wait()
        self.w.allow_close = True
        self.w.close()
        self.pump()
        self.app.quit()

    def test_theme_and_rows(self) -> None:
        w = self.w
        for i, theme in [(2, 'Dark'), (1, 'Light'), (0, 'System')]:
            w.theme.set_selected(i)
            self.pump()
            self.assertEqual(Adw.StyleManager.get_default().get_color_scheme(), ui.THEME_VALUES[i])
            self.assertIn(theme, ui.CONFIG.read_text())
            if i:
                self.assertEqual(Adw.StyleManager.get_default().get_dark(), i == 2)

        def walk(widget: Gtk.Widget) -> Iterator[Gtk.Widget]:
            yield widget
            child = widget.get_first_child()
            while child is not None:
                yield from walk(child)
                child = child.get_next_sibling()
        cells = [c for c in walk(w.options.view) if c.has_css_class('studio-cell')]
        self.assertTrue(cells)
        self.assertTrue(all((c.get_size_request()[1] >= 44 for c in cells)))

    def test_workflow(self) -> None:
        w = self.w
        w.run()
        self.wait()
        self.assertEqual(w.m.result.success, 1000)
        self.assertEqual(w.m.result.facts['outfit.formal'], 242)
        w.options.select(0)
        w.select_option()
        w.weight.set_text('1')
        w.apply()
        w.options.select(1)
        w.select_option()
        w.weight.set_text('5')
        w.apply()
        self.assertIn('previous weights', w.detail.get_label())
        w.run()
        self.wait()
        self.assertEqual(w.m.result.facts['outfit.formal'], 833)
        self.assertEqual(w.options.store.get_item(1).values[-1], '+591')
        w.expr.set_text('outfit.formal')
        w.count_expr()
        self.assertIn('833 / 1,000', w.expr_result.get_label())
        dest = Path(self.temp.name) / 'tuned.txt'
        csv = Path(self.temp.name) / 'results.csv'
        w.save_path(dest)
        w.export_path(csv)
        self.assertEqual(dest.read_bytes(), w.m.source.encode())
        self.assertIn('outfit.formal', csv.read_text())
        w.undo()
        self.assertIn('formal @1', w.m.source)
        w.query.set_text('light')
        w.populate_groups()
        self.assertEqual(w.groups.store.get_n_items(), 1)

    def test_filter_selection(self) -> None:
        w = self.w
        w.kind.set_selected(3)
        self.pump()
        self.assertEqual(w.m.catalog.groups[w.focus].kind, 'preference')
        self.assertEqual(w.groups.key(), w.focus)
        self.assertEqual(w.group_title.get_label(), w.m.catalog.groups[w.focus].options[0].label)
        w.query.set_text('no-matching-group')
        w.populate_groups()
        self.assertIsNone(w.focus)
        self.assertIsNone(w.groups.key())
        self.assertEqual(w.options.store.get_n_items(), 0)
        self.assertFalse(w.bulk_b.get_sensitive())
        w.query.set_text('')
        w.kind.set_selected(0)
        w.populate_groups()
        self.assertIsNotNone(w.focus)

    def test_cancel_and_facts_only(self) -> None:
        w = self.w
        w.jobs.set_text('1')
        w.count.set_text('100000')
        w.run()
        w.stop()
        self.wait()
        self.assertIsNone(w.m.result)
        w.count.set_text('50')
        w.branches.set_active(False)
        w.run()
        self.wait()
        self.assertEqual(w.m.result.success, 50)
        w.focus = 1
        w.refresh_results()
        self.assertIn('branch tracking off', w.detail.get_label())
if __name__ == '__main__':
    unittest.main(verbosity=2)
