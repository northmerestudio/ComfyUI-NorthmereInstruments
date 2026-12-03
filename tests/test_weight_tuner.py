"""Neutral regression tests, no ComfyUI dependencies required."""
from pathlib import Path
import tempfile
import unittest
from tools import tune_prompt_weights as t
DEMO = (Path(__file__).resolve().parents[1] / 'examples' / 'weight_tuner.txt').read_text(encoding='utf-8')


class TunerTests(unittest.TestCase):

    def test_exact_and_approximate_parity(self) -> None:
        for mode in ('auto', 'exact', 'approximate'):
            t.Engine(DEMO, mode).verify([0, 1, 42, 999, 2 ** 64 - 1])

    def test_1000_seed_retest(self) -> None:
        cat = t.Catalog(DEMO)
        before = t.measure(DEMO, 1000, 0, 'auto', 1, True, quiet=True)
        changed = cat.edit(cat.groups[0], {0: '1', 1: '5'})
        after = t.measure(changed, 1000, 0, 'auto', 1, True, quiet=True)
        self.assertEqual((before.success, after.success), (1000, 1000))
        self.assertEqual(before.facts['outfit.formal'], 242)
        self.assertEqual(after.facts['outfit.formal'], 833)
        self.assertEqual(before.hits[0, 1], before.facts['outfit.formal'])
        self.assertEqual(after.hits[0, 1], after.facts['outfit.formal'])
        self.assertEqual(sum((before.draws[4, i] for i in range(3))), 1000)
        print(f"1000-seed baseline/retest: formal {before.facts['outfit.formal']} -> {after.facts['outfit.formal']}")

    def test_source_spans_and_comment_preservation(self) -> None:
        source = '# Header comment with {ignored | ignored}\nchoose outfit = {casual | formal @2}\nlet scene = {\n  indoors => {studio | gallery @2} |\n# comment @7 {not | syntax}\n  outdoors => garden\n}\nprefer indoors * 2\n// ignore {test | test}\n$scene, ?outfit.formal{{a jacket | a coat}}, ${"literal | }"}.\n'
        cat = t.Catalog(source)
        self.assertEqual([g.key for g in cat.groups], ['outfit#1', 'scene#1', 'scene#2', 'preferences#1', '<body>#1'])
        result = cat.edit(cat.groups[2], {0: '4.5', 1: '1'})
        self.assertIn('{studio @4.5 | gallery @1}', result)
        self.assertIn('# comment @7 {not | syntax}', result)
        self.assertIn('// ignore {test | test}', result)
        c2 = t.Catalog(result)
        result = c2.edit(c2.groups[3], {0: '3.25'})
        self.assertIn('prefer indoors * 3.25', result)
        t.Engine(result).verify([0, 5, 21])
        self.assertEqual(t.shape(t.lang.parse(source)), t.shape(t.lang.parse(result)))

    def test_repeated_and_inactive_choices(self) -> None:
        source = 'choose outfit = {casual | formal}\nlet color = {blue | green}\n$color $color ?outfit.formal{{hat | scarf}}'
        r = t.measure(source, 100, 10, 'auto', 1, True, quiet=True)
        self.assertEqual(r.success, 100)
        self.assertEqual(r.draws[1, 0] + r.draws[1, 1], 200)
        self.assertEqual(r.active[1], 100)
        self.assertEqual(r.active[2], r.facts['outfit.formal'])
        self.assertEqual(r.draws[2, 0] + r.draws[2, 1], r.facts['outfit.formal'])

    def test_blank_and_tagged_branch(self) -> None:
        source = '{day => day | _ => }'
        c = t.Catalog(source)
        result = c.edit(c.groups[0], {1: '3'})
        t.Engine(result).verify([0, 2, 99])
        self.assertRaises(ValueError, t.Catalog('{red | }').edit, t.Catalog('{red | }').groups[0], {1: '2'})
        self.assertRaises(ValueError, c.edit, c.groups[0], {0: '0'})
        self.assertRaises(ValueError, c.edit, c.groups[0], {0: '-1'})

    def test_function_and_computed(self) -> None:
        source = 'fn color() = {blue | green}\n{${"text } | here"} | $color()} $color()'
        c = t.Catalog(source)
        self.assertEqual(len(c.groups), 2)
        s = c.edit(c.groups[0], {0: '2'})
        t.Engine(s).verify([0, 42, 99])

    def test_facts_only(self) -> None:
        r = t.measure(DEMO, 50, 0, 'approximate', 1, False, quiet=True)
        self.assertEqual(r.success, 50)
        self.assertEqual(r.hits[0, 1], r.facts['outfit.formal'])
        self.assertEqual(sum((r.draws[4, i] for i in range(3))), 0)
        self.assertEqual(r.facts['outdoors'] + r.facts['indoors'], 50)

    def test_parallel_reproducibility(self) -> None:
        a = t.measure(DEMO, 30, 0, 'approximate', 1, True, quiet=True)
        b = t.measure(DEMO, 30, 0, 'approximate', 2, True, quiet=True)
        self.assertEqual((a.facts, a.draws, a.hits, a.failures), (b.facts, b.draws, b.hits, b.failures))
if __name__ == '__main__':
    unittest.main(verbosity=2)
