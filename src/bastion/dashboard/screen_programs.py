"""The ``[c]`` screen: every program that uses this machine, and the story of one of them.

A group's totals belong to the group. Each process below it carries its own figures, so
nine processes are never pinned on one PID.
"""

from __future__ import annotations

from rich.text import Text
from textual.app import ComposeResult
from textual.binding import Binding
from textual.containers import VerticalScroll
from textual.screen import Screen
from textual.widgets import DataTable, Static

from bastion.process_story import ago, lines, tell
from bastion.programs import HEADINGS, REST, Process, Program, Reading, cells, gb

_MOST_PROCESSES = 12


Identity = tuple[int, float]  # a PID and when it started, as PIDs are handed out again


def about(program: Program, chosen: Identity | None = None) -> list[str]:
    """The lines under the list: the group, the story of one of its processes, and then all
    of them. The story comes first, because a small window cuts off what is below."""
    if program.name == REST:
        return [
            "In no program: the kernel itself, the card's driver, and what can't be seen "
            "from here.",
        ]
    busiest = by_use(program)
    if not busiest:
        return [f"{program.name}: {program.kind}. Its processes are not visible from here."]
    head = f"{program.name}: {program.kind}"
    if len(busiest) == 1:
        return [head, *(f"  {line}" for line in _story(busiest[0]))]
    told = next((one for one in busiest if (one.pid, one.started) == chosen), busiest[0])
    out = [f"{head}, {len(busiest)} processes", *(f"  {line}" for line in _story(told)), ""]
    names = {one.pid: one.name for one in busiest}
    for one in busiest[:_MOST_PROCESSES]:
        cores = "  - cores" if one.cores is None else f"{one.cores:4.1f} cores"
        by = f" by {names[one.ppid]}" if one.ppid in names else ""
        mark = ">" if one is told else " "
        out.append(
            f"{mark} PID {one.pid:<8} {one.name:<16} {cores}  {gb(one.ram):>8}"
            f"   started {ago(one.started)}{by}"
        )
    if len(busiest) > _MOST_PROCESSES:
        out.append(f"  and {len(busiest) - _MOST_PROCESSES} more")
    return out


def by_use(program: Program) -> list[Process]:
    """The processes of a group, the busiest first."""
    return sorted(
        program.processes, key=lambda one: (one.cores or 0.0, one.cpu_seconds), reverse=True,
    )


def _story(process: Process) -> list[str]:
    told = tell(process.pid)
    return lines(told) if told else [f"PID {process.pid} has ended."]


class ProgramsScreen(Screen[None]):
    """The full list. The dashboard hands it every new reading while it is open."""

    BINDINGS = [
        Binding("escape,c", "close", "Back"),
        Binding("n", "next_process", "Next process"),
    ]

    DEFAULT_CSS = """
    #programs-title, #programs-keys { height: auto; padding: 0 1; }
    #programs-table { height: 1fr; }
    #programs-below { height: auto; max-height: 50%; border-top: solid $primary-background;
                      padding: 0 1; }
    #programs-story { height: auto; }
    """

    def __init__(self, reading: Reading | None, note: str = "") -> None:
        super().__init__()
        self._reading = reading
        self._note = note
        self._key: str | None = None
        self._chosen: Identity | None = None  # None: the busiest, whichever that is
        self._filling = False
        self._ready = False  # the table has its columns

    def compose(self) -> ComposeResult:
        yield Static(id="programs-title", markup=False)
        yield DataTable(id="programs-table", cursor_type="row")
        with VerticalScroll(id="programs-below", can_focus=False):
            yield Static(id="programs-story", markup=False)
        yield Static(
            " [up/down] choose   [n] next process of the group   [c] or [esc] back",
            id="programs-keys", markup=False,
        )

    def on_mount(self) -> None:
        table = self.query_one(DataTable)
        for place, heading in enumerate(HEADINGS):
            table.add_column(Text(heading, justify="left" if place < 2 else "right"), key=heading)
        table.focus()
        self._ready = True
        self.show(self._reading, self._note)

    def show(self, reading: Reading | None, note: str = "") -> None:
        """Put a new reading on the screen, and stay on the program that was chosen."""
        self._reading, self._note = reading, note
        if not self._ready:
            return
        title = "What uses this machine: reading it…"
        if reading is not None:
            cores = "-" if reading.cores is None else f"{reading.cores:.1f}"
            used = reading.ram_total - reading.ram_available
            title = (
                f"What uses this machine: {cores} of {reading.threads} cores, "
                f"{gb(used)} of {gb(reading.ram_total)} RAM"
            )
            if any(row.ollamas_figure for row in reading.programs):
                title += "   (* Ollama's own figure)"
        self.query_one("#programs-title", Static).update(f"{title}\n{note}" if note else title)

        table = self.query_one(DataTable)
        self._filling = True
        table.clear()
        programs = reading.programs if reading else []
        for row in programs:
            first, *others = cells(row)
            table.add_row(
                Text(first[:40]), Text(others[0]),
                *(Text(text, justify="right") for text in others[1:]), key=row.key,
            )
        keys = [row.key for row in programs]
        if self._key in keys:
            table.move_cursor(row=keys.index(self._key), animate=False)
        elif keys:
            self._key, self._chosen = keys[0], None
        self._filling = False
        self._tell()

    def _row(self) -> Program | None:
        programs = self._reading.programs if self._reading else []
        return next((row for row in programs if row.key == self._key), None)

    def _tell(self) -> None:
        row = self._row()
        text = "\n".join(about(row, self._chosen)) if row else ""
        self.query_one("#programs-story", Static).update(text)

    def on_data_table_row_highlighted(self, event: DataTable.RowHighlighted) -> None:
        """Tell about another program. Filling the table highlights rows too; ignore that."""
        key = event.row_key.value if event.row_key else None
        if self._filling or key is None or key == self._key:
            return
        # The events of a refill arrive late, when the cursor is back where it was.
        table = self.query_one(DataTable)
        if table.cursor_row != event.cursor_row:
            return
        self._key, self._chosen = key, None
        self._tell()

    def action_next_process(self) -> None:
        row = self._row()
        group = [(one.pid, one.started) for one in by_use(row)] if row else []
        if group:
            place = group.index(self._chosen) if self._chosen in group else 0
            self._chosen = group[(place + 1) % len(group)]
            self._tell()

    def action_close(self) -> None:
        self.dismiss(None)
