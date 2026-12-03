#!/usr/bin/env python3
"""GTK4 weight editor for Dynamic Prompt."""
from __future__ import annotations

import argparse
import csv
import json
import multiprocessing as mp
import os
import queue
import sys
import threading
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import TypeAlias

try:
    import gi
    gi.require_version('Gtk', '4.0')
    gi.require_version('Adw', '1')
    from gi.repository import Gtk, Adw, Gio, GLib, GObject, Gdk, Pango
    if (Adw.get_major_version(), Adw.get_minor_version()) < (1, 2):
        raise ValueError('libadwaita 1.2 or newer is required')
except (ImportError, ValueError) as exc:
    raise SystemExit('GTK4, libadwaita and PyGObject are required. See README.md.\n' + str(exc)) from exc
if __package__ in (None, ''):
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from tools import tune_prompt_weights as core
from tools.studio_model import (Cancelled, Model, filter_groups, group_name, percent, run_batch,
                                visible_selection, weight_string)

RowKey: TypeAlias = int | str
RowValues: TypeAlias = Sequence[str | int]
Callback: TypeAlias = Callable[[], None]
RunEvent: TypeAlias = tuple[str, object]
THEMES = ('System', 'Light', 'Dark')
MODES = ('Automatic', 'Exact', 'Approximate')
MODE_VALUES = ('auto', 'exact', 'approximate')
THEME_VALUES = (Adw.ColorScheme.DEFAULT, Adw.ColorScheme.FORCE_LIGHT, Adw.ColorScheme.FORCE_DARK)
CONFIG = Path(os.environ.get('XDG_CONFIG_HOME', str(Path.home() / '.config'))) / 'northmere-weight-studio' / 'appearance.json'
CSS = b"""
.studio-cell { min-height: 44px; padding: 6px 10px; }
.chart-row { min-height: 44px; padding: 4px 8px; }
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
    item = w.get_selected_item()
    return item.get_string() if item is not None else ''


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


def cell_factory(index: int, *, left: bool, wrap: bool) -> Gtk.SignalListItemFactory:
    factory = Gtk.SignalListItemFactory()

    def setup(_: Gtk.SignalListItemFactory, item: Gtk.ListItem) -> None:
        cell = label(wrap=wrap)
        cell.add_css_class('studio-cell')
        cell.set_size_request(-1, 44)
        cell.set_xalign(0 if left else 1)
        if wrap:
            cell.set_max_width_chars(32)
        item.set_child(cell)

    def bind(_: Gtk.SignalListItemFactory, item: Gtk.ListItem) -> None:
        row = item.get_item()
        cell = item.get_child()
        cell.set_label(row.values[index])

    factory.connect('setup', setup)
    factory.connect('bind', bind)
    return factory


class Table:
    def __init__(self, headings: Sequence[str], widths: Sequence[int], change: Callback | None = None,
                 activate: Callback | None = None, *, left_columns: Sequence[int] = (0,),
                 wrap_first: bool = False, sidebar: bool = False) -> None:
        self.store = Gio.ListStore.new(Row)
        self.selection = Gtk.SingleSelection.new(self.store)
        self.selection.set_autoselect(False)
        self.selection.set_can_unselect(True)
        self.updating = False
        self.columns: list[Gtk.ColumnViewColumn] = []
        self.view: Gtk.ColumnView | Gtk.ListView
        if sidebar:
            self.view = Gtk.ListView.new(self.selection, cell_factory(0, left=True, wrap=True))
            self.view.add_css_class('navigation-sidebar')
        else:
            self.view = Gtk.ColumnView.new(self.selection)
            self.view.set_show_row_separators(True)
            self.view.add_css_class('data-table')
            for i, (name, width) in enumerate(zip(headings, widths)):
                factory = cell_factory(i, left=i in left_columns, wrap=i == 0 and wrap_first)
                column = Gtk.ColumnViewColumn.new(name, factory)
                if width > 0:
                    column.set_fixed_width(width)
                column.set_resizable(True)
                column.set_expand(i == 0)
                self.view.append_column(column)
                self.columns.append(column)
        self.view.set_single_click_activate(False)
        if change:
            self.selection.connect('notify::selected-item', lambda *_: None if self.updating else change())
        if activate:
            def activated(_: Gtk.Widget, position: int) -> None:
                self.selection.set_selected(position)
                activate()
            self.view.connect('activate', activated)
        self.widget = scrolled(self.view)
        self.widget.set_has_frame(not sidebar)
        if sidebar:
            self.widget.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)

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
        self.set_default_size(1280, 840)
        self.set_size_request(760, 560)
        self.m = Model()
        self.running = False
        self.cancel = threading.Event()
        self.events: queue.Queue[RunEvent] = queue.Queue()
        self.focus: int | None = None
        self.close_pending = False
        self.allow_close = False
        self.dialogs: set[Gtk.Window | Gtk.NativeDialog] = set()
        self.actions: dict[str, Gio.SimpleAction] = {}
        for name, fn, accel in (
            ('open', self.open, '<Control>o'), ('save', self.save, '<Control><Shift>s'),
            ('undo', self.undo, '<Control>z'), ('export', self.export, '<Control>e'),
            ('run', self.run, '<Control>Return'),
        ):
            action = Gio.SimpleAction.new(name, None)
            action.connect('activate', lambda *_, fn=fn: fn())
            self.add_action(action)
            self.actions[name] = action
            app.set_accels_for_action('win.' + name, [accel])
        app.set_accels_for_action('win.save', ['<Control><Shift>s', '<Control>s'])
        self.build()
        self.connect('close-request', self.close_requested)
        self.poll_id = GLib.timeout_add(100, self.poll)
        if path:
            self.load(path)
        self.refresh()

    def build(self) -> None:
        self.toasts = Adw.ToastOverlay()
        self.set_content(self.toasts)
        outer = box(True, 0)
        self.toasts.set_child(outer)
        header = Adw.HeaderBar()
        self.window_title = Adw.WindowTitle(title='Dynamic Prompt Weights')
        header.set_title_widget(self.window_title)
        outer.append(header)
        self.open_b = Gtk.Button(label='Open', action_name='win.open')
        self.open_b.set_tooltip_text('Open Prompt (Ctrl+O)')
        header.pack_start(self.open_b)
        self.save_b = Gtk.Button(label='Save As', action_name='win.save')
        self.save_b.set_tooltip_text('Save Prompt (Ctrl+Shift+S)')
        header.pack_start(self.save_b)
        self.undo_b = Gtk.Button(icon_name='edit-undo-symbolic', action_name='win.undo')
        self.undo_b.set_tooltip_text('Undo Weight Change (Ctrl+Z)')
        header.pack_start(self.undo_b)
        try:
            theme = json.loads(CONFIG.read_text()).get('theme', 'System')
        except (OSError, ValueError, AttributeError):
            theme = 'System'
        self.theme_action = Gio.SimpleAction.new_stateful(
            'appearance', GLib.VariantType.new('s'),
            GLib.Variant.new_string(theme if theme in THEMES else 'System'),
        )
        self.theme_action.connect('activate', self.change_theme)
        self.add_action(self.theme_action)
        self.set_theme(False)
        menu = Gio.Menu()
        appearance = Gio.Menu()
        for theme in THEMES:
            item = Gio.MenuItem.new(theme, None)
            item.set_action_and_target_value('win.appearance', GLib.Variant.new_string(theme))
            appearance.append_item(item)
        menu.append_submenu('Appearance', appearance)
        menu.append('Export CSV', 'win.export')
        menu_button = Gtk.MenuButton(icon_name='open-menu-symbolic', menu_model=menu)
        menu_button.set_tooltip_text('Main Menu')
        header.pack_end(menu_button)
        self.document_stack = Gtk.Stack()
        self.document_stack.set_vexpand(True)
        outer.append(self.document_stack)
        empty = Adw.StatusPage(title='Open a Dynamic Prompt', icon_name='document-open-symbolic')
        open_button = Gtk.Button(label='Open', action_name='win.open')
        open_button.set_halign(Gtk.Align.CENTER)
        open_button.add_css_class('suggested-action')
        empty.set_child(open_button)
        self.document_stack.add_named(empty, 'empty')
        main = box(True, 12, 16)
        main.set_vexpand(True)
        self.document_stack.add_named(main, 'document')
        controls = Gtk.FlowBox(selection_mode=Gtk.SelectionMode.NONE, activate_on_single_click=False,
                               homogeneous=False, column_spacing=12, row_spacing=6,
                               min_children_per_line=1, max_children_per_line=5)
        main.append(controls)
        self.config_widgets: list[Gtk.Widget] = []
        self.count = entry('1000', 7)
        self.seed = entry('0', 20)
        self.jobs = entry(str(min(4, os.cpu_count() or 1)), 4)
        self.mode = dropdown(MODES)
        self.branches = Gtk.CheckButton(label='Track Branches', active=True)
        self.branches.set_tooltip_text('Count Untagged Choices')
        for numeric in (self.count, self.seed, self.jobs):
            numeric.set_input_purpose(Gtk.InputPurpose.DIGITS)
        for name, w in (('_Samples', self.count), ('First S_eed', self.seed),
                        ('_Workers', self.jobs), ('_Mode', self.mode)):
            pair = box(True, 4)
            control_label = label(name)
            control_label.set_use_underline(True)
            control_label.set_mnemonic_widget(w)
            pair.append(control_label)
            pair.append(w)
            controls.insert(pair, -1)
            self.config_widgets.append(w)
        self.config_widgets.append(self.branches)
        self.branches.set_valign(Gtk.Align.END)
        controls.insert(self.branches, -1)
        self.run_b = Gtk.Button(label='Run Test', action_name='win.run')
        self.run_b.add_css_class('suggested-action')
        self.run_b.set_tooltip_text('Run Test (Ctrl+Enter)')
        self.stop_b = button('Stop', self.stop)
        self.stop_b.set_tooltip_text('Stop Test')
        header.pack_end(self.run_b)
        header.pack_end(self.stop_b)
        summary = Gtk.FlowBox(selection_mode=Gtk.SelectionMode.NONE, activate_on_single_click=False,
                              homogeneous=False, column_spacing=16, row_spacing=4,
                              min_children_per_line=1, max_children_per_line=6)
        main.append(summary)
        self.metric: dict[str, Gtk.Label] = {}
        for key, title in (('success', 'Successful'), ('fail', 'Failed'), ('groups', 'Choices'),
                           ('facts', 'Facts'), ('mode', 'Sampler'), ('time', 'Time')):
            item = box(True, 4)
            item.append(label(title, 'dim-label'))
            self.metric[key] = label('')
            item.append(self.metric[key])
            summary.insert(item, -1)
        self.result_notice = label('', wrap=True)
        self.result_notice.add_css_class('warning')
        self.result_notice.set_visible(False)
        main.append(self.result_notice)
        self.stack = Adw.ViewStack()
        self.stack.set_vexpand(True)
        switch = Adw.ViewSwitcher(stack=self.stack, policy=Adw.ViewSwitcherPolicy.NARROW)
        switch.set_halign(Gtk.Align.CENTER)
        main.append(switch)
        main.append(self.stack)
        pane = Gtk.Paned(orientation=Gtk.Orientation.HORIZONTAL)
        pane.set_vexpand(True)
        pane.set_position(300)
        self.stack.add_titled_with_icon(pane, 'distribution', 'Weights', 'view-list-symbolic')
        left = box(True, 8)
        left.set_size_request(220, -1)
        left.set_margin_end(12)
        pane.set_start_child(left)
        pane.set_resize_start_child(False)
        pane.set_shrink_start_child(False)
        self.query = search_entry('Search choices')
        left.append(self.query)
        self.kind = dropdown(('All Groups', 'Choices', 'Shared Decisions', 'Preferences'))
        left.append(self.kind)
        self.groups = Table(('Group',), (0,), self.select_group, sidebar=True)
        left.append(self.groups.widget)
        self.group_note = label('', 'dim-label')
        left.append(self.group_note)
        right = box(True, 10)
        right.set_margin_start(10)
        pane.set_end_child(right)
        pane.set_resize_end_child(True)
        dist = right
        self.group_title = label('Open a prompt', 'title-2', wrap=True)
        dist.append(self.group_title)
        self.detail = label('', 'dim-label', wrap=True)
        dist.append(self.detail)
        line = box()
        line.append(label('Compare To'))
        self.compare = dropdown(('Baseline', 'Previous Run'))
        line.append(self.compare)
        self.pin_b = button('Set Baseline', self.pin)
        line.append(self.pin_b)
        dist.append(line)
        edit = box()
        weight_label = label('_Weight')
        weight_label.set_use_underline(True)
        edit.append(weight_label)
        self.weight = entry('', 10)
        self.weight.set_input_purpose(Gtk.InputPurpose.NUMBER)
        weight_label.set_mnemonic_widget(self.weight)
        edit.append(self.weight)
        self.apply_b = button('Apply', self.apply)
        edit.append(self.apply_b)
        self.bulk_b = button('Edit All Weights', self.bulk)
        edit.append(self.bulk_b)
        dist.append(edit)
        self.weight.connect('activate', lambda *_: self.apply())
        self.options = Table(('Branch', 'Weight', 'Nominal', 'Hits', 'Rate', 'Draws', 'Change'),
                             (260, 0, 0, 0, 0, 0, 0), self.select_option,
                             lambda: self.weight.grab_focus(), wrap_first=True)
        self.options.view.set_tooltip_text(
            'Hits count seeds containing a branch. Rate is based on successful seeds. '
            'Draws include repeated selections')
        self.options.widget.set_min_content_height(150)
        dist.append(self.options.widget)
        self.chart_expander = Gtk.Expander(label='Distribution')
        self.chart = box(True, 4)
        self.chart_scroll = scrolled(self.chart)
        self.chart_scroll.set_vexpand(False)
        self.chart_scroll.set_min_content_height(160)
        self.chart_scroll.set_max_content_height(240)
        self.chart_scroll.set_propagate_natural_height(True)
        self.chart_expander.set_child(self.chart_scroll)
        self.chart_expander.connect('notify::expanded', lambda *_: self.draw_chart())
        dist.append(self.chart_expander)
        facts = box(True, 10)
        self.stack.add_titled_with_icon(facts, 'facts', 'Facts', 'system-search-symbolic')
        self.fq = search_entry('Search facts')
        facts.append(self.fq)
        line = box()
        expression_label = label('_Expression')
        expression_label.set_use_underline(True)
        line.append(expression_label)
        self.expr = entry('', 20)
        self.expr.set_hexpand(True)
        expression_label.set_mnemonic_widget(self.expr)
        line.append(self.expr)
        line.append(button('Count', self.count_expr))
        facts.append(line)
        self.fact_status = label('No results', 'dim-label')
        facts.append(self.fact_status)
        self.expr_result = label('', 'dim-label', wrap=True)
        facts.append(self.expr_result)
        self.facts = Table(('Fact', 'Hits', 'Rate', 'Change'), (320, 0, 0, 0),
                           activate=self.jump_fact, wrap_first=True)
        facts.append(self.facts.widget)
        diagnostics = box(True)
        self.stack.add_titled_with_icon(diagnostics, 'diagnostics', 'Diagnostics', 'utilities-terminal-symbolic')
        self.diag = Gtk.TextView(editable=False, monospace=True, wrap_mode=Gtk.WrapMode.WORD_CHAR)
        self.diag.set_top_margin(12)
        self.diag.set_left_margin(12)
        self.diag.set_right_margin(12)
        self.diag.set_bottom_margin(12)
        diagnostics.append(scrolled(self.diag))
        self.progress = Gtk.ProgressBar(show_text=False)
        self.progress.set_visible(False)
        main.append(self.progress)
        self.status = label('', wrap=True)
        self.status.set_visible(False)
        main.append(self.status)
        self.query.connect('search-changed', lambda *_: self.populate_groups())
        self.query.connect('stop-search', lambda *_: self.query.set_text(''))
        self.fq.connect('stop-search', lambda *_: self.fq.set_text(''))
        self.kind.connect('notify::selected', lambda *_: self.populate_groups())
        self.compare.connect('notify::selected', lambda *_: (self.refresh_results(), self.refresh_facts()))
        self.fq.connect('search-changed', lambda *_: self.refresh_facts())
        self.expr.connect('activate', lambda *_: self.count_expr())

    def change_theme(self, action: Gio.SimpleAction, value: GLib.Variant) -> None:
        if value.get_string() in THEMES:
            action.set_state(value)
            self.set_theme(True)

    def set_theme(self, persist: bool) -> None:
        theme = self.theme_action.get_state().get_string()
        Adw.StyleManager.get_default().set_color_scheme(THEME_VALUES[THEMES.index(theme)])
        if persist:
            try:
                CONFIG.parent.mkdir(parents=True, exist_ok=True)
                CONFIG.write_text(json.dumps({'theme': theme}) + '\n')
            except OSError as error:
                self.error(error)

    def toast(self, text: str) -> None:
        self.toasts.add_toast(Adw.Toast.new(GLib.markup_escape_text(text)))

    def confirm(self, title: str, text: str, callback: Callback, *, accept: str,
                destructive: bool = False, parent: Gtk.Window | None = None) -> None:
        dialog = Adw.MessageDialog(transient_for=parent or self, modal=True, heading=title, body=text)
        dialog.add_response('cancel', 'Cancel')
        dialog.add_response('accept', accept)
        dialog.set_close_response('cancel')
        dialog.set_default_response('cancel' if destructive else 'accept')
        dialog.set_response_appearance('accept', Adw.ResponseAppearance.DESTRUCTIVE
                                       if destructive else Adw.ResponseAppearance.SUGGESTED)
        self.dialogs.add(dialog)

        def finish(_: Adw.MessageDialog, response: str) -> None:
            self.dialogs.discard(dialog)
            if response == 'accept':
                callback()
        dialog.connect('response', finish)
        dialog.present()

    def error(self, e: Exception | str, parent: Gtk.Window | None = None) -> None:
        dialog = Adw.MessageDialog(transient_for=parent or self, modal=True, heading='Error', body=str(e), body_use_markup=False)
        dialog.add_response('close', 'Close')
        dialog.set_close_response('close')
        dialog.set_default_response('close')
        self.dialogs.add(dialog)
        dialog.connect('response', lambda *_: self.dialogs.discard(dialog))
        dialog.present()

    def chooser(self, action: Gtk.FileChooserAction, title: str, callback: Callable[[str], None], name: str | None = None, extension: str = 'txt') -> None:
        d = Gtk.FileChooserNative.new(title, self, action, 'Save' if action == Gtk.FileChooserAction.SAVE else 'Open', 'Cancel')
        self.dialogs.add(d)
        d.set_modal(True)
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
            dialog = Adw.MessageDialog(transient_for=self, modal=True, heading='Save Changes?',
                                       body='The weights have unsaved changes')
            dialog.add_response('discard', 'Discard')
            dialog.add_response('cancel', 'Cancel')
            dialog.add_response('save', 'Save As')
            dialog.set_response_appearance('discard', Adw.ResponseAppearance.DESTRUCTIVE)
            dialog.set_response_appearance('save', Adw.ResponseAppearance.SUGGESTED)
            dialog.set_close_response('cancel')
            dialog.set_default_response('save')
            self.dialogs.add(dialog)

            def finish(_: Adw.MessageDialog, response: str) -> None:
                self.dialogs.discard(dialog)
                if response == 'discard':
                    callback()
                elif response == 'save':
                    self.save(callback)
            dialog.connect('response', finish)
            dialog.present()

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
        self.fq.set_text('')
        self.expr.set_text('')
        self.stack.set_visible_child_name('distribution')
        self.kind.set_selected(0)
        self.progress.set_fraction(0)
        self.populate_groups()
        self.refresh()

    def populate_groups(self) -> None:
        catalog = self.m.catalog
        if catalog is None:
            self.group_note.set_label('')
            self.groups.replace([])
            self.focus = None
            self.refresh_results()
            return
        kind = selected(self.kind)
        allowed = {'Choices': 'choice', 'Shared Decisions': 'decision', 'Preferences': 'preference'}
        indices = filter_groups(catalog, self.query.get_text(), allowed.get(kind))
        rows = [(i, (group_name(catalog.groups[i]),)) for i in indices]
        focus = visible_selection(indices, self.focus)
        if self.focus != focus:
            self.focus = focus
            self.options.replace([])
        self.groups.replace(rows, self.focus)
        self.group_note.set_label(f'{len(rows)} of {len(catalog.groups)} groups')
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
        if (not self.running and self.focus is not None and isinstance(key, int)
                and self.m.catalog is not None and self.m.catalog.groups[self.focus].options[key].editable):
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

    def bulk(self) -> None:
        if self.running or self.focus is None:
            return
        index = self.focus
        g = self.m.catalog.groups[index]
        d = Adw.Window(transient_for=self, modal=True, title='Edit Weights')
        d.set_default_size(780, 600)
        self.dialogs.add(d)
        outer = box(True, 0)
        d.set_content(outer)
        header = Adw.HeaderBar(show_start_title_buttons=False, show_end_title_buttons=False)
        header.set_title_widget(Adw.WindowTitle(title='Edit Weights', subtitle=group_name(g)))
        outer.append(header)
        body = box(True, 6, 12)
        outer.append(scrolled(body))
        entries: dict[int, Gtk.Entry] = {}
        for i, o in enumerate(g.options):
            row = box()
            row.set_size_request(-1, 48)
            branch_label = label(o.label, expand=True, wrap=True)
            row.append(branch_label)
            e = entry(weight_string(o.weight), 10)
            e.set_sensitive(o.editable)
            e.set_input_purpose(Gtk.InputPurpose.NUMBER)
            branch_label.set_mnemonic_widget(e)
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
        header.pack_start(button('Cancel', d.close))
        header.pack_end(button('Apply', commit, True))
        d.connect('close-request', lambda *_: (self.dialogs.discard(d), False)[1])
        d.present()

    def undo(self) -> None:
        if not self.running and self.m.history:
            self.m.undo()
            self.populate_groups()
            self.refresh()
            self.toast('Weight change undone')

    def settings(self) -> tuple[int, int, str, int, bool]:
        n, s, j = (int(self.count.get_text()), int(self.seed.get_text()), int(self.jobs.get_text()))
        if n < 1 or s < 0 or s + n > 2 ** 64 or (not 1 <= j <= 64):
            raise ValueError('Enter positive samples, a valid unsigned 64-bit seed range and 1–64 workers.')
        return n, s, MODE_VALUES[self.mode.get_selected()], j, self.branches.get_active()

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
        self.status.set_label('Starting')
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
            self.status.set_label('Stopping')
            self.stop_b.set_sensitive(False)

    def poll(self) -> bool:
        try:
            while True:
                k, v = self.events.get_nowait()
                if k == 'phase':
                    if not self.cancel.is_set():
                        self.status.set_label(str(v))
                elif k == 'progress':
                    done, n, fail, elapsed = v
                    self.progress.set_fraction(done / n)
                    if not self.cancel.is_set():
                        self.status.set_label(f'{done:,} of {n:,} seeds, {fail:,} failed ({elapsed:.1f} s)')
                else:
                    self.running = False
                    if k == 'done':
                        self.m.accept(*v)
                        self.progress.set_fraction(1)
                        self.toast(f'{v[0].success:,} of {v[0].count:,} seeds passed')
                    elif k == 'cancelled':
                        self.toast('Test stopped')
                    else:
                        self.toast('Test failed')
                    self.refresh()
                    if self.close_pending:
                        self.close_pending = False
                        self.close()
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
        self.document_stack.set_visible_child_name('document' if loaded else 'empty')
        self.window_title.set_title(m.path.name if loaded else 'Dynamic Prompt Weights')
        self.window_title.set_subtitle('Unsaved Changes' if loaded and m.source != m.saved else '')
        self.window_title.set_tooltip_text(str(m.path) if loaded else None)
        self.progress.set_visible(self.running)
        self.status.set_visible(self.running)
        for name, enabled in (('open', not self.running), ('save', loaded and not self.running),
                              ('undo', bool(m.history) and not self.running),
                              ('run', loaded and not self.running), ('export', r is not None)):
            self.actions[name].set_enabled(enabled)
        self.stop_b.set_visible(self.running)
        self.stop_b.set_sensitive(self.running and not self.cancel.is_set())
        self.run_b.set_visible(loaded and not self.running)
        self.pin_b.set_sensitive(r is not None and not self.running and r.source == m.source
                                 and m.baseline is not r)
        for w in self.config_widgets:
            w.set_sensitive(not self.running)
        self.metric['success'].set_label(f'{r.success:,} of {r.count:,}' if r else '')
        self.metric['fail'].set_label(str(len(r.failures)) if r else '')
        self.metric['groups'].set_label(str(len(m.catalog.groups)) if loaded else '')
        self.metric['facts'].set_label(str(len(m.catalog.facts)) if loaded else '')
        self.metric['mode'].set_label(', '.join(mode.title() for mode in r.modes) if r else '')
        self.metric['time'].set_label(f'{r.elapsed:.1f} s' if r else '')
        stale = r is not None and r.source != m.source
        self.result_notice.set_visible(stale)
        self.result_notice.set_label('Results are from previous weights')
        self.refresh_results()
        self.refresh_facts()
        self.refresh_diag()

    def refresh_results(self) -> None:
        m = self.m
        r = m.result
        prev = m.comparison(selected(self.compare))
        if prev is r:
            prev = None
        sel = self.options.key()
        self.apply_b.set_sensitive(False)
        self.bulk_b.set_sensitive(self.focus is not None and not self.running
                                  and m.catalog is not None
                                  and any(o.editable for o in m.catalog.groups[self.focus].options))
        if self.focus is None or not m.catalog:
            self.options.replace([])
            self.group_title.set_label('No matching groups' if m.catalog else 'Open a prompt')
            self.detail.set_label('')
            self.select_option()
            self.draw_chart()
            return
        i = self.focus
        g = m.catalog.groups[i]
        self.group_title.set_label(group_name(g))
        self.group_title.set_tooltip_text(group_name(g))
        tracked = self.tracked(g)
        kind = {'choice': 'Choice', 'decision': 'Shared decision', 'preference': 'Preference'}[g.kind]
        details = [f'{kind} (line {g.line})']
        if r and tracked:
            details.append(f'{r.active[i]:,} of {r.success:,} seeds')
        elif r:
            details.append('Branch tracking off')
        self.detail.set_label('\n'.join(details))
        total = sum((o.weight for o in g.options))
        rows = []
        for j, o in enumerate(g.options):
            h = r.hits[i, j] if r and tracked else None
            d = r.draws[i, j] if h is not None else None
            delta = f'{h - prev.hits[i, j]:+d}' if h is not None and prev else ''
            nom = percent(o.weight, total) if g.kind != 'preference' else ''
            rows.append((j, (o.label, weight_string(o.weight), nom, h if h is not None else '', percent(h, r.success) if h is not None else '', d if d is not None else '', delta)))
        self.options.replace(rows, sel if isinstance(sel, int) and sel < len(rows) else 0 if rows else None)
        self.select_option()
        self.draw_chart()

    def draw_chart(self) -> None:
        while self.chart.get_first_child():
            self.chart.remove(self.chart.get_first_child())
        m = self.m
        r = m.result
        if self.focus is None or r is None or (not self.tracked(m.catalog.groups[self.focus])):
            self.chart_expander.set_expanded(False)
            self.chart_expander.set_sensitive(False)
            return
        i = self.focus
        g = m.catalog.groups[i]
        prev = m.comparison(selected(self.compare))
        if prev is r:
            prev = None
        self.chart_expander.set_sensitive(True)
        if not self.chart_expander.get_expanded():
            return
        order = sorted(range(len(g.options)), key=lambda j: r.hits[i, j], reverse=True)[:12]
        for j in order:
            row = box()
            row.add_css_class('chart-row')
            name = label(g.options[j].label, wrap=True)
            name.set_size_request(180, -1)
            name.set_max_width_chars(32)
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
                series = label(selected(self.compare) if is_comparison else 'Current')
                series.set_size_request(104, -1)
                line.append(series)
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
            self.chart.append(label(f'{len(order)} most frequent of {len(g.options)} branches', wrap=True))

    def refresh_facts(self) -> None:
        m = self.m
        r = m.result
        prev = m.comparison(selected(self.compare))
        if prev is r:
            prev = None
        q = self.fq.get_text().casefold()
        self.fact_status.set_label('' if r else 'No results')
        self.fact_status.set_visible(r is None)
        self.expr_result.set_label('')
        self.expr_result.set_visible(False)
        rows = []
        if m.catalog:
            for f in sorted(m.catalog.facts | (set(r.facts) if r else set())):
                if q in f.casefold():
                    n = r.facts[f] if r else None
                    rows.append((f, (f, n if n is not None else '', percent(n, r.success) if r else '', f'{n - prev.facts[f]:+d}' if r and prev else '')))
        self.facts.replace(rows, self.facts.key())

    def jump_fact(self) -> None:
        f = self.facts.key()
        if f:
            self.kind.set_selected(0)
            self.query.set_text(f)
            self.populate_groups()
            self.stack.set_visible_child_name('distribution')

    def count_expr(self) -> None:
        self.expr_result.set_visible(True)
        r = self.m.result
        if not r:
            self.expr_result.set_label('Run a test first')
            return
        try:
            e = core.lang.parse_expr(self.expr.get_text())
            unknown = core.sampler._expr_names(e) - self.m.catalog.facts - set(r.facts)
            if unknown:
                raise ValueError('Unknown facts: ' + ', '.join(sorted(unknown)))
            n = sum((core.lang.eval_expr(e, p) for p in r.profiles))
            self.expr_result.set_label(f'{n:,} of {r.success:,} seeds ({percent(n, r.success)})')
        except Exception as e:
            self.error(e)

    def refresh_diag(self) -> None:
        r = self.m.result
        text = 'No results'
        if r is not None:
            modes = ', '.join(f'{mode}: {count}' for mode, count in sorted(r.modes.items()))
            lines = [f'Seeds: {r.seed} to {r.seed + r.count - 1}', f'Successful: {r.success}',
                     f'Failed: {len(r.failures)}', f'Sampler: {modes}', f'Time: {r.elapsed:.2f} s',
                     'Branch tracking: ' + ('On' if self.m.settings and self.m.settings[-1] else 'Off')]
            lines.extend(['', *(f'Seed {seed}: {error}' for seed, error in r.failures)])
            text = '\n'.join(lines)
        self.diag.get_buffer().set_text(text)

    def pin(self) -> None:
        if self.running or self.m.result is None or self.m.result.source != self.m.source:
            return
        self.m.pin()
        self.compare.set_selected(0)
        self.refresh_results()
        self.refresh_facts()
        self.pin_b.set_sensitive(False)
        self.toast('Baseline set')

    def save(self, on_saved: Callback | None = None) -> None:
        if self.running or not self.m.catalog:
            return
        m = self.m
        r = m.result

        def choose() -> None:
            self.chooser(Gtk.FileChooserAction.SAVE, 'Save Dynamic Prompt',
                         lambda path: self.save_path(path, on_saved), m.path.stem + '_tuned.txt')
        if r is None or r.source != m.source or r.failures:
            self.confirm('Save Weights?', 'The current weights have not passed a complete test',
                         choose, accept='Save')
        else:
            choose()

    def save_path(self, p: str | Path, on_saved: Callback | None = None) -> None:
        try:
            self.m.save(p)
            self.refresh()
            self.toast('Saved ' + Path(p).name)
        except Exception as e:
            self.error(e)
        else:
            if on_saved is not None:
                on_saved()

    def export(self) -> None:
        if self.m.result:
            self.chooser(Gtk.FileChooserAction.SAVE, 'Export Statistics', self.export_path, 'weight_test_results.csv', 'csv')

    def export_path(self, p: str | Path) -> None:
        r = self.m.result
        try:
            cat = core.Catalog(r.source)
            prev = self.m.comparison(selected(self.compare))
            if prev is r:
                prev = None
            with open(p, 'w', encoding='utf-8-sig', newline='') as f:
                writer = csv.writer(f)
                writer.writerow(['kind', 'group', 'branch', 'weight_tested', 'hits', 'successful_seeds', 'attempted_seeds', 'draws', 'comparison_hits', 'first_seed', 'mode', 'tracking'])
                for i, g in enumerate(cat.groups):
                    tracked = self.tracked(g)
                    for j, o in enumerate(g.options):
                        writer.writerow([g.kind, g.key, j + 1, weight_string(o.weight), r.hits[i, j] if tracked else '', r.success, r.count, r.draws[i, j] if tracked else '', prev.hits[i, j] if tracked and prev else '', r.seed, self.m.settings[2], self.m.settings[-1]])
                for name in sorted(cat.facts | set(r.facts)):
                    writer.writerow(['fact', name, '', '', r.facts[name], r.success, r.count, '', prev.facts[name] if prev else '', r.seed, self.m.settings[2], self.m.settings[-1]])
            self.toast('Exported ' + Path(p).name)
        except Exception as e:
            self.error(e)

    def close_requested(self, *_: object) -> bool:
        if self.allow_close:
            if self.poll_id:
                GLib.source_remove(self.poll_id)
                self.poll_id = 0
            return False

        if self.running:
            if not self.close_pending:
                def stop_close() -> None:
                    self.close_pending = True
                    self.stop()
                self.confirm('Stop Test?', 'The current test will be cancelled',
                             stop_close, accept='Stop', destructive=True)
            return True

        def finish() -> None:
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
