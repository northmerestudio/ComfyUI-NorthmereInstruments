"""Weight editor labels."""
from pathlib import Path


def test_ui_copy() -> None:
    root = Path(__file__).resolve().parents[1]
    for name in ('weight_tuner_gui.py', 'studio_model.py'):
        source = (root / 'tools' / name).read_text(encoding='utf-8')
        assert '\u00b7' not in source
        assert '\u2026' not in source
        assert '\u2014' not in source
