"""Headless regression of the original shared workflow, without GUI dependencies."""
import tempfile
import threading
import unittest
from pathlib import Path
from tools.studio_model import Model, run_batch, Cancelled
from tools import tune_prompt_weights as core
DEMO = Path(__file__).resolve().parents[1] / 'examples' / 'weight_tuner.txt'


class ModelTests(unittest.TestCase):

    def test_workflow(self) -> None:
        m = Model()
        m.load(DEMO)
        base = m.source
        settings = (1000, 0, 'auto', True)

        def measure() -> None:
            r = run_batch(m.source, 1000, 0, 'auto', 2, True, lambda *_: None, threading.Event())
            self.assertEqual(r.success, 1000)
            m.accept(r, settings)
        measure()
        self.assertEqual(m.result.facts['outfit.formal'], 242)
        m.edit(0, {0: '1', 1: '5'})
        self.assertNotEqual(m.source, m.result.source)
        measure()
        self.assertEqual(m.result.facts['outfit.formal'], 833)
        self.assertEqual(m.baseline.facts['outfit.formal'], 242)
        self.assertEqual(m.previous.facts['outfit.formal'], 242)
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / 'tuned.txt'
            m.save(p)
            self.assertEqual(p.read_bytes(), m.source.encode())
            self.assertEqual(core.shape(core.lang.parse(base)), core.shape(core.lang.parse(m.source)))
        m.undo()
        self.assertEqual(m.source, base)

    def test_cancel(self) -> None:
        event = threading.Event()
        event.set()
        with self.assertRaises(Cancelled):
            run_batch(DEMO.read_text(), 1000, 0, 'auto', 1, True, lambda *_: None, event)
if __name__ == '__main__':
    unittest.main(verbosity=2)


def test_filter_selection() -> None:
    from tools.studio_model import filter_groups, group_name, visible_selection

    catalog = core.Catalog(DEMO.read_text(encoding='utf-8'))
    preferences = filter_groups(catalog, '', 'preference')
    assert preferences
    assert visible_selection(preferences, 0) == preferences[0]
    assert group_name(catalog.groups[preferences[0]]) == catalog.groups[preferences[0]].options[0].label
    assert visible_selection(preferences, preferences[-1]) == preferences[-1]
    assert filter_groups(catalog, 'no-such-group') == []
    assert visible_selection([], preferences[0]) is None
    assert filter_groups(catalog, '  OUTFIT.FORMAL  ') == [0]


def test_full_branch_labels() -> None:
    text = ' '.join(['a long branch description'] * 12)
    source = '{' + text + ' @2 | alternative}'
    catalog = core.Catalog(source)
    assert catalog.groups[0].options[0].label == text
    assert core.Catalog(catalog.edit(catalog.groups[0], {0: '3'})).groups[0].options[0].label == text
    from tools.studio_model import filter_groups
    assert filter_groups(catalog, text[-120:]) == [0]
