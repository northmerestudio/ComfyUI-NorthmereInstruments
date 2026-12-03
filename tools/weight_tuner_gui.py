#!/usr/bin/env python3
"""GTK4 weight editor for Dynamic Prompt."""
from __future__ import annotations

import argparse
import csv
import json
import os
import queue
import sys
import threading
import multiprocessing as mp
from collections.abc import Callable, Sequence
from typing import TypeAlias
from pathlib import Path
try:
    import gi
    gi.require_version('Gtk', '4.0')
    gi.require_version('Adw', '1')
    from gi.repository import Gtk, Adw, Gio, GLib, GObject, Gdk, Pango
except (ImportError, ValueError) as exc:
    raise SystemExit('GTK4, libadwaita and PyGObject are required. See README.md.\n' + str(exc)) from exc
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from tools import tune_prompt_weights as core
from tools.studio_model import (Cancelled, Model, filter_groups, group_name, percent, run_batch,
                                visible_selection, weight_string)
RowKey: TypeAlias = int | str
RowValues: TypeAlias = Sequence[str | int]
Callback: TypeAlias = Callable[[], None]
THEMES = ('System', 'Light', 'Dark')
THEME_VALUES = (Adw.ColorScheme.DEFAULT, Adw.ColorScheme.FORCE_LIGHT, Adw.ColorScheme.FORCE_DARK)
CONFIG = Path(os.environ.get('XDG_CONFIG_HOME', str(Path.home() / '.config'))) / 'northmere-weight-studio' / 'appearance.json'
CSS = b"""
.studio-cell { min-height: 44px; padding: 4px 10px; }
.metric { padding: 12px 16px; }
.chart-row { min-height: 42px; padding: 4px 8px; }
.comparison-bar { opacity: 0.55; }
"""


def box(vertical: bool = False, spacing: int = 8, margin: int = 0) -> Gtk.Box:
    b = Gtk.Box(orientation=Gtk.Orientation.VERTICAL if vertical else Gtk.Orientation.HORIZONTAL, spacing=spacing)
    for side in ('top', 'bottom', 'start', 'end'):
        getattr(b, 'set_margin_' + side)(margin)
    return b


def label(text: str = '', style: str | None = None, expand: bool = False, wrap: bool = False) -> Gtk.Label:
    w = Gtk.Label(label=text, xalign=0)
    w.set_hexpand(expand)
    if style:
        w.add_css_class(style)
    if wrap:
        w.set_wrap(True)
        w.set_wrap_mode(Pango.WrapMode.WORD_CHAR)
    else:
        w.set_ellipsize(Pango.EllipsizeMode.END)
    return w


def button(text: str, fn: Callback, primary: bool = False) -> Gtk.Button:
    b = Gtk.Button(label=text)
    b.connect('clicked', lambda *_: fn())
    if primary:
        b.add_css_class('suggested-action')
    return b


def dropdown(values: Sequence[str]) -> Gtk.DropDown:
    return Gtk.DropDown.new_from_strings(list(values))


def selected(w: Gtk.DropDown) -> str:
    return w.get_selected_item().get_string()


def entry(text: str = '', width: int = 10) -> Gtk.Entry:
    e = Gtk.Entry()
    e.set_text(text)
    e.set_width_chars(width)
    return e


def search_entry(placeholder: str) -> Gtk.SearchEntry:
    w = Gtk.SearchEntry()
    if w.find_property('placeholder-text'):
        w.set_property('placeholder-text', placeholder)
    w.set_tooltip_text(placeholder)
    return w


def scrolled(child: Gtk.Widget) -> Gtk.ScrolledWindow:
    s = Gtk.ScrolledWindow()
    s.set_policy(Gtk.PolicyType.AUTOMATIC, Gtk.PolicyType.AUTOMATIC)
    s.set_hexpand(True)
    s.set_vexpand(True)
    s.set_child(child)
    return s


class Row(GObject.Object):

    def __init__(self, key: RowKey, values: RowValues) -> None:
        super().__init__()
        self.key = key
        self.values = tuple(map(str, values))


class Table:
    """Native virtualized column view. All row content uses theme colors."""

    def __init__(self, headings: Sequence[str], widths: Sequence[int], change: Callback | None = None, activate: Callback | None = None, *, left_columns: Sequence[int] = (0,), wrap_first: bool = False) -> None:
        self.store = Gio.ListStore.new(Row)
        self.selection = Gtk.SingleSelection.new(self.store)
        self.selection.set_autoselect(False)
        self.selection.set_can_unselect(True)
        self.view = Gtk.ColumnView.new(self.selection)
        self.view.set_show_row_separators(True)
        self.view.set_show_column_separators(False)
        self.view.add_css_class('data-table')
        self.view.set_single_click_activate(False)
        self.updating = False
        self.columns: list[Gtk.ColumnViewColumn] = []
        for i, (name, width) in enumerate(zip(headings, widths)):
            factory = Gtk.SignalListItemFactory()

            def setup(f: Gtk.SignalListItemFactory, item: Gtk.ListItem, i: int = i) -> None:
                cell = label()
                cell.add_css_class('studio-cell')
                cell.set_size_request(-1, 44)
                if i not in left_columns:
                    cell.set_xalign(1)
                if i == 0 and wrap_first:
                    cell.set_ellipsize(Pango.EllipsizeMode.NONE)
                    cell.set_wrap(True)
                    cell.set_wrap_mode(Pango.WrapMode.WORD_CHAR)
                    cell.set_max_width_chars(32)
                item.set_child(cell)

            def bind(f: Gtk.SignalListItemFactory, item: Gtk.ListItem, i: int = i) -> None:
                row = item.get_item()
                cell = item.get_child()
                cell.set_label(row.values[i])
                cell.set_tooltip_text(row.values[i])
            factory.connect('setup', setup)
            factory.connect('bind', bind)
            col = Gtk.ColumnViewColumn.new(name, factory)
            col.set_fixed_width(width)
            col.set_resizable(True)
            col.set_expand(i == 0)
            self.view.append_column(col)
            self.columns.append(col)
        if change:
            self.selection.connect('notify::selected-item', lambda *_: None if self.updating else change())
        if activate:
            self.view.connect('activate', lambda _, pos: activate())
        self.widget = scrolled(self.view)
        self.widget.add_css_class('card')

    def key(self) -> RowKey | None:
        r = self.selection.get_selected_item()
        return r.key if r is not None else None

    def select(self, key: RowKey | None) -> None:
        self.selection.set_selected(next((i for i in range(self.store.get_n_items()) if self.store.get_item(i).key == key), Gtk.INVALID_LIST_POSITION))

    def replace(self, rows: Sequence[tuple[RowKey, RowValues]], keep: RowKey | None = None) -> None:
        self.updating = True
        try:
            self.store.splice(0, self.store.get_n_items(), [Row(k, v) for k, v in rows])
            self.select(keep)
        finally:
            self.updating = False


class Studio(Adw.ApplicationWindow):

    def __init__(self, app: Adw.Application, path: str | Path | None = None) -> None:
        super().__init__(application=app)
        self.set_title('Dynamic Prompt Weights')
        self.set_default_size(1440, 940)
        self.set_size_request(1040, 740)
        self.m = Model()
        self.running = False
        self.cancel = threading.Event()
        self.events: queue.Queue[tuple[str, object]] = queue.Queue()
        self.focus: int | None = None
        self.close_pending = False
        self.allow_close = False
        self.dialogs: set[Gtk.Window | Gtk.NativeDialog] = set()
        self.build()
        self.connect('close-request', self.close_requested)
        self.poll_id = GLib.timeout_add(100, self.poll)
        for name, fn, accel in [('open', self.open, '<Control>o'), ('save', self.save, '<Control>s'), ('undo', self.undo, '<Control>z')]:
            action = Gio.SimpleAction.new(name, None)
            action.connect('activate', lambda *_, fn=fn: fn())
            self.add_action(action)
            app.set_accels_for_action('win.' + name, [accel])
        if path:
            self.load(path)
        self.refresh()

    def build(self) -> None:
        outer = box(True, 0)
        self.set_content(outer)
        header = Adw.HeaderBar()
        self.window_title = Adw.WindowTitle(title='Dynamic Prompt Weights')
        header.set_title_widget(self.window_title)
        outer.append(header)
        self.open_b = button('Open…', self.open)
        self.save_b = button('Save As…', self.save)
        self.undo_b = button('Undo', self.undo)
        for b in (self.open_b, self.save_b, self.undo_b):
            header.pack_start(b)
        appearance = box()
        appearance.append(Gtk.Image.new_from_icon_name('preferences-desktop-appearance-symbolic'))
        self.theme = dropdown(THEMES)
        appearance.append(self.theme)
        header.pack_end(appearance)
        self.theme.set_tooltip_text('Appearance: system, light or dark')
        try:
            theme = json.loads(CONFIG.read_text()).get('theme', 'System')
        except (OSError, ValueError, AttributeError):
            theme = 'System'
        self.theme.set_selected(THEMES.index(theme) if theme in THEMES else 0)
        self.set_theme(False)
        self.theme.connect('notify::selected', lambda *_: self.set_theme(True))
        main = box(True, 12, 16)
        main.set_vexpand(True)
        outer.append(main)
        controls = box(spacing=10)
        main.append(controls)
        self.config_widgets = []
        self.count = entry('1000', 7)
        self.seed = entry('0', 12)
        self.jobs = entry(str(min(4, os.cpu_count() or 1)), 4)
        self.mode = dropdown(('auto', 'exact', 'approximate'))
        self.branches = Gtk.CheckButton(label='Track branches', active=True)
        self.branches.set_tooltip_text('Count individual choice branches, including untagged branches.')
        for name, w in [('Samples', self.count), ('First seed', self.seed), ('Workers', self.jobs), ('Mode', self.mode)]:
            pair = box(True, 4)
            pair.append(label(name, 'dim-label'))
            pair.append(w)
            controls.append(pair)
            self.config_widgets.append(w)
        self.config_widgets.append(self.branches)
        self.branches.set_valign(Gtk.Align.END)
        controls.append(self.branches)
        spacer = box()
        spacer.set_hexpand(True)
        controls.append(spacer)
        self.run_b = button('Run test', self.run, True)
        self.stop_b = button('Stop', self.stop)
        for b in (self.run_b, self.stop_b):
            b.set_valign(Gtk.Align.END)
            controls.append(b)
        metrics = Gtk.Box(homogeneous=True, spacing=10)
        main.append(metrics)
        self.metric = {}
        for key, title in [('success', 'Successful seeds'), ('fail', 'Failed seeds'), ('groups', 'Choices / facts'), ('mode', 'Sampler / time')]:
            card = box(True, 5)
            card.add_css_class('card')
            card.add_css_class('metric')
            card.append(label(title, 'dim-label'))
            self.metric[key] = label('—', 'title-2')
            card.append(self.metric[key])
            metrics.append(card)
        pane = Gtk.Paned(orientation=Gtk.Orientation.HORIZONTAL)
        pane.set_vexpand(True)
        pane.set_position(350)
        main.append(pane)
        left = box(True, 8)
        left.set_size_request(260, -1)
        left.set_margin_end(12)
        pane.set_start_child(left)
        pane.set_resize_start_child(False)
        pane.set_shrink_start_child(False)
        left.append(label('Choices', 'title-3'))
        self.query = search_entry('Search choices')
        left.append(self.query)
        self.kind = dropdown(('All groups', 'Choices', 'Shared decisions', 'Preferences'))
        left.append(self.kind)
        self.groups = Table(('Name',), (270,), self.select_group, wrap_first=True)
        left.append(self.groups.widget)
        self.group_note = label('0 groups', 'dim-label')
        left.append(self.group_note)
        right = box(True, 10)
        right.set_margin_start(10)
        pane.set_end_child(right)
        pane.set_resize_end_child(True)
        self.stack = Gtk.Stack(transition_type=Gtk.StackTransitionType.NONE)
        self.stack.set_vexpand(True)
        switch = Gtk.StackSwitcher(stack=self.stack)
        right.append(switch)
        right.append(self.stack)
        dist = box(True, 10)
        self.stack.add_titled(dist, 'distribution', 'Weights')
        self.group_title = label('No selection', 'title-2')
        dist.append(self.group_title)
        self.detail = label('', 'dim-label', wrap=True)
        dist.append(self.detail)
        line = box()
        line.append(label('Compare to'))
        self.compare = dropdown(('Baseline', 'Previous run'))
        line.append(self.compare)
        self.pin_b = button('Set baseline', self.pin)
        line.append(self.pin_b)
        self.export_b = button('Export CSV…', self.export)
        line.append(self.export_b)
        dist.append(line)
        edit = box()
        edit.append(label('Weight'))
        self.weight = entry('', 9)
        edit.append(self.weight)
        self.apply_b = button('Apply', self.apply)
        edit.append(self.apply_b)
        self.bulk_b = button('Edit all…', self.bulk)
        edit.append(self.bulk_b)
        dist.append(edit)
        self.weight.connect('activate', lambda *_: self.apply())
        self.options = Table(('Branch', 'Weight', 'Nominal', 'Hits', 'Rate', 'Draws', 'Δ hits'), (280, 94, 94, 88, 94, 88, 94), self.select_option, lambda: self.weight.grab_focus(), wrap_first=True)
        self.options.view.set_tooltip_text('Hits: seeds containing the branch. Draws: total selections.\nDouble-click a branch to edit its weight.')
        split = Gtk.Paned(orientation=Gtk.Orientation.VERTICAL)
        split.set_vexpand(True)
        split.set_position(340)
        split.set_start_child(self.options.widget)
        split.set_resize_start_child(True)
        split.set_shrink_start_child(False)
        dist.append(split)
        chart_area = box(True, 6)
        chart_area.append(label('Distribution', 'heading'))
        self.chart = box(True, 4)
        self.chart_scroll = scrolled(self.chart)
        self.chart_scroll.set_min_content_height(110)
        chart_area.append(self.chart_scroll)
        split.set_end_child(chart_area)
        split.set_resize_end_child(True)
        split.set_shrink_end_child(False)
        self.options.widget.set_min_content_height(150)
        facts = box(True, 10)
        self.stack.add_titled(facts, 'facts', 'Facts')
        self.fq = search_entry('Search facts')
        facts.append(self.fq)
        line = box()
        line.append(label('Expression'))
        self.expr = entry('', 20)
        self.expr.set_hexpand(True)
        line.append(self.expr)
        line.append(button('Count', self.count_expr))
        facts.append(line)
        self.fact_status = label('No completed test', 'dim-label')
        facts.append(self.fact_status)
        self.expr_result = label('', 'dim-label', wrap=True)
        facts.append(self.expr_result)
        self.facts = Table(('Fact', 'Hits', 'Rate', 'Δ hits'), (370, 90, 90, 90), activate=self.jump_fact)
        facts.append(self.facts.widget)
        diagnostics = box(True)
        self.stack.add_titled(diagnostics, 'diagnostics', 'Diagnostics')
        self.diag = Gtk.TextView(editable=False, monospace=True, wrap_mode=Gtk.WrapMode.WORD_CHAR)
        self.diag.set_top_margin(12)
        self.diag.set_left_margin(12)
        diagnostics.append(scrolled(self.diag))
        self.progress = Gtk.ProgressBar(show_text=False)
        self.progress.set_visible(False)
        main.append(self.progress)
        self.status = label('Ready', 'dim-label', wrap=True)
        main.append(self.status)
        self.query.connect('search-changed', lambda *_: self.populate_groups())
        self.kind.connect('notify::selected', lambda *_: self.populate_groups())
        self.compare.connect('notify::selected', lambda *_: (self.refresh_results(), self.refresh_facts()))
        self.fq.connect('search-changed', lambda *_: self.refresh_facts())
        self.expr.connect('activate', lambda *_: self.count_expr())

    def set_theme(self, persist: bool) -> None:
        i = self.theme.get_selected()
        Adw.StyleManager.get_default().set_color_scheme(THEME_VALUES[i])
        if persist:
            try:
                CONFIG.parent.mkdir(parents=True, exist_ok=True)
                CONFIG.write_text(json.dumps({'theme': THEMES[i]}) + '\n')
            except OSError as e:
                self.status.set_label('Appearance applied; could not save preference: ' + str(e))

    def confirm(self, title: str, text: str, callback: Callback, parent: Gtk.Window | None = None) -> None:
        d = Gtk.MessageDialog(transient_for=parent or self, modal=True, text=title, secondary_text=text, buttons=Gtk.ButtonsType.YES_NO)
        self.dialogs.add(d)

        def finish(_: Gtk.MessageDialog, response: int) -> None:
            self.dialogs.discard(d)
            d.destroy()
            if response == Gtk.ResponseType.YES:
                callback()
        d.connect('response', finish)
        d.present()

    def error(self, e: Exception | str, parent: Gtk.Window | None = None) -> None:
        d = Gtk.MessageDialog(transient_for=parent or self, modal=True, text='Dynamic Prompt Weights', secondary_text=str(e), buttons=Gtk.ButtonsType.CLOSE)
        self.dialogs.add(d)
        d.connect('response', lambda *_: (self.dialogs.discard(d), d.destroy()))
        d.present()

    def chooser(self, action: Gtk.FileChooserAction, title: str, callback: Callable[[str], None], name: str | None = None, extension: str = 'txt') -> None:
        d = Gtk.FileChooserNative.new(title, self, action, 'Save' if action == Gtk.FileChooserAction.SAVE else 'Open', 'Cancel')
        self.dialogs.add(d)
        f = Gtk.FileFilter()
        f.set_name(extension.upper() + ' files')
        f.add_pattern('*.' + extension)
        d.add_filter(f)
        allfiles = Gtk.FileFilter()
        allfiles.set_name('All files')
        allfiles.add_pattern('*')
        d.add_filter(allfiles)
        if self.m.path:
            d.set_current_folder(Gio.File.new_for_path(str(self.m.path.parent)))
        if name:
            d.set_current_name(name)

        def finish(_: Gtk.FileChooserNative, response: int) -> None:
            path = d.get_file().get_path() if response == Gtk.ResponseType.ACCEPT and d.get_file() else None
            self.dialogs.discard(d)
            d.destroy()
            if path:
                callback(path)
        d.connect('response', finish)
        d.show()

    def discard(self, callback: Callback) -> None:
        if self.m.source == self.m.saved:
            callback()
        else:
            self.confirm('Unsaved weights', 'Discard unsaved weight edits?', callback)

    def open(self) -> None:
        if not self.running:
            self.discard(lambda: self.chooser(Gtk.FileChooserAction.OPEN, 'Open Dynamic Prompt', self.load))

    def load(self, path: str | Path) -> None:
        try:
            self.m.load(path)
        except Exception as e:
            self.error(e)
            return
        self.focus = None
        self.query.set_text('')
        self.kind.set_selected(0)
        self.progress.set_fraction(0)
        self.populate_groups()
        self.refresh()
        self.status.set_label('Opened ' + self.m.path.name)

    def populate_groups(self) -> None:
        catalog = self.m.catalog
        if catalog is None:
            self.groups.replace([])
            self.focus = None
            self.refresh_results()
            return
        kind = selected(self.kind)
        allowed = {'Choices': 'choice', 'Shared decisions': 'decision', 'Preferences': 'preference'}
        indices = filter_groups(catalog, self.query.get_text(), allowed.get(kind))
        rows = [(i, (group_name(catalog.groups[i]),)) for i in indices]
        focus = visible_selection(indices, self.focus)
        if self.focus != focus:
            self.focus = focus
            self.options.replace([])
        self.groups.replace(rows, self.focus)
        self.group_note.set_label(f'{len(rows)} / {len(catalog.groups)}')
        self.refresh_results()

    def select_group(self) -> None:
        key = self.groups.key()
        self.focus = key if isinstance(key, int) else None
        self.options.replace([])
        self.refresh_results()

    def select_option(self) -> None:
        j = self.options.key()
        self.apply_b.set_sensitive(False)
        self.weight.set_sensitive(False)
        self.weight.set_text('')
        if isinstance(j, int) and self.focus is not None and self.m.catalog is not None:
            o = self.m.catalog.groups[self.focus].options[j]
            self.weight.set_text(weight_string(o.weight))
            self.weight.set_sensitive(o.editable and (not self.running))
            self.apply_b.set_sensitive(o.editable and (not self.running))

    def apply(self) -> None:
        key = self.options.key()
        if not self.running and self.focus is not None and isinstance(key, int):
            self.edit({key: self.weight.get_text().strip()})

    def edit(self, changes: dict[int, str]) -> None:
        if self.focus is None or self.running:
            return
        try:
            self.m.edit(self.focus, changes)
        except Exception as e:
            self.error(e)
            return
        self.populate_groups()
        self.refresh()
        self.status.set_label('Weights changed. Run test to update counts.')

    def bulk(self) -> None:
        if self.running or self.focus is None:
            return
        index = self.focus
        g = self.m.catalog.groups[index]
        d = Adw.Window(transient_for=self, modal=True, title='Edit weights — ' + g.key)
        d.set_default_size(780, 600)
        self.dialogs.add(d)
        outer = box(True, 12, 16)
        d.set_content(outer)
        body = box(True, 6)
        outer.append(scrolled(body))
        entries = {}
        for i, o in enumerate(g.options):
            row = box()
            row.set_size_request(-1, 48)
            row.append(label(f'{i + 1}. {o.label}', expand=True, wrap=True))
            e = entry(weight_string(o.weight), 10)
            e.set_sensitive(o.editable)
            row.append(e)
            body.append(row)
            if o.editable:
                entries[i] = e

        def commit() -> None:
            try:
                self.m.edit(index, {i: e.get_text().strip() for i, e in entries.items()})
            except Exception as e:
                self.error(e, d)
                return
            d.close()
            self.populate_groups()
            self.refresh()
            self.status.set_label('Weights changed. Run test to update counts.')
        foot = box()
        foot.append(button('Cancel', d.close))
        foot.append(button('Apply weights', commit, True))
        outer.append(foot)
        d.connect('close-request', lambda *_: (self.dialogs.discard(d), False)[1])
        d.present()

    def undo(self) -> None:
        if not self.running:
            self.m.undo()
            self.populate_groups()
            self.refresh()
            self.status.set_label('Undo complete.')

    def settings(self) -> tuple[int, int, str, int, bool]:
        n, s, j = (int(self.count.get_text()), int(self.seed.get_text()), int(self.jobs.get_text()))
        if n < 1 or s < 0 or s + n > 2 ** 64 or (not 1 <= j <= 64):
            raise ValueError('Enter positive samples, a valid unsigned 64-bit seed range and 1–64 workers.')
        return (n, s, selected(self.mode), j, self.branches.get_active())

    def run(self) -> None:
        if self.running or not self.m.catalog:
            return
        try:
            n, s, mode, j, b = self.settings()
        except Exception as e:
            self.error(e)
            return
        self.running = True
        self.cancel.clear()
        self.progress.set_fraction(0)
        self.status.set_label('Starting…')
        self.refresh()
        source = self.m.source
        settings = (n, s, mode, b)

        def work() -> None:
            try:
                r = run_batch(source, n, s, mode, j, b, lambda k, v: self.events.put((k, v)), self.cancel)
                self.events.put(('done', (r, settings)))
            except Cancelled:
                self.events.put(('cancelled', None))
            except Exception as e:
                self.events.put(('error', str(e)))
        threading.Thread(target=work, daemon=True).start()

    def stop(self) -> None:
        if self.running:
            self.cancel.set()
            self.status.set_label('Stopping…')
            self.stop_b.set_sensitive(False)

    def poll(self) -> bool:
        try:
            while True:
                k, v = self.events.get_nowait()
                if k == 'phase':
                    self.status.set_label(v)
                elif k == 'progress':
                    done, n, fail, elapsed = v
                    self.progress.set_fraction(done / n)
                    self.status.set_label(f'{done:,} / {n:,} seeds · {fail:,} failed · {elapsed:.1f}s')
                else:
                    self.running = False
                    if k == 'done':
                        self.m.accept(*v)
                        self.progress.set_fraction(1)
                        self.status.set_label(f'Test completed: {v[0].success:,}/{v[0].count:,} successful.')
                    elif k == 'cancelled':
                        self.status.set_label('Stopped.')
                    else:
                        self.status.set_label('Test failed.')
                    self.refresh()
                    if self.close_pending:
                        self.allow_close = True
                        self.poll_id = 0
                        self.close()
                        return False
                    if k == 'error':
                        self.error(v)
        except queue.Empty:
            pass
        return True

    def tracked(self, g: core.Group) -> bool:
        return self.m.settings is not None and (self.m.settings[-1] or g.kind != 'choice')

    def refresh(self) -> None:
        m = self.m
        r = m.result
        loaded = m.catalog is not None
        self.window_title.set_title(m.path.name + (' *' if m.source != m.saved else '') if loaded else 'Dynamic Prompt Weights')
        self.window_title.set_tooltip_text(str(m.path) if loaded else None)
        self.progress.set_visible(self.running)
        for b, ok in [(self.open_b, not self.running), (self.save_b, loaded and (not self.running)), (self.undo_b, bool(m.history) and (not self.running)), (self.run_b, loaded and (not self.running)), (self.stop_b, self.running and (not self.cancel.is_set())), (self.pin_b, r is not None and (not self.running)), (self.export_b, r is not None)]:
            b.set_sensitive(ok)
        for w in self.config_widgets:
            w.set_sensitive(not self.running)
        self.metric['success'].set_label(f'{r.success:,} / {r.count:,}' if r else '—')
        self.metric['fail'].set_label(str(len(r.failures)) if r else '—')
        self.metric['groups'].set_label(f'{len(m.catalog.groups)} / {len(m.catalog.facts)}' if loaded else '—')
        self.metric['mode'].set_label((', '.join(r.modes) or 'No success') + f' / {r.elapsed:.1f}s' if r else '—')
        self.refresh_results()
        self.refresh_facts()
        self.refresh_diag()

    def refresh_results(self) -> None:
        m = self.m
        r = m.result
        prev = m.comparison(selected(self.compare))
        sel = self.options.key()
        self.apply_b.set_sensitive(False)
        self.bulk_b.set_sensitive(self.focus is not None and (not self.running))
        if self.focus is None or not m.catalog:
            self.options.replace([])
            self.group_title.set_label('No selection')
            self.detail.set_label('')
            self.select_option()
            self.draw_chart()
            return
        i = self.focus
        g = m.catalog.groups[i]
        self.group_title.set_label(group_name(g))
        self.group_title.set_tooltip_text(group_name(g))
        tracked = self.tracked(g)
        stale = ' · Counts from previous weights' if r and r.source != m.source else ''
        active = f' · active in {r.active[i]:,}/{r.success:,} seeds' if r and tracked else ''
        self.detail.set_label(f'{g.kind.title()} · line {g.line} · {len(g.options)} options' + active + stale + (' · branch tracking off' if r and (not tracked) else ''))
        total = sum((o.weight for o in g.options))
        rows = []
        for j, o in enumerate(g.options):
            h = r.hits[i, j] if r and tracked else None
            d = r.draws[i, j] if h is not None else None
            delta = f'{h - prev.hits[i, j]:+d}' if h is not None and prev else '—'
            nom = percent(o.weight, total) if g.kind != 'preference' else '—'
            rows.append((j, (o.label, weight_string(o.weight), nom, h if h is not None else '—', percent(h, r.success) if h is not None else '—', d if d is not None else '—', delta)))
        self.options.replace(rows, sel if isinstance(sel, int) and sel < len(rows) else 0 if rows else None)
        self.select_option()
        self.draw_chart()

    def draw_chart(self) -> None:
        while self.chart.get_first_child():
            self.chart.remove(self.chart.get_first_child())
        m = self.m
        r = m.result
        if self.focus is None or r is None or (not self.tracked(m.catalog.groups[self.focus])):
            self.chart.append(label('No results', 'dim-label'))
            return
        i = self.focus
        g = m.catalog.groups[i]
        prev = m.comparison(selected(self.compare))
        if prev is r:
            prev = None
        self.chart.append(label('Current / ' + selected(self.compare) if prev is not None else 'Current', 'dim-label'))
        order = sorted(range(len(g.options)), key=lambda j: r.hits[i, j], reverse=True)[:12]
        for j in order:
            row = box()
            row.add_css_class('chart-row')
            name = label(core.compact(g.options[j].label, 36))
            name.set_size_request(180, -1)
            row.append(name)
            bars = box(True, 4)
            bars.set_hexpand(True)
            bars.set_valign(Gtk.Align.CENTER)
            for is_comparison, rr in enumerate((r, prev)):
                if rr is None:
                    continue
                line = box()
                p = Gtk.ProgressBar()
                p.set_hexpand(True)
                p.set_fraction(rr.hits[i, j] / rr.success if rr.success else 0)
                if is_comparison:
                    p.add_css_class('comparison-bar')
                p.set_tooltip_text(('Current' if not is_comparison else selected(self.compare)) + ': ' + str(rr.hits[i, j]) + ' / ' + str(rr.success))
                line.append(p)
                num = label(percent(rr.hits[i, j], rr.success))
                num.set_size_request(65, -1)
                num.set_xalign(1)
                line.append(num)
                bars.append(line)
            row.append(bars)
            self.chart.append(row)
        if len(g.options) > len(order):
            self.chart.append(label(f'Top {len(order)} / {len(g.options)}', 'dim-label'))

    def refresh_facts(self) -> None:
        m = self.m
        r = m.result
        prev = m.comparison(selected(self.compare))
        q = self.fq.get_text().casefold()
        self.fact_status.set_label(('Counts from earlier weights — retest to refresh.' if r.source != m.source else f'Latest completed test: {r.success:,}/{r.count:,} successful seeds') if r else 'No completed test')
        rows = []
        if m.catalog:
            for f in sorted(m.catalog.facts | (set(r.facts) if r else set())):
                if q in f.casefold():
                    n = r.facts[f] if r else None
                    rows.append((f, (f, n if n is not None else '—', percent(n, r.success) if r else '—', f'{n - prev.facts[f]:+d}' if r and prev else '—')))
        self.facts.replace(rows, self.facts.key())

    def jump_fact(self) -> None:
        f = self.facts.key()
        if f:
            self.kind.set_selected(0)
            self.query.set_text(f)
            self.populate_groups()
            self.stack.set_visible_child_name('distribution')

    def count_expr(self) -> None:
        r = self.m.result
        if not r:
            self.expr_result.set_label('Run a test first.')
            return
        try:
            e = core.lang.parse_expr(self.expr.get_text())
            unknown = core.sampler._expr_names(e) - self.m.catalog.facts - set(r.facts)
            if unknown:
                raise ValueError('Unknown facts: ' + ', '.join(sorted(unknown)))
            n = sum((core.lang.eval_expr(e, p) for p in r.profiles))
            self.expr_result.set_label(f'{n:,} / {r.success:,} successful seeds ({percent(n, r.success)})' + (' · previous weights' if r.source != self.m.source else ''))
        except Exception as e:
            self.error(e)

    def refresh_diag(self) -> None:
        r = self.m.result
        text = f'Seeds: {r.seed}–{r.seed + r.count - 1}\nSuccessful: {r.success}\nFailed: {len(r.failures)}\nModes: {dict(r.modes)}\nElapsed: {r.elapsed:.2f}s\n\n' + ('Results are from earlier weights.\n\n' if r.source != self.m.source else '') + 'Tracking: ' + ('branch markers + facts; reference parity checked on representative seeds' if self.m.settings[-1] else 'unmodified AST, facts only') + '\n\n' + ('\n'.join((f'Seed {s}: {error}' for s, error in r.failures)) or 'No failed seeds.') if r else 'No results.'
        self.diag.get_buffer().set_text(text)

    def pin(self) -> None:
        self.m.pin()
        self.compare.set_selected(0)
        self.refresh_results()
        self.refresh_facts()
        self.status.set_label('Baseline set.')

    def save(self) -> None:
        if self.running or not self.m.catalog:
            return
        m = self.m
        r = m.result

        def choose() -> None:
            self.chooser(Gtk.FileChooserAction.SAVE, 'Save Dynamic Prompt', self.save_path, m.path.stem + '_tuned.txt')
        if r is None or r.source != m.source or r.failures:
            self.confirm('Save untested weights?', 'The current weights have not passed a complete test.', choose)
        else:
            choose()

    def save_path(self, p: str | Path) -> None:
        try:
            self.m.save(p)
            self.refresh()
            self.status.set_label('Saved ' + str(p))
        except Exception as e:
            self.error(e)

    def export(self) -> None:
        if self.m.result:
            self.chooser(Gtk.FileChooserAction.SAVE, 'Export statistics', self.export_path, 'weight_test_results.csv', 'csv')

    def export_path(self, p: str | Path) -> None:
        r = self.m.result
        try:
            cat = core.Catalog(r.source)
            prev = self.m.comparison(selected(self.compare))
            with open(p, 'w', encoding='utf-8-sig', newline='') as f:
                writer = csv.writer(f)
                writer.writerow(['kind', 'group', 'branch', 'weight_tested', 'hits', 'successful_seeds', 'attempted_seeds', 'draws', 'comparison_hits', 'first_seed', 'mode', 'tracking'])
                for i, g in enumerate(cat.groups):
                    tracked = self.tracked(g)
                    for j, o in enumerate(g.options):
                        writer.writerow([g.kind, g.key, j + 1, weight_string(o.weight), r.hits[i, j] if tracked else '', r.success, r.count, r.draws[i, j] if tracked else '', prev.hits[i, j] if tracked and prev else '', r.seed, self.m.settings[2], self.m.settings[-1]])
                for name in sorted(cat.facts | set(r.facts)):
                    writer.writerow(['fact', name, '', '', r.facts[name], r.success, r.count, '', prev.facts[name] if prev else '', r.seed, self.m.settings[2], self.m.settings[-1]])
            self.status.set_label('Exported measured results to ' + str(p))
        except Exception as e:
            self.error(e)

    def close_requested(self, *_: object) -> bool:
        if self.allow_close:
            if self.poll_id:
                GLib.source_remove(self.poll_id)
                self.poll_id = 0
            return False

        def finish() -> None:
            if self.running:

                def stop_close() -> None:
                    self.close_pending = True
                    self.stop()
                self.confirm('Test running', 'Stop the test and close after active samples finish?', stop_close)
            else:
                self.allow_close = True
                GLib.idle_add(lambda: (self.close(), False)[1])
        self.discard(finish)
        return True


class Application(Adw.Application):

    def __init__(self, path: str | Path | None = None) -> None:
        super().__init__(application_id='org.northmere.WeightStudio', flags=Gio.ApplicationFlags.NON_UNIQUE)
        self.path = path

    def do_activate(self) -> None:
        w = self.get_active_window()
        if not w:
            css = Gtk.CssProvider()
            css.load_from_data(CSS)
            Gtk.StyleContext.add_provider_for_display(Gdk.Display.get_default(), css, Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION)
            w = Studio(self, self.path)
        w.present()


def main() -> int:
    mp.freeze_support()
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument('prompt', nargs='?')
    args = p.parse_args()
    return Application(args.prompt).run([])
if __name__ == '__main__':
    raise SystemExit(main())
