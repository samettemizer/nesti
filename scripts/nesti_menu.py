#!/usr/bin/env python3
"""Argument-less host ``nesti`` TTY menu, run only by the checkout's .venv Python.

Requires Python 3.9+ and requirements-host.txt (Textual). Actions re-run scripts/nesti:
interactive or output-centric commands with the menu suspended, quick state changes
captured and reported as notifications, usage and quota in a dialog. Provider/model browsing reads credential-free
container JSON; selecting an inference model requires confirmation. Plugin secrets
use stdin, never argv. A background worker checks the plugins for newer versions (the menu
never waits for the network) and flags them; an update runs only after confirmation.
Projects come from scripts/nesti_projects.py; switching, or editing the current project,
rewrites .env and recreates its containers only after confirmation.
``--plugin <name>`` (run by ``nesti /plugin install`` on a terminal) opens on that plugin's
screen; leaving it shows the main menu.
"""
from __future__ import annotations

import argparse
import asyncio
import json
import logging
import os
import subprocess
import sys
from typing import Any, Callable

from rich.text import Text
from textual import events, work
from textual.app import App, ComposeResult
from textual.binding import Binding
from textual.containers import Horizontal, Vertical
from textual.screen import ModalScreen, Screen
from textual.validation import Function
from textual.widgets import (Button, DataTable, Footer, Header, Input, Label, ListItem, ListView, OptionList,
                             Select, Static)
from textual.widgets.option_list import Option

import nesti_plugins
import nesti_projects

logger = logging.getLogger(__name__)
ROOT = nesti_plugins.default_root()
LAUNCHER = os.path.join(ROOT, "scripts", "nesti")
CONTAINER = "nesti-orchestrator"
NOT_RUNNING = "nesti-orchestrator is not running; run 'nesti update' or ./install.sh"
VALUE_HINT = "1-128 chars, no whitespace, quotes, #, $ or \\"
STOPPED_REASON = "(nesti-orchestrator is not running)"
BOOST_QUESTION = "Run Laravel Boost discovery? It calls an LLM and rebuilds <NESTI_PROJECT_PATH>/.omp"
NO_PRIORITY = ("No authenticated consumer subscription or enabled Platform API yet "
               "(log in under 'Log in to a provider').")
BADGE_STYLES = {"SELECTED": "#ff8700", "FREE": "bold green", "CURRENT": "bold #ff8700", "NotFound": "bold red",
                "php": "bold #8892bf", "rust": "bold #dea584"}
MODEL_COLUMNS = (("id", "ID"), ("badges", "Badges"), ("name", "Name"), ("context", "Context"),
                 ("input_price", "In $/1M"), ("output_price", "Out $/1M"))
SORT_COLUMNS = ("id", "name", "context", "input_price", "output_price")
SECTIONS = (
    ("Providers", (("Provider status", "/provider"), ("Provider priority", "priority"),
                   ("Log in to a provider", "login"), ("Log out of a provider", "logout"),
                   ("Usage and quota", "/usage"))),
    ("Current project", (("Statistics page", "/stats"), ("Architecture page", "/arch"),
                         ("Rebuild conventions (Laravel Boost; calls an LLM)", "/boost"))),
)


def _run(args: list[str], stdin_text: str | None = None) -> int:
    try:
        return subprocess.run(["sh", LAUNCHER, *args], input=stdin_text, text=True).returncode
    except KeyboardInterrupt:
        return 130


def _capture(args: list[str]) -> tuple[int, str]:
    """Run a quick, non-interactive scripts/nesti command; returns its status and the text worth showing."""
    result = subprocess.run(["sh", LAUNCHER, *args], stdin=subprocess.DEVNULL, capture_output=True, text=True)
    if result.returncode == 0:
        lines = [line for line in result.stdout.splitlines() if line.strip()]
        return 0, lines[-1] if lines else "Done."
    output = result.stderr if result.stderr.strip() else result.stdout
    lines = [line for line in output.splitlines() if line.strip()]
    return result.returncode, "\n".join(lines[-5:]) or "Exit status %d." % result.returncode


def _launch(args: list[str], stdin_text: str | None = None) -> int:
    """Run an interactive scripts/nesti command on the plain terminal, then wait for Enter."""
    print("$ nesti " + " ".join(args), flush=True)
    status = _run(args, stdin_text)
    try:
        input("\n%s Press Enter to return to the menu. " % ("Done." if status == 0 else "Exit status %d." % status))
    except (EOFError, KeyboardInterrupt):
        pass
    return status


def _orchestrator_running() -> bool:
    try:
        result = subprocess.run(["docker", "inspect", "-f", "{{.State.Running}}", CONTAINER],
                                capture_output=True, text=True, timeout=10)
    except (OSError, subprocess.TimeoutExpired):
        return False
    return result.returncode == 0 and result.stdout.strip() == "true"


def _metadata(args: list[str]) -> list[dict] | None:
    result = subprocess.run(["docker", "exec", CONTAINER, "nesti", *args, "--json"],
                            capture_output=True, text=True)
    if result.returncode:
        print(result.stdout, end="")
        print(result.stderr, end="", file=sys.stderr)
        return None
    try:
        data = json.loads(result.stdout)
        if not isinstance(data, list) or not all(isinstance(row, dict) for row in data):
            raise ValueError("Expected metadata rows")
        return data
    except ValueError:
        print("Cannot read provider metadata; update the orchestrator CLI.", file=sys.stderr)
        return None


def _usage_report() -> str:
    """`nesti /usage` output for an in-menu dialog; no terminal, so the bars come without colour."""
    result = subprocess.run(["docker", "exec", CONTAINER, "nesti", "/usage"], capture_output=True, text=True)
    text = "\n".join(part.strip() for part in (result.stdout, result.stderr) if part.strip())
    return text or "Exit status %d." % result.returncode


def _consumers() -> list[tuple[str, bool]] | None:
    providers = _metadata(["/provider"])
    if providers is None:
        return None
    return [(p["name"], p.get("authenticated") is True) for p in providers
            if p.get("kind") == "consumer" and isinstance(p.get("name"), str)]


def _context(model: dict) -> str:
    return f"{model['context']:,}" if model["context"] is not None else "unknown"


def _model_title(model: dict) -> str:
    title = f"{model['id']} — {model['name']} | context {_context(model)}"
    if model.get("input_price") is None:  # a subscription's, Cloudflare's, Groq's or Z.ai's model: no known USD price
        return title
    return f"{title} | in ${model['input_price']} / out ${model['output_price']} per 1M"


def _selected_model(name: str) -> str | None:
    """The provider's effective model (Redis selection, else .env) via the container CLI; None when unknown."""
    rows = _metadata(["/provider", "model", name])
    model = rows[0].get("model") if rows else None
    return model if isinstance(model, str) and model else None


def _badges(model: dict, configured: str | None) -> list[str]:
    badges = []
    if configured is not None and model["id"] == configured:
        badges.append("SELECTED")
    if model["free"]:
        badges.append("FREE")
    return badges


def _sort_value(model: dict, column: str) -> str | float | None:
    """The model's value in *column* for sorting; None (always last) when unknown or not a number."""
    value = model.get(column)
    if column in ("id", "name"):
        return str(value).casefold()
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _windows_console() -> bool:
    """True when stdin is a real Windows console (not a mintty pipe), which the menu needs."""
    import ctypes
    import msvcrt

    mode = ctypes.c_uint32()
    handle = msvcrt.get_osfhandle(sys.stdin.fileno())
    return bool(ctypes.windll.kernel32.GetConsoleMode(handle, ctypes.byref(mode)))


class MenuItem(ListItem):
    """A main-menu row carrying its action: a plugin entry or an action name."""

    def __init__(self, label: Text | str, value: Any = None, disabled: bool = False, **kwargs: Any) -> None:
        super().__init__(Label(label if isinstance(label, Text) else Text(label)), disabled=disabled, **kwargs)
        self.value = value


class ChoiceScreen(ModalScreen):
    """Pick one option (with an optional plain-text body); Back or Escape returns None.

    An option is ``(label, value)``, or ``(label, value, reason)`` to show it disabled with *reason*.
    """

    BINDINGS = [Binding("escape", "dismiss", "Back")]

    def __init__(self, heading: str, options: list[tuple], body: str = "") -> None:
        super().__init__()
        self.heading, self.options, self.body = heading, options, body

    def compose(self) -> ComposeResult:
        with Vertical(classes="dialog") as dialog:
            dialog.border_title = self.heading
            if self.body:
                yield Static(self.body, markup=False, classes="body")
            options = []
            for i, (label, _, *reason) in enumerate(self.options):
                text = label if isinstance(label, Text) else Text(label)
                disabled = bool(reason and reason[0])
                if disabled:
                    text = Text.assemble(text, ("  " + reason[0], "italic"))
                options.append(Option(text, id=str(i), disabled=disabled))
            yield OptionList(*options, Option(Text("Back", style="dim"), id="back"), classes="content")
        yield Footer()

    def on_option_list_option_selected(self, event: OptionList.OptionSelected) -> None:
        event.stop()
        self.dismiss(None if event.option_id == "back" else self.options[int(event.option_id)][1])


class ConfirmScreen(ModalScreen):
    """Yes/No question; No has the focus, Escape or n answers No."""

    BINDINGS = [Binding("escape,n", "answer(False)", "No"), Binding("y", "answer(True)", "Yes")]
    AUTO_FOCUS = "#no"

    def __init__(self, question: str) -> None:
        super().__init__()
        self.question = question

    def compose(self) -> ComposeResult:
        with Vertical(classes="dialog") as dialog:
            dialog.border_title = "Confirm"
            yield Static(self.question, markup=False, classes="body")
            with Horizontal(classes="buttons"):
                yield Button("No", id="no", variant="primary")
                yield Button("Yes", id="yes", variant="error")
        yield Footer()

    def on_button_pressed(self, event: Button.Pressed) -> None:
        event.stop()
        self.dismiss(event.button.id == "yes")

    def action_answer(self, value: bool) -> None:
        self.dismiss(value)


class SettingScreen(ModalScreen):
    """Edit one setting: a list for choices, hidden input for secrets, validated text otherwise.

    *check* returns the error text for a value, None when valid; without it text follows the plugin value rule.
    """

    BINDINGS = [Binding("escape", "dismiss", "Cancel")]
    AUTO_FOCUS = "#value"

    def __init__(self, plugin: str, setting: dict, check: Callable[[str], str | None] | None = None) -> None:
        super().__init__()
        self.plugin, self.setting, self.check = plugin, setting, check

    def compose(self) -> ComposeResult:
        setting = self.setting
        with Vertical(classes="dialog") as dialog:
            dialog.border_title = "%s · %s" % (self.plugin, setting["name"])
            yield Static(setting["text"], markup=False, classes="body")
            if setting["choices"]:
                yield Select([(Text(choice), choice) for choice in setting["choices"]], prompt=setting["name"],
                             id="value")
            elif setting["secret"]:
                yield Input(password=True, placeholder=setting["name"] + " (hidden)", id="value")
            else:
                rule = Function(lambda value: bool(nesti_plugins.SETTING_VALUE_RE.fullmatch(value)), VALUE_HINT)
                yield Input(placeholder=setting["name"], id="value", validate_on=["submitted"],
                            validators=[] if self.check else [rule])
            yield Static("", id="error")
            with Horizontal(classes="buttons"):
                yield Button("Cancel", id="cancel")
                yield Button("Save", id="save", variant="primary")
        yield Footer()

    def on_select_changed(self, event: Select.Changed) -> None:
        event.stop()
        self.query_one("#save", Button).focus()

    def on_input_submitted(self, event: Input.Submitted) -> None:
        event.stop()
        self._save()

    def on_button_pressed(self, event: Button.Pressed) -> None:
        event.stop()
        if event.button.id == "save":
            self._save()
        else:
            self.dismiss(None)

    def _save(self) -> None:
        widget = self.query_one("#value")
        if isinstance(widget, Select):
            value = widget.value if isinstance(widget.value, str) else None
        else:
            assert isinstance(widget, Input)
            result = widget.validate(widget.value) if widget.validators else None
            if result is not None and not result.is_valid:
                self.query_one("#error", Static).update(Text(VALUE_HINT))
                return
            value = widget.value
        error = self.check(value) if self.check and value is not None else None
        if error:
            self.query_one("#error", Static).update(Text(error))
            return
        self.dismiss(value)


class ModelsScreen(Screen):
    """Browse a provider's models: live filter, sortable columns, details and a confirmed selection.

    Without *setting* the choice becomes Nesti's model for *provider*; with *setting* = (plugin, KEY) it
    becomes that plugin setting's value.
    """

    BINDINGS = [Binding("escape", "dismiss", "Back"), Binding("slash", "filter", "Filter"),
                Binding("s", "sort", "Sort")]

    def __init__(self, provider: str, models: list[dict], configured: str | None,
                 setting: tuple[str, str] | None = None) -> None:
        super().__init__()
        self.provider, self.models, self.configured, self.setting = provider, models, configured, setting
        self.by_id = {model["id"]: model for model in models}
        self.filter_text = ""
        self.sort_column: str | None = None
        self.reverse = False

    def compose(self) -> ComposeResult:
        yield Header()
        yield Input(placeholder="Filter by model ID or name", id="filter")
        yield DataTable(cursor_type="row", zebra_stripes=True, id="models", classes="content")
        yield Static(Text("No matching text models."), id="empty")
        yield Footer()

    def on_mount(self) -> None:
        self.sub_title = "%s models" % self.provider
        table = self.query_one(DataTable)
        for key, label in MODEL_COLUMNS:
            table.add_column(label, key=key)
        self._populate()
        table.focus()

    def _populate(self) -> None:
        table = self.query_one(DataTable)
        current = table.coordinate_to_cell_key(table.cursor_coordinate).row_key.value if table.row_count else None
        table.clear()
        text = self.filter_text.casefold()
        matches = [m for m in self.models if text in f"{m['id']} {m['name']}".casefold()]
        if self.sort_column is not None:
            column = self.sort_column
            matches = (sorted((m for m in matches if _sort_value(m, column) is not None),
                              key=lambda m: _sort_value(m, column), reverse=self.reverse)
                       + [m for m in matches if _sort_value(m, column) is None])
        for model in matches:
            badges = Text(" ").join(Text(badge, style=BADGE_STYLES[badge])
                                    for badge in _badges(model, self.configured))
            prices = [Text("—" if model[key] is None else str(model[key]), justify="right")
                      for key in ("input_price", "output_price")]
            table.add_row(Text(model["id"]), badges, Text(model["name"]),
                          Text(_context(model), justify="right"), *prices, key=model["id"])
        if current is not None and any(m["id"] == current for m in matches):
            table.move_cursor(row=table.get_row_index(current))
        self.query_one("#empty").display = not matches

    def on_input_changed(self, event: Input.Changed) -> None:
        self.filter_text = event.value.strip()
        self._populate()

    def on_input_submitted(self, event: Input.Submitted) -> None:
        self.query_one(DataTable).focus()

    def on_data_table_header_selected(self, event: DataTable.HeaderSelected) -> None:
        column = event.column_key.value
        if column in SORT_COLUMNS:
            self.reverse = column == self.sort_column and not self.reverse
            self.sort_column = column
            self._populate()

    def action_filter(self) -> None:
        self.query_one("#filter", Input).focus()

    def action_sort(self) -> None:
        index = SORT_COLUMNS.index(self.sort_column) + 1 if self.sort_column in SORT_COLUMNS else 0
        self.sort_column, self.reverse = SORT_COLUMNS[index % len(SORT_COLUMNS)], False
        self.notify("Sorted by %s" % dict(MODEL_COLUMNS)[self.sort_column], timeout=2)
        self._populate()

    def on_data_table_row_selected(self, event: DataTable.RowSelected) -> None:
        event.stop()
        self.choose(self.by_id[event.row_key.value])

    @work(exclusive=True)
    async def choose(self, model: dict) -> None:
        """Details, then a default-No confirmation, then the existing setter; only success re-reads the selection."""
        app = self.app
        assert isinstance(app, NestiMenu)
        body = "".join("[%s] " % badge for badge in _badges(model, self.configured)) + _model_title(model)
        if model.get("input_price") is not None:
            body += "\nCatalog prices are indicative; routed provider pricing may differ."
        if self.setting:
            plugin, key = self.setting
            body += f"\nSelecting a model saves the {plugin} plugin's {key}; an enabled plugin is re-enabled."
            label, question = f"Use this model for {plugin}", f"Use {model['id']} for the {plugin} setting {key}?"
        else:
            body += (f"\nSelecting a model affects subsequent {self.provider} calls; "
                     "API enable flags and provider priority stay unchanged.")
            label, question = "Use this model for Nesti", f"Use {model['id']} for Nesti's planner and coder?"
        if await app.push_screen_wait(ChoiceScreen("Model details", [(label, True)], body)) is not True:
            return
        if not await app.push_screen_wait(ConfirmScreen(question)):
            return
        if self.setting:
            if app.execute(["/plugin", "settings", *self.setting, model["id"]]) == 0:
                self.configured = model["id"]
                self._populate()
            return
        if await app.capture(["/provider", "model", self.provider, model["id"]]) == 0:
            self.configured = await app.background(_selected_model, self.provider)
            self._populate()


class PriorityScreen(Screen):
    """The provider order (first is tried first): move a provider or switch it on/off through the CLI."""

    BINDINGS = [Binding("escape", "dismiss", "Back"), Binding("u", "move(-1)", "Move up"),
                Binding("d", "move(1)", "Move down"), Binding("space", "toggle", "Activate/deactivate")]

    def __init__(self, rows: list[dict]) -> None:
        super().__init__()
        self.rows = rows
        self.busy = False  # a captured change and its re-read are in flight; further changes are dropped

    def compose(self) -> ComposeResult:
        yield Header()
        yield DataTable(cursor_type="row", zebra_stripes=True, classes="content")
        yield Footer()

    def on_mount(self) -> None:
        self.sub_title = "Provider priority (first is tried first)"
        self.query_one(DataTable).add_columns("#", "Provider", "Kind", "State")
        self._populate(0)
        self.query_one(DataTable).focus()

    def _populate(self, cursor: int) -> None:
        table = self.query_one(DataTable)
        table.clear()
        for i, row in enumerate(self.rows):
            table.add_row(str(i + 1), Text(row["name"], style="bold"),
                          "api" if row["kind"] == "platform" else "consumer",
                          Text("active", style="green") if row["active"] else Text("inactive", style="dim"))
        table.move_cursor(row=cursor)
        self.refresh_bindings()

    def check_action(self, action: str, parameters: tuple[object, ...]) -> bool | None:
        if action in ("move", "toggle", "dismiss") and self.busy:
            return None
        if action == "move":
            step = parameters[0]
            assert isinstance(step, int)
            target = self.query_one(DataTable).cursor_row + step
            return True if 0 <= target < len(self.rows) else None
        return True

    def on_data_table_row_highlighted(self, event: DataTable.RowHighlighted) -> None:
        self.refresh_bindings()

    def on_data_table_row_selected(self, event: DataTable.RowSelected) -> None:
        event.stop()
        self.row_menu(event.cursor_row)

    @work(exclusive=True)
    async def row_menu(self, index: int) -> None:
        """Enter or a click on the highlighted row: the same move/toggle actions as the keys, as a menu."""
        row = self.rows[index]
        choice = await self.app.push_screen_wait(ChoiceScreen(row["name"], [
            ("Move up", -1, "Already first" if index == 0 else None),
            ("Move down", 1, "Already last" if index == len(self.rows) - 1 else None),
            ("Deactivate" if row["active"] else "Activate", "toggle"),
        ]))
        if choice == "toggle":
            self.action_toggle()
        elif choice is not None:
            self.action_move(choice)

    def action_move(self, step: int) -> None:
        i = self.query_one(DataTable).cursor_row
        names = [row["name"] for row in self.rows]
        names[i], names[i + step] = names[i + step], names[i]
        self._apply(["/provider", "priority", ",".join(names)], names[i + step])

    def action_toggle(self) -> None:
        row = self.rows[self.query_one(DataTable).cursor_row]
        self._apply(["/provider", "deactivate" if row["active"] else "activate", row["name"]], row["name"])

    def _apply(self, args: list[str], name: str) -> None:
        """The one path of every key and row-menu change: dropped (not queued) while another is in flight."""
        if self.busy:
            return
        self.busy = True
        self.refresh_bindings()
        self._capture_and_reload(args, name)

    @work(group="apply")
    async def _capture_and_reload(self, args: list[str], name: str) -> None:
        app = self.app
        assert isinstance(app, NestiMenu)
        try:
            await app.capture(args)
            rows = await app.background(_metadata, ["/provider", "priority"])
            if not rows:
                if rows == []:
                    app.notify(NO_PRIORITY, severity="warning")
                self.dismiss()
                return
            self.rows = rows
            names = [row["name"] for row in rows]
            self._populate(names.index(name) if name in names else 0)
        finally:
            self.busy = False
            self.refresh_bindings()


class NestiMenu(App):
    """The host menu: plugins, providers and project actions, each re-running scripts/nesti."""

    TITLE = "Nesti"
    SUB_TITLE = "host menu"
    ENABLE_COMMAND_PALETTE = False
    BINDINGS = [Binding("q", "quit", "Quit"), Binding("escape", "leave", "Quit", show=False),
                Binding("ctrl+c", "quit", "Quit", show=False, priority=True)]
    CSS = """
    #status { height: 1; padding: 0 2; }
    #status.running { color: $success; }
    #status.stopped { color: $error; }
    #menu { height: 1fr; }
    #menu > ListItem { padding: 0 2; }
    #menu > ListItem:disabled { color: $text-muted; }
    #menu > ListItem.heading { padding: 1 1 0 1; color: $accent; text-style: bold; }
    #menu > ListItem.updates:disabled { color: $warning; text-style: bold; }
    #filter { margin: 0 1; }
    #empty { padding: 1 2; color: $text-muted; }
    ModalScreen { align: center middle; }
    .dialog { width: 80%; max-width: 100; height: auto; max-height: 80%; padding: 1 2;
              border: thick $accent; background: $surface; }
    .dialog .body { margin-bottom: 1; }
    .dialog OptionList { height: auto; max-height: 20; }
    .dialog #error { color: $error; height: auto; }
    .buttons { height: auto; align-horizontal: right; margin-top: 1; }
    .buttons Button { margin-left: 2; }
    """

    updates: dict[str, dict] | None = None  # plugin name -> update status; None while the check runs

    def __init__(self, start: dict | None = None) -> None:
        """*start*: a plugin overview entry whose screen opens first."""
        super().__init__()
        self.start = start

    def compose(self) -> ComposeResult:
        yield Header()
        yield Static(Text("Checking nesti-orchestrator…"), id="status")
        yield ListView(id="menu", classes="content")
        yield Footer()

    def on_mount(self) -> None:
        self.begin_capture_print(self)
        self.reload()
        self.check_updates()
        if self.start is not None:
            self.open_action(self.start)

    def action_leave(self) -> None:
        """Escape quits from the main menu only; on a screen whose Back is disabled (busy) it does nothing."""
        if len(self.screen_stack) == 1:
            self.exit()

    def on_print(self, event: events.Print) -> None:
        """Container CLI errors printed by the helpers appear as notifications, not under the screen."""
        text = event.text.strip()
        if text:
            self.notify(text, severity="error", markup=False)

    async def background(self, function: Callable[..., Any], *args: Any) -> Any:
        """Run a blocking helper off the event loop while the current screen shows a loading indicator."""
        targets = list(self.screen.query(".content"))
        for target in targets:
            target.loading = True
        try:
            return await asyncio.to_thread(function, *args)
        finally:
            for target in targets:
                target.loading = False

    def execute(self, args: list[str], stdin_text: str | None = None) -> int:
        """Run an interactive or output-centric command on the plain terminal while the menu is suspended."""
        with self.suspend():
            return _launch(args, stdin_text)

    async def capture(self, args: list[str]) -> int:
        """Run a quick state change without leaving the menu; its outcome becomes a notification."""
        status, message = await self.background(_capture, args)
        self.notify(message, severity="information" if status == 0 else "error", markup=False)
        return status

    @work(exclusive=True, group="reload")
    async def reload(self) -> None:
        """Re-read the orchestrator state and the plugin overview, keeping the highlighted row."""
        menu = self.query_one("#menu", ListView)
        current = menu.highlighted_child
        key = _menu_key(current.value) if isinstance(current, MenuItem) else None
        menu.loading = True
        try:
            running, entries, problem = await asyncio.to_thread(_menu_state)
            projects = await asyncio.to_thread(_projects)
        finally:
            menu.loading = False
        status = self.query_one("#status", Static)
        status.update(Text("● nesti-orchestrator is running") if running else Text("○ " + NOT_RUNNING))
        status.set_class(running, "running")
        status.set_class(not running, "stopped")
        await menu.clear()
        items = _menu_items(running, entries, problem, self.updates, projects)
        await menu.extend(items)
        enabled = [i for i, item in enumerate(items) if not item.disabled]
        keyed = [i for i in enabled if _menu_key(items[i].value) == key]
        menu.index = (keyed or enabled)[0]
        if self.screen is menu.screen:
            menu.focus()

    @work(exclusive=True, group="updates")
    async def check_updates(self) -> None:
        """Ask the plugin repositories for newer versions off the event loop, then flag them in the menu."""
        try:
            results = await asyncio.to_thread(nesti_plugins.check_updates, nesti_plugins.Paths(ROOT))
        except nesti_plugins.PluginError:
            results = []  # the Plugins row already shows the registry error
        self.updates = {result["name"]: result for result in results}
        self.reload()
        outdated = ", ".join("%s → %s" % (r["name"], r["target"]) for r in results if r["status"] == "outdated")
        if outdated:
            self.notify("Plugin updates available: " + outdated, severity="warning", markup=False)

    def on_list_view_selected(self, event: ListView.Selected) -> None:
        event.stop()
        assert isinstance(event.item, MenuItem)
        if event.item.value == "exit":
            self.exit()
        else:
            self.open_action(event.item.value)

    @work(exclusive=True, group="flow")
    async def open_action(self, value: Any) -> None:
        """Run one main-menu choice to its end, then refresh the menu state."""
        if isinstance(value, dict):
            if await self._plugin_flow(value):
                self.updates = None
                self.check_updates()
        elif isinstance(value, tuple):
            await self._project_flow(value[1])
        elif value == "/provider":
            await self._provider_flow()
        elif value == "priority":
            rows = await self.background(_metadata, ["/provider", "priority"])
            if rows == []:
                self.notify(NO_PRIORITY, severity="warning")
            elif rows:
                await self.push_screen_wait(PriorityScreen(rows))
        elif value in ("login", "logout"):
            await self._account_flow(value)
        elif value == "/usage":
            report = await self.background(_usage_report)
            await self.push_screen_wait(ChoiceScreen("Usage and quota", [], report))
        elif value != "/boost" or await self.push_screen_wait(ConfirmScreen(BOOST_QUESTION)):
            self.execute([value])
        self.reload()

    async def _plugin_flow(self, entry: dict) -> bool:
        """One plugin's actions; True when a command ran (the update check then runs again)."""
        name, update = entry["name"], entry.get("update")
        action = "disable" if entry["enabled"] else "enable"
        options: list[tuple[Text | str, Any]] = []
        if update and update["status"] == "outdated":
            options.append((Text("Update to %s" % update["target"], style="bold #ff8700"), "update"))
        options += [("Change %s  (%s)" % (s["name"], s["text"]), s) for s in entry["settings"]]
        options.append((action.capitalize(), action))
        selected = await self.push_screen_wait(ChoiceScreen(name, options, entry["error"] or ""))
        if selected is None:
            return False
        if selected == "update":
            question = "Update %s from %s to %s?\nRuns: %s" % (name, update["installed"], update["available"],
                                                               update["command"])
            if not await self.push_screen_wait(ConfirmScreen(question)):
                return False
            self.execute(["/plugin", "update", name] + (["--ref", update["ref"]] if update["ref"] else []))
            return True
        if isinstance(selected, str):
            self.execute(["/plugin", selected, name])
            return True
        if selected.get("model"):
            models = await self.background(_metadata, ["/provider", "models", selected["model"]])
            if models is not None:
                await self.push_screen_wait(ModelsScreen(selected["model"], models, selected.get("value") or None,
                                                         (name, selected["name"])))
            return False
        value = await self.push_screen_wait(SettingScreen(name, selected))
        if not value:
            return False
        args = ["/plugin", "settings", name, selected["name"]]
        if selected["secret"]:
            self.execute(args + ["-"], stdin_text=value + "\n")
        else:
            self.execute(args + [value])
        return True

    async def _project_flow(self, project: str) -> None:
        """One project's details, a validated edit or a confirmed switch, each through `nesti /project`."""
        rows, problem = await self.background(_projects)
        row = next((r for r in rows or [] if r["identity"] == project), None)
        if row is None:
            self.notify(problem or "%s is no longer recorded." % project, severity="error", markup=False)
            return
        options: list[tuple] = [("Change %s  (%s)" % (title.lower(), row.get(field) or "unset"), field)
                                for field, title in nesti_projects.FIELD_TITLES.items()]
        reason = ("(the current project)" if row["current"] else
                  "(local folder not found; change the local path first)" if row["missing"] else "")
        options.append(("Switch to this project", "switch", reason))
        selected = await self.push_screen_wait(ChoiceScreen(project, options, nesti_projects.details(row)))
        if selected is None:
            return
        recreate = "rewrites .env and recreates %s; open MCP sessions reconnect" % ", ".join(nesti_projects.SERVICES)
        token = ("" if row["token_set"] else
                 "\nWarning: NESTI_%s_TOKEN is not set in .env." % row["forge"].upper())
        if selected == "switch":
            question = "Switch Nesti to %s?\nThis %s.%s" % (project, recreate, token)
            if await self.push_screen_wait(ConfirmScreen(question)):
                self.execute(["/project", "switch", project, "--yes"])
            return

        def check(value: str) -> str | None:
            try:
                nesti_projects.apply(row, selected, value)
            except nesti_projects.UsageError as exc:
                return str(exc)
            return None

        setting = {"name": nesti_projects.FIELD_TITLES[selected],
                   "text": "Current: %s" % (row.get(selected) or "unset"),
                   "choices": list(nesti_projects.CHOICES.get(selected, ())), "secret": False}
        value = await self.push_screen_wait(SettingScreen(project, setting, check))
        if not value:
            return
        args = ["/project", "set", project, selected, value]
        if not row["current"]:
            await self.capture(args)
        elif await self.push_screen_wait(ConfirmScreen("Set the %s of the current project %s to %s?\nThis %s.%s" % (
                setting["name"].lower(), project, value, recreate, token))):
            self.execute(args + ["--yes"])

    async def _provider_flow(self) -> None:
        providers = await self.background(_metadata, ["/provider"])
        if providers is None:
            return
        options: list[tuple[Text | str, Any]] = [
            (Text.assemble((p["name"], "bold"), ("  api" if p["kind"] == "platform" else "  consumer", "dim"),
                           ("  Authenticated", "green") if p.get("authenticated") is True else ""), p)
            for p in providers]
        while True:
            selected = await self.push_screen_wait(ChoiceScreen("Choose a provider", options))
            if selected is None:
                return
            name = selected["name"]
            if selected["kind"] != "platform" and selected.get("authenticated") is not True:
                self.notify(f"{name} is not logged in; use 'Log in to a provider' "
                            f"or 'nesti /provider login {name}'.", severity="warning", markup=False)
                continue
            models = await self.background(_metadata, ["/provider", "models", name])
            if models is not None:
                configured = await self.background(_selected_model, name)
                await self.push_screen_wait(ModelsScreen(name, models, configured))

    async def _account_flow(self, action: str) -> None:
        consumers = await self.background(_consumers)
        if consumers is None:
            return
        names = [name for name, authenticated in consumers if action == "login" or authenticated]
        if not names:
            self.notify("No consumer provider is logged in." if action == "logout" else "No consumer providers found.",
                        severity="warning")
            return
        name = await self.push_screen_wait(ChoiceScreen("Choose a provider", [(n, n) for n in names]))
        if name and (action == "login" or await self.push_screen_wait(ConfirmScreen("Log out of %s?" % name))):
            self.execute(["/provider", action, name])


def _menu_state() -> tuple[bool, list[dict] | None, str | None]:
    """Orchestrator running, plugin overview (None on a registry error) and that error."""
    running = _orchestrator_running()
    try:
        return running, nesti_plugins.plugin_overview(nesti_plugins.Paths(ROOT)), None
    except nesti_plugins.PluginError as exc:
        return running, None, str(exc)


def _projects() -> tuple[list[dict] | None, str | None]:
    """The project rows (the .env project added or refreshed) and None, or None and the registry error."""
    try:
        return nesti_projects.overview(ROOT), None
    except nesti_projects.PluginError as exc:
        return None, str(exc)


def _menu_key(value: Any) -> Any:
    return value["name"] if isinstance(value, dict) else value


def _menu_items(running: bool, entries: list[dict] | None, problem: str | None,
                updates: dict[str, dict] | None = None,
                projects: tuple[list[dict] | None, str | None] = ([], None)) -> list[MenuItem]:
    """The main menu rows: section headings, plugins (with update flags), projects, container actions and Exit.

    *updates* maps a plugin name to its update status; None while the update check runs.
    *projects* is ``_projects()``: the project rows, or None and the registry error.
    """
    items = [MenuItem("Plugins", classes="heading", disabled=True)]
    if problem is not None:
        items.append(MenuItem(Text.assemble("Plugins: %s" % problem, ("  Cannot read plugin registry", "italic")),
                              disabled=True))
    elif not entries:
        items.append(MenuItem("No plugins installed (nesti /plugin install <url>)", disabled=True))
    elif updates is None:
        items.append(MenuItem(Text("Checking plugins for updates…", style="italic"), disabled=True))
    outdated = ", ".join("%s → %s" % (u["name"], u["target"]) for u in (updates or {}).values()
                         if u["status"] == "outdated")
    if outdated and entries:
        items.append(MenuItem("⬆ Updates available: %s  (choose a plugin to update it)" % outdated,
                              classes="updates", disabled=True))
    for entry in entries or []:
        update = (updates or {}).get(entry["name"])
        label = Text.assemble((entry["name"], "bold"), "  ",
                              ("enabled", "green") if entry["enabled"] else ("disabled", "dim"))
        if update and update["status"] == "outdated":
            label.append("  ⬆ update: %s → %s" % (update["installed"], update["available"]), style="bold #ff8700")
        elif update and update["status"] == "failed":
            label.append("  update check failed: " + update["reason"], style="yellow")
        if entry["settings"]:
            label.append("  " + "; ".join(s["text"] for s in entry["settings"]), style="dim")
        if entry["error"]:
            label.append("  error: " + entry["error"], style="red")
        items.append(MenuItem(label, dict(entry, update=update)))
    rows, project_problem = projects
    items.append(MenuItem("Projects", classes="heading", disabled=True))
    if project_problem is not None:
        items.append(MenuItem(Text.assemble("Projects: %s" % project_problem,
                                            ("  Cannot read the projects registry", "italic")), disabled=True))
    elif not rows:
        items.append(MenuItem("No project in .env yet (./install.sh)", disabled=True))
    for row in rows or []:
        # An unknown NESTI_BACKEND in .env shows in red; the row stays editable.
        label = Text.assemble((nesti_projects.backend_tag(row).ljust(7), BADGE_STYLES.get(row["backend"], "bold red")),
                              (row["identity"], "bold"))
        for badge in nesti_projects.badges(row):
            label.append("  " + badge, style=BADGE_STYLES[badge])
        label.append("  " + nesti_projects.orchestrated_text(row), style="dim")
        items.append(MenuItem(label, ("project", row["identity"])))
    for heading, actions in SECTIONS:
        items.append(MenuItem(heading, classes="heading", disabled=True))
        for title, action in actions:
            label = Text(title) if running else Text.assemble(title, ("  " + STOPPED_REASON, "italic"))
            items.append(MenuItem(label, action, disabled=not running, id="action-" + action.strip("/")))
    items.append(MenuItem("Exit", "exit", id="action-exit"))
    return items


def main(argv: list[str] | None = None) -> int:
    """Run the optional host menu, on one plugin's screen with ``--plugin``; cancellation changes nothing."""
    parser = argparse.ArgumentParser(prog="nesti", description="Nesti host menu.")
    parser.add_argument("--plugin", metavar="NAME", help="open on this installed plugin's screen")
    args = parser.parse_args(argv)
    if sys.platform == "win32" and not _windows_console():
        print("nesti: the menu needs a Windows console (Windows Terminal) or 'winpty nesti'; "
              "every 'nesti <command>' still works.", file=sys.stderr)
        return 1
    start = None
    if args.plugin:
        try:
            entries = nesti_plugins.plugin_overview(nesti_plugins.Paths(ROOT))
        except nesti_plugins.PluginError as exc:
            print("nesti: %s" % exc, file=sys.stderr)
            return 1
        start = next((entry for entry in entries if entry["name"] == args.plugin), None)
        if start is None:
            print("nesti: %s is not an installed plugin" % args.plugin, file=sys.stderr)
            return 1
    app = NestiMenu(start)
    app.run()
    return app.return_code or 0


if __name__ == "__main__":
    sys.exit(main())
