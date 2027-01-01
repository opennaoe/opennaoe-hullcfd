# SPDX-License-Identifier: GPL-3.0-or-later
# SPDX-FileCopyrightText: 2026 OpenNAOE
"""The pages of the exported reports: one format for both methods.

The format is that of the OpenNAOE calculation report: a first page with the main results
and a picture, a contents page with links, numbered sections, tables and figures, plots with
a full frame and ticks inside it, appendices, and the page number at every foot.

A :class:`Document` is written from top to bottom. It is drawn with matplotlib's PDF writer
and keeps, in the same order, what each part says; the web page of the report is written from
that record, so the two cannot differ. Matplotlib writes no tagged PDF:
the web page is the form that a screen reader can follow.

Lengths are in points, from the upper left corner of an A4 page.
"""

from __future__ import annotations

import base64
import html
import io
import re
import threading
from datetime import datetime, timezone
from functools import lru_cache
from pathlib import Path

import numpy as np
from matplotlib import font_manager, rc_context
from matplotlib.backends.backend_pdf import FigureCanvasPdf, Name, PdfPages
from matplotlib.figure import Figure
from matplotlib.lines import Line2D
from matplotlib.patches import Rectangle
from matplotlib.ticker import AutoMinorLocator, MaxNLocator, ScalarFormatter

WIDTH, HEIGHT = 595.0, 842.0  # A4
LEFT, RIGHT, TOP, BOTTOM = 45.0, 550.0, 68.0, 778.0  # the text area
ROOM = RIGHT - LEFT
INK, MUTED, NAVY, BLUE, LINE = "#182b40", "#55647a", "#112c3c", "#0a58a8", "#d5dde6"
SOFT, WARM, AMBER, AXIS = "#f2f5f9", "#fff6e5", "#b9770e", "#26323f"
#: Each series has its own colour and dash, so that no plot relies on colour alone.
SERIES = (BLUE, "#b9770e", "#2e7d4f", "#a8324a")
DASHES = ("-", (0, (5, 2.5)), (0, (1.6, 2)), (0, (7, 2, 1.6, 2)))
PICTURE_DPI = 300  # of what is stored in the PDF as pixels
WEB_DPI = 150      # of the pictures of the web page
FONT_FOLDER = Path(__file__).with_name("fonts")
SUPERSCRIPT = str.maketrans("-0123456789", "⁻⁰¹²³⁴⁵⁶⁷⁸⁹")
#: The symbols of the reports, written C_T in their texts and shown with a subscript. Only these:
#: a case or file name such as K_Fn0.26 keeps its underscores.
SYMBOL = re.compile(r"(?<![\w./\\“-])(C|R|L|B|A)_(TR|T|Fv|F|V|W|bulb|B|P|R|WL|pp|p|M|WP)(?![\w/\\-]|\.\w)")
#: Matplotlib keeps the choice of font type in a setting of the whole program.
WRITING = threading.Lock()


@lru_cache(maxsize=1)
def family():
    """The typeface of the reports, with matplotlib's own for a character that it lacks."""
    for path in sorted(FONT_FOLDER.glob("*.ttf")):
        font_manager.fontManager.addfont(path)
    return ["Arimo", "DejaVu Sans"]


def _face(size, bold=False):
    return font_manager.FontProperties(family=family(), size=size, weight="bold" if bold else "normal")


def plain(text):
    """Text as it is: a dollar sign would otherwise start a formula in matplotlib."""
    return str(text).replace("$", r"\$")


def shown(text):
    """Text as it is drawn: the reports' symbols with their subscripts."""
    return SYMBOL.sub(r"\1$_{\\mathregular{\2}}$", plain(text))


@lru_cache(maxsize=8192)
def text_width(text, size, bold=False):
    """The width in points of a line of text as it is drawn: measured, not counted.

    A count of characters lets a name of wide letters run off the page.
    """
    from matplotlib.textpath import TextToPath

    width = lambda words: TextToPath().get_text_width_height_descent(words, _face(size, bold), ismath=False)[0]
    # A subscript is drawn at 0.7 of the size, without the underscore that marks it.
    return width(SYMBOL.sub(r"\1", text)) + sum(0.7 * width(found.group(2)) for found in SYMBOL.finditer(text))


def wrap(text, size, room, *, bold=False, first=None):
    """``text`` as lines no wider than ``room`` points (the first no wider than ``first``).

    Lines break at spaces, never at a hyphen (the scope statement is kept word for word)
    or at a no-break space,
    and inside a word only where the word alone is wider than a line, as a long file or
    case name without spaces is. Nothing is cut off.
    """
    lines, line = [], ""
    limit = lambda: room if lines or first is None else first
    for word in re.split(r"[ \t\r\n]+", str(text).strip()):
        while True:
            trial = f"{line} {word}" if line else word
            if text_width(trial, size, bold) <= limit():
                line = trial
                break
            if line:
                lines.append(line)
                line = ""
                continue
            # The word alone is too wide: as many of its characters as fit, then the rest.
            cut = next((k for k in range(len(word) - 1, 0, -1) if text_width(word[:k], size, bold) <= limit()), 1)
            lines.append(word[:cut])
            word = word[cut:]
            if not word:
                break
    if line or not lines:
        lines.append(line)
    return lines


def _letter(index):
    return f"({chr(97 + index)})"


class Document:
    """Pages of one size with a common head and foot, written from top to bottom."""

    #: Size, step to the next line and gap to the content, of a section, a heading and a minor heading.
    LOOKS = {1: (16, 20, 14), 2: (12.5, 16, 12), 3: (10.5, 14, 5)}

    def __init__(self, tool, label, case, foot):
        self.tool, self.label, self.case, self.foot = tool, label, case, foot
        self.subject = None      # the kind of result, also readable in the file's properties
        self.pages, self.y = [], TOP
        self.blocks = []         # what the pages say, in order, for the web page
        self.marks = []          # the entries of the contents: level, title, page, height, name on the web page
        self._waiting, self._part, self._sub, self._annex = [], 0, 0, 0
        self.figures = self.tables = 0
        self.links = []          # on the contents pages: page, box, mark
        self._finished = False
        self.page()

    # ---- the page
    def page(self):
        self.pages.append(self._sheet())
        self.y = TOP

    def _sheet(self):
        """An empty page with its head."""
        fig = Figure(figsize=(WIDTH / 72, HEIGHT / 72))
        FigureCanvasPdf(fig)
        self.rect(0, 0, WIDTH, 46, NAVY, fig=fig)
        self.text("OpenNAOE", LEFT, 28.5, 15, "white", bold=True, fig=fig)
        self.text(self.tool, LEFT + text_width("OpenNAOE", 15, True) + 16, 28.5, 12, "white", fig=fig)
        self.text(self.label, RIGHT, 28.5, 10, "white", align="right", fig=fig)
        return fig

    @property
    def fig(self):
        return self.pages[-1]

    def text(self, text, x, y, size, color=INK, *, bold=False, align="left", up=False, fig=None, literal=False):
        """A line of text with its baseline at ``y``."""
        (fig or self.fig).text(x / WIDTH, 1 - y / HEIGHT, plain(text) if literal else shown(text), color=color, ha=align,
                               va="baseline", rotation=90 if up else 0, rotation_mode="anchor", fontproperties=_face(size, bold))

    def rect(self, x, y, width, height, color, *, fig=None):
        """A filled box with its upper edge at ``y``."""
        fig = fig or self.fig
        fig.add_artist(Rectangle((x / WIDTH, 1 - (y + height) / HEIGHT), width / WIDTH, height / HEIGHT,
                                 transform=fig.transFigure, color=color, linewidth=0))

    def stroke(self, x, y, color=AXIS, width=0.65, style="-", *, fig=None):
        fig = fig or self.fig
        fig.add_artist(Line2D(np.asarray(x) / WIDTH, 1 - np.asarray(y) / HEIGHT, transform=fig.transFigure,
                              color=color, linewidth=width, linestyle=style, solid_capstyle="butt"))

    def left_on_page(self):
        """What is left of this page, with the headings that wait for the next content taken off."""
        return BOTTOM - self.y - sum(self._above(mark) for mark in self._waiting)

    # ---- headings, which wait for the content below them and move to the next page with it
    def _above(self, mark):
        if mark["kind"] == "intro":
            return 14 * len(wrap(mark["title"], 9.5, ROOM)) + 7
        size, step, after = self.LOOKS[mark["level"]]
        return len(wrap(mark["title"], size, ROOM, bold=True)) * step + after + (6 if mark["level"] < 3 else 0)

    def _numbered(self, mark):
        if mark["kind"] == "section":
            self._part, self._sub = (self._part + 1 if isinstance(self._part, int) else 1), 0
            return f"{self._part} {mark['title']}"
        if mark["kind"] == "appendix":
            self._part, self._sub, self._annex = chr(65 + self._annex), 0, self._annex + 1
            return f"Appendix {self._part} {mark['title']}"
        if mark["level"] == 2:
            self._sub += 1
            return f"{self._part}.{self._sub} {mark['title']}"
        return mark["title"]

    def space(self, height):
        """Room for ``height`` points of content below the headings that wait, or a new page."""
        waiting, self._waiting = self._waiting, []
        heads = sum(self._above(mark) for mark in waiting)
        fresh = any(mark.get("fresh") for mark in waiting)
        if (fresh and self.y > TOP) or self.y + heads + min(height, BOTTOM - TOP - heads) > BOTTOM:
            self.page()
        for mark in waiting:
            if mark["kind"] == "intro":
                self._paragraph(mark["title"], None, 9.5, INK)
                continue
            level, title = mark["level"], self._numbered(mark)
            size, step, after = self.LOOKS[level]
            if self.y > TOP:
                self.y += {1: 9, 2: 4}.get(level, 0)
            name = f"part-{len(self.marks) + 1}" if level < 3 else None
            if level < 3:
                self.marks.append({"level": level, "title": title, "page": self.fig, "y": self.y, "name": name})
            self.blocks.append(("heading", level, title, name))
            for line in wrap(title, size, ROOM, bold=True):
                self.text(line, LEFT, self.y + size, size, NAVY, bold=True)
                self.y += step
            if level == 1:
                self.rect(LEFT, self.y + 1, ROOM, 1.1, BLUE)
                self.y += 13
            elif level == 2:
                self.rect(LEFT, self.y, ROOM, 0.7, LINE)
                self.y += 9
            else:
                self.y += after

    def _defer(self, level, title, kind=None, fresh=False):
        if self._waiting and self._waiting[-1]["kind"] == "intro":
            self.space(0)  # a text before a heading is not dropped
        while self._waiting and self._waiting[-1]["level"] >= level:
            fresh = self._waiting.pop().get("fresh", False) or fresh  # nothing followed it
        self._waiting.append({"level": level, "title": title, "kind": kind, "fresh": fresh})

    def section(self, title):
        # The contents follow the first page, so the first section starts a page.
        self._defer(1, title, "section", fresh=self._part == 0 and not self._waiting)

    def appendix(self, title):
        self._defer(1, title, "appendix", fresh=self._annex == 0 and not any(m["kind"] == "appendix" for m in self._waiting))

    def heading(self, title):
        self._defer(2, title)

    def minor(self, title):
        self._defer(3, title)

    # ---- text
    def title(self, text):
        """The title of the first page: smaller for a long one, then on as many lines as it needs."""
        size = 21
        while size > 13 and len(wrap(text, size, ROOM, bold=True)) > 1:
            size -= 1
        self.blocks.append(("title", text))
        for line in wrap(text, size, ROOM, bold=True):
            self.text(line, LEFT, self.y + size, size, NAVY, bold=True, literal=True)
            self.y += size * 1.19
        self.rect(LEFT, self.y + 3, ROOM, 0.8, LINE)
        self.y += 14

    def lead(self, text):
        """What the report is, in bold below its title."""
        self.blocks.append(("lead", text))
        for line in wrap(text, 9.5, ROOM, bold=True):
            self.text(line, LEFT, self.y + 10, 9.5, BLUE, bold=True)
            self.y += 14
        self.y += 4

    def intro(self, text):
        """A short text that stays on the page of the figure or table that follows it."""
        self._waiting.append({"level": 9, "title": text, "kind": "intro"})

    def paragraph(self, text, *, lead=None, size=9.5, color=INK):
        self.space(size * 1.47 * min(len(self._lines(text, size, ROOM, lead)), 12) + 4)
        self._paragraph(text, lead, size, color)

    def _paragraph(self, text, lead, size, color):
        step = size * 1.47
        lines = self._lines(text, size, ROOM, lead)
        self.blocks.append(("p", text, lead, color == MUTED))
        for index, line in enumerate(lines):
            if self.y + step > BOTTOM:
                self.page()
            self._write(line, LEFT, size, color, lead if index == 0 else None)
            self.y += step
        self.y += 7

    def cautions(self, items, *, size=9):
        """What limits a result, each with its lead in bold: one box on the page, a note for each on the web page."""
        if not items:
            return
        step, gap = size * 1.42, 4
        laid = [(lead, self._lines(f"{lead} {text}", size, ROOM - 24, lead)) for lead, text in items]
        height = step * sum(len(lines) for _, lines in laid) + gap * (len(laid) - 1) + 13
        self.space(height)
        self.blocks += [("caution", f"{lead} {text}", lead) for lead, text in items]
        self.rect(LEFT, self.y, ROOM, height, WARM)
        self.rect(LEFT, self.y, 2, height, AMBER)
        self.y += 6
        for index, (lead, lines) in enumerate(laid):
            self.y += gap if index else 0
            for k, line in enumerate(lines):
                self._write(line, LEFT + 12, size, INK, lead if k == 0 else None)
                self.y += step
        self.y += 14

    @staticmethod
    def _lines(text, size, room, lead):
        # The bold lead is wider than the same words in the weight of the text.
        return wrap(text, size, room, first=room - (text_width(lead, size, True) - text_width(lead, size)) if lead else None)

    def _write(self, line, x, size, color, lead):
        if lead and line.startswith(lead):
            self.text(lead, x, self.y + size, size, color, bold=True)
            x += text_width(lead, size, True) + text_width("a a", size) - text_width("aa", size)
            line = line[len(lead):].lstrip()
        self.text(line, x, self.y + size, size, color)

    # ---- tables
    def table(self, head, rows, label=None, *, widths=None, numeric=(), size=9):
        """A table with a dark head and striped rows; ``numeric`` columns stand to the right.

        ``widths`` are the shares of the columns. A table that goes on repeats its head.
        """
        rows = [tuple(str(cell) for cell in row) for row in rows]
        widths = widths or [1] * len(head)
        widths = [ROOM * share / sum(widths) for share in widths]
        name = None
        if label:
            self.tables += 1
            name = f"Table {self.tables}. {label}"
        step = size + 3
        lay = lambda row, bold=False: [wrap(cell, size, width - 8, bold=bold) for cell, width in zip(row, widths)]
        tall = lambda cells: 6 + step * max(len(cell) for cell in cells)
        header, laid = lay(head, True), [lay(row) for row in rows]
        caption = wrap(name, 9.2, ROOM, bold=True) if name else []
        above = 13 * len(caption) + (5 if caption else 0) + tall(header)
        kept = laid if len(laid) <= 12 else laid[:3]  # a short table stays whole
        self.space(above + min(sum(map(tall, kept)), 270))
        self.blocks.append(("table", name, tuple(head), rows, tuple(numeric)))

        def row(cells, color, *, bold=False, tone=None):
            height = tall(cells)
            if tone:
                self.rect(LEFT, self.y, ROOM, height, tone)
            x = LEFT
            for j, (cell, width) in enumerate(zip(cells, widths)):
                for k, line in enumerate(cell):
                    self.text(line, x + width - 4 if j in numeric else x + 4, self.y + size + 3 + k * step, size, color,
                              bold=bold, align="right" if j in numeric else "left")
                x += width
            self.y += height

        def start(again=False):
            for line in ([wrap(name + " (continued)", 9.2, ROOM, bold=True)[0]] if again and name else caption):
                self.text(line, LEFT, self.y + 10, 9.2, BLUE, bold=True)
                self.y += 13
            self.y += 5 if caption else 0
            row(header, "white", bold=True, tone=NAVY)

        start()
        for index, cells in enumerate(laid):
            # The last row is not left alone on the next page.
            below = tall(laid[-1]) if index == len(laid) - 2 else 0
            if self.y + tall(cells) + below > BOTTOM:
                self.rect(LEFT, self.y, ROOM, 0.6, LINE)
                self.page()
                start(True)
            row(cells, INK, tone=None if index % 2 else SOFT)
        self.rect(LEFT, self.y, ROOM, 0.6, LINE)
        self.y += 14

    # ---- figures
    def caption_height(self, text):
        lead = f"Figure {self.figures + 1}."
        return len(self._lines(f"{lead} {text}", 8.8, ROOM, lead)) * 12 + 12

    def drawing_room(self, caption):
        """Maximum figure height on a fresh page, keeping the heading, introduction and caption with it."""
        return BOTTOM - TOP - sum(self._above(mark) for mark in self._waiting) - self.caption_height(caption)

    def _caption(self, text, description, top):
        self.figures += 1
        lead, size = f"Figure {self.figures}.", 8.8
        # The mark of the project on every picture, level with the letters of the panels.
        self.text("OpenNAOE", RIGHT, top + 8, 6.5, MUTED, bold=True, align="right")
        self.blocks.append(("figure", lead, text, description, self.fig, (LEFT - 2, top - 1, RIGHT + 2, self.y + 1)))
        self.y += 2
        for index, line in enumerate(self._lines(f"{lead} {text}", size, ROOM, lead)):
            if index == 0:
                self.text(lead, LEFT, self.y + 9, size, INK, bold=True)
                self.text(line[len(lead):].lstrip(), LEFT + text_width(lead, size, True) + 3.4, self.y + 9, size, MUTED)
            else:
                self.text(line, LEFT, self.y + 9, size, MUTED)
            self.y += 12
        self.y += 10

    def drawing(self, height, draw, caption, description):
        """A figure of ``height`` points; ``draw(document, top)`` draws it on the page."""
        self.space(height + self.caption_height(caption))
        top = self.y
        draw(self, top)
        self.y = top + height
        self._caption(caption, description, top)

    def axes(self, x, y, width, height, *, frame=True):
        """Axes with their upper left corner at ``x``, ``y``: a full frame with ticks inside it on all sides."""
        axes = self.fig.add_axes((x / WIDTH, 1 - (y + height) / HEIGHT, width / WIDTH, height / HEIGHT))
        axes.patch.set_visible(False)
        for spine in axes.spines.values():
            spine.set(color=AXIS, linewidth=0.65, visible=frame)
        axes.tick_params(which="both", direction="in", top=frame, right=frame, left=frame, bottom=frame, color=AXIS, labelcolor=AXIS,
                         labelsize=7.8, labelfontfamily=family(), pad=3, labelleft=frame, labelbottom=frame)
        axes.tick_params(which="major", length=3.6, width=0.5)
        axes.tick_params(which="minor", length=1.9, width=0.5)
        return axes

    def ticks(self, axes, across=6, up=5):
        """Round values on both axes, short ticks between them, and no offset taken off the labels."""
        for axis, count in ((axes.xaxis, across), (axes.yaxis, up)):
            axis.set_major_locator(MaxNLocator(count, steps=[1, 2, 2.5, 5, 10], min_n_ticks=2))
            axis.set_minor_locator(AutoMinorLocator())
            form = ScalarFormatter(useOffset=False)
            form.set_powerlimits((-4, 6))
            axis.set_major_formatter(form)
            axis.get_offset_text().set_fontproperties(_face(7.8))

    def panel(self, x, y, letter, note=""):
        """The letter of a panel, with what it shows."""
        if letter:
            self.text(letter, x, y, 8.6, AXIS, bold=True)
            x += text_width(letter + " ", 8.6, True) + 1
        if note:
            self.text(note, x, y, 8.2, AXIS)

    def titles(self, axes, x, y, width, height, across, up):
        """The quantity and unit of both axes of the box, that of the upright one clear of its numbers."""
        low, high = sorted(axes.get_ylim())
        numbers = axes.yaxis.get_major_formatter().format_ticks([v for v in axes.yaxis.get_major_locator()() if low <= v <= high])
        plain_numbers = [re.sub(r"\$\\mathdefault\{(.*)\}\$", r"\1", item) for item in numbers]
        gap = min(40, max(22, 10 + max((text_width(item, 7.8) for item in plain_numbers), default=0)))
        if across:
            self.text(across, x + width / 2, y + height + 21.5, 8.2, AXIS, align="center")
        if up:
            self.text(up, x - gap, y + height / 2, 8.2, AXIS, align="center", up=True)

    def key(self, items):
        """One key for the panels of a figure, in the middle above them: (name, colour, style, width)."""
        wide = [text_width(name, 8.4) + 38 for name, *_ in items]
        x = LEFT + (ROOM - sum(wide) + 14) / 2
        for (name, color, style, width), step in zip(items, wide):
            if style == "box":
                self.rect(x + 3, self.y + 2.5, 14, 7, color)
            else:
                self.stroke([x, x + 19], [self.y + 6] * 2, color, width, style)
            self.text(name, x + 24, self.y + 9, 8.4, AXIS)
            x += step
        self.y += 17

    def plots(self, panels, caption, description, *, columns=2, height=160, key=()):
        """Line plots that share a key: ``panels`` are functions of their axes with what stands beside them.

        Each panel is a dict: ``draw(axes)``, ``x`` and ``y`` (quantity and unit), ``note``.
        """
        columns = min(columns, len(panels))
        count = -(-len(panels) // columns)
        letters, gap, side = len(panels) > 1, 12, 48
        wide = (ROOM - gap * (columns - 1)) / columns
        self.space((17 if key else 0) + height * count + self.caption_height(caption))
        top = self.y
        if key:
            self.key(key)
        for index, panel in enumerate(panels):
            x, y = LEFT + (index % columns) * (wide + gap), self.y + (index // columns) * height
            box = (x + side, y + (13 if letters or panel.get("note") else 5), wide - side - 10, height - (13 if letters or panel.get("note") else 5) - 32)
            axes = self.axes(*box)
            panel["draw"](axes)
            self.ticks(axes, 9 if columns == 1 else 5, 5)
            self.panel(box[0], y + 9, _letter(index) if letters else "", panel.get("note", ""))
            self.titles(axes, *box, panel["x"], panel["y"])
        self.y += height * count
        self._caption(caption, description, top)

    def picture(self, x, y, width, height, pixels):
        """An image stored as pixels, in the box."""
        axes = self.axes(x, y, width, height, frame=False)
        axes.set_axis_off()
        axes.imshow(pixels, extent=(0, 1, 0, 1), aspect="auto", interpolation="none")
        return axes

    def bar(self, x, y, width, colors, low, high, title):
        """A colour bar with its title below it; ``colors`` is a matplotlib colour map."""
        axes = self.axes(x, y, width, 7)
        axes.imshow(np.linspace(0, 1, 256)[None, :], cmap=colors, extent=(low, high, 0, 1), aspect="auto", interpolation="nearest")
        axes.tick_params(which="both", left=False, right=False, labelleft=False)
        axes.xaxis.set_major_locator(MaxNLocator(7, steps=[1, 2, 2.5, 5, 10]))
        axes.xaxis.set_major_formatter(ScalarFormatter(useOffset=False))
        self.text(title, x + width / 2, y + 28, 8.2, AXIS, align="center")

    # ---- the end: contents, feet, links
    def _contents(self):
        """The contents, after the first page. The entries have the pages that the sections finally took."""
        order = self.pages
        self.pages = [self._sheet()]
        self.text("Contents", LEFT, TOP + 16, 16, NAVY, bold=True)
        self.rect(LEFT, TOP + 21, ROOM, 1.1, BLUE)
        self.y = TOP + 32
        placed = []
        for mark in self.marks:
            major = mark["level"] == 1
            if self.y + 19 > BOTTOM:
                self.pages.append(self._sheet())
                self.y = TOP
            if major and self.y > TOP + 36:
                self.y += 4
            placed.append((self.fig, self.y, mark, major))
            self.y += 15 if major else 13.4
        sheets = self.pages
        pages = [order[0], *sheets, *order[1:]]
        for fig, y, mark, major in placed:
            x, size, color = LEFT + (0 if major else 16), 10 if major else 9.2, NAVY if major else INK
            number = str(pages.index(mark["page"]) + 1)
            label = wrap(mark["title"], size, ROOM - 60 - (0 if major else 16), bold=major)[0]
            self.text(label, x, y + 10, size, color, bold=major, fig=fig)
            self.text(number, RIGHT, y + 10, size, color, bold=major, align="right", fig=fig)
            a, b = x + text_width(label, size, major) + 5, RIGHT - text_width(number, size, major) - 5
            if b > a:
                self.stroke([a, b], [y + 9.4] * 2, "#aab6c3", 0.5, (0, (0.6, 4.2)), fig=fig)
            self.links.append((fig, (LEFT, y, RIGHT, y + 13), mark))
        self.pages = pages

    def finish(self):
        """The contents and the foot of every page, once."""
        if self._finished:
            return
        if self._waiting and self._waiting[-1]["kind"] == "intro":
            self.space(0)
        self._finished, self._waiting = True, []
        self._contents()
        total, room = len(self.pages), ROOM - 70
        name, foot = self.case, self.foot + "  ·  "
        if text_width(foot + name, 8.5) > room:  # the whole name is on the first page
            while name and text_width(foot + name + "…", 8.5) > room:
                name = name[:-1]
            name += "…"
        for number, fig in enumerate(self.pages, 1):
            self.rect(LEFT, 794, ROOM, 0.7, LINE, fig=fig)
            self.text(foot + name, LEFT, 813, 8.5, MUTED, fig=fig, literal=True)
            self.text(f"Page {number} of {total}", RIGHT, 813, 8.5, MUTED, align="right", fig=fig)

    # ---- the two files
    def pdf(self, author, creator):
        """The bytes of the PDF file, with its bookmarks and the links of its contents."""
        self.finish()
        buffer = io.BytesIO()
        # The date is given in UTC: from a local time without its zone, matplotlib writes the zone's
        # summer offset all year.
        metadata = {"Title": f"{self.label}: {self.case}", "Author": author, "Creator": creator, "CreationDate": datetime.now(timezone.utc)}
        if self.subject:
            metadata["Subject"] = self.subject
        # TrueType fonts keep every character as text. Text copied from matplotlib's Type 3 fonts,
        # the default, loses the minus signs, ρ, ≤ and en dashes.
        with WRITING, rc_context({"pdf.fonttype": 42}), PdfPages(buffer, metadata=metadata) as pages:
            for fig in self.pages:
                pages.savefig(fig, dpi=PICTURE_DPI)
            self._navigation(pages._ensure_file())
        return buffer.getvalue()

    def _navigation(self, file):
        """Bookmarks for the sections, and links from the contents to them.

        Matplotlib's writer has neither. The links join the page's own annotations; the catalogue,
        written when the file was opened, is written again with the bookmarks, and the table of the
        file's objects gives the later one.
        """
        number = {id(fig): index for index, fig in enumerate(self.pages)}
        target = lambda mark: [file.pageList[number[id(mark["page"])]], Name("XYZ"), None, HEIGHT - mark["y"] + 14, None]
        for fig, (x0, y0, x1, y1), mark in self.links:
            file._annotations[number[id(fig)]][1].append({
                "Type": Name("Annot"), "Subtype": Name("Link"), "Border": [0, 0, 0],
                "Rect": [x0, HEIGHT - y1, x1, HEIGHT - y0], "Dest": target(mark),
            })
        chapters = []
        for mark in self.marks:
            if mark["level"] == 1:
                chapters.append((mark, []))
            elif chapters:
                chapters[-1][1].append((mark, []))

        def branch(items, parent):
            names = [file.reserveObject("bookmark") for _ in items]
            for index, (mark, below) in enumerate(items):
                entry = {"Title": mark["title"], "Parent": parent, "Dest": target(mark)}
                if index:
                    entry["Prev"] = names[index - 1]
                if index + 1 < len(names):
                    entry["Next"] = names[index + 1]
                if below:
                    inner = branch(below, names[index])
                    entry |= {"First": inner[0], "Last": inner[-1], "Count": -len(inner)}
                file.writeObject(names[index], entry)
            return names

        root = {"Type": Name("Catalog"), "Pages": file.pagesObject, "Lang": "en", "ViewerPreferences": {"DisplayDocTitle": True}}
        if chapters:
            outline = file.reserveObject("bookmarks")
            names = branch(chapters, outline)
            file.writeObject(outline, {"Type": Name("Outlines"), "First": names[0], "Last": names[-1], "Count": len(names)})
            root["Outlines"] = outline
        file.writeObject(file.rootObject, root)

    def web(self, footer):
        """The same report as one self-contained web page that a screen reader can follow."""
        self.finish()
        esc = html.escape
        words = lambda text: SYMBOL.sub(r"\1<sub>\2</sub>", esc(str(text)))
        body, drawn = [], {}
        nav = ('<nav aria-label="Contents"><h2>Contents</h2>'
               + "".join(f'<a class="level-{mark["level"]}" href="#{mark["name"]}">{words(mark["title"])}</a>' for mark in self.marks) + "</nav>")
        for block in self.blocks:
            kind = block[0]
            if kind == "title":
                body.append(f"<h1>{esc(block[1])}</h1>")
            elif kind == "lead":
                body.append(f'<p class="lead">{words(block[1])}</p>')
            elif kind == "heading":
                _, level, title, name = block
                if nav and level == 1:
                    body.append(nav)
                    nav = ""
                body.append(f'<h{level + 1}{f" id={chr(34)}{name}{chr(34)}" if name else ""}>{words(title)}</h{level + 1}>')
            elif kind in ("p", "caution"):
                text, lead = block[1], block[2]
                inner = f"<strong>{esc(lead)}</strong>{words(text[len(lead):])}" if lead and text.startswith(lead) else words(text)
                tone = "caution" if kind == "caution" else "small" if block[3] else ""
                body.append(f'<p class="{tone}">{inner}</p>' if tone else f"<p>{inner}</p>")
            elif kind == "table":
                _, name, head, rows, numeric = block
                right = [' class="n"' if j in numeric else "" for j in range(len(head))]
                cells = "".join(f'<th scope="col"{side}>{words(cell)}</th>' for side, cell in zip(right, head))
                lines = "".join(
                    f'<tr><th scope="row"{right[0]}>{words(row[0])}</th>' + "".join(f"<td{side}>{words(cell)}</td>" for side, cell in zip(right[1:], row[1:])) + "</tr>"
                    for row in rows)
                # A table of many columns scrolls inside its own labelled region on a narrow window, which the
                # keyboard can reach and scroll.
                region = f'<div class="scroll" role="region" aria-label="{esc(name or "Table")}" tabindex="0">' if len(head) > 3 else '<div class="wide">'
                body.append(f'{region}<table>{f"<caption>{words(name)}</caption>" if name else ""}<thead><tr>{cells}</tr></thead><tbody>{lines}</tbody></table></div>')
            elif kind == "figure":
                _, lead, text, description, fig, box = block
                if id(fig) not in drawn:
                    drawn[id(fig)] = _page_pixels(fig)
                picture = base64.b64encode(_cut(drawn[id(fig)], box)).decode("ascii")
                body.append(f'<figure><img src="data:image/png;base64,{picture}" alt="{esc(description)}"><figcaption><b>{lead}</b> {words(text)}</figcaption></figure>')
        return (
            '<!doctype html>\n<html lang="en">\n<head><meta charset="utf-8">'
            '<meta name="viewport" content="width=device-width, initial-scale=1">'
            f"<title>{esc(self.label)}: {esc(self.case)}</title><style>{WEB_STYLE}</style></head>\n<body>\n"
            f"<header><strong>OpenNAOE</strong><span>{esc(self.tool)}</span><span>{esc(self.label)}</span></header>\n"
            "<main>\n" + "\n".join(body) + "\n</main>\n"
            f"<footer>{esc(footer)}</footer>\n</body>\n</html>\n"
        ).encode("utf-8")


WEB_STYLE = (
    "body{margin:0;font:15.5px/1.55 Arial,Helvetica,sans-serif;color:#182b40;background:#fff}"
    "header{background:#112c3c;color:#fff;padding:14px 32px;display:flex;flex-wrap:wrap;gap:4px 18px;align-items:baseline}"
    "header strong{font-size:21px}header span{font-size:16px}header span:last-child{margin-left:auto;font-size:14px}"
    "main{max-width:54rem;margin:0 auto;padding:22px 32px 32px}"
    "h1{color:#112c3c;font-size:30px;line-height:1.2;margin:8px 0 12px;padding-bottom:8px;border-bottom:1px solid #d5dde6}"
    "h2{color:#112c3c;font-size:23px;border-bottom:2px solid #0a58a8;padding-bottom:4px;margin:40px 0 14px}"
    "h3{color:#112c3c;font-size:18px;border-bottom:1px solid #d5dde6;padding-bottom:3px;margin:28px 0 12px}"
    "h4{color:#112c3c;font-size:16px;margin:20px 0 6px}p{margin:8px 0 12px}.lead{color:#0a58a8;font-weight:bold}.small{color:#55647a;font-size:14px}"
    ".caution{background:#fff6e5;border-left:4px solid #b9770e;padding:9px 14px;margin:0 0 8px}sub{font-size:.72em;line-height:0}"
    "nav{margin:26px 0 8px;columns:2;column-gap:44px}nav h2{column-span:all;margin-top:26px}"
    "nav a{display:block;color:#182b40;text-decoration:none;padding:2px 0 2px 20px;break-inside:avoid}nav a.level-1{font-weight:bold;padding-left:0;margin-top:5px}"
    "nav a:hover{color:#0a58a8;text-decoration:underline}a:focus-visible,.scroll:focus-visible{outline:2px solid #3576aa;outline-offset:2px}"
    ".scroll{overflow-x:auto}.scroll,.wide{margin:12px 0 20px}table{border-collapse:collapse;width:100%;font-size:14.5px;border-bottom:1px solid #d5dde6}"
    "caption{text-align:left;color:#0a58a8;font-weight:bold;padding:0 0 6px}th,td{text-align:left;vertical-align:top;padding:5px 9px;font-weight:400}"
    "thead th{background:#112c3c;color:#fff;font-weight:bold}tbody tr:nth-child(odd){background:#f2f5f9}.n{text-align:right;font-variant-numeric:tabular-nums}"
    "figure{margin:20px 0 28px}img{display:block;width:100%;height:auto}figcaption{font-size:14px;color:#55647a;margin-top:6px}figcaption b{color:#182b40}"
    "footer{max-width:54rem;margin:0 auto;padding:12px 32px 28px;color:#55647a;font-size:13px;border-top:1px solid #d5dde6}"
    # Identifiers (a run's 32 characters, a time stamp) and long case names wrap.
    "header,h1,h2,h3,p,footer,td{overflow-wrap:anywhere}.scroll td{overflow-wrap:normal}"
    "@media (max-width:640px){nav{columns:1}header{padding:12px 14px}header span:last-child{margin-left:0}main{padding:10px 14px 22px}footer{padding:12px 14px 24px}th,td{padding:4px 6px}}"
    "@media print{header{-webkit-print-color-adjust:exact;print-color-adjust:exact}thead th,tbody tr,.caution{-webkit-print-color-adjust:exact;print-color-adjust:exact}figure,tr{break-inside:avoid}}"
)


def _page_pixels(fig):
    """A page drawn once as pixels, from which each of its figures is cut."""
    from matplotlib.backends.backend_agg import FigureCanvasAgg

    dpi = fig.get_dpi()
    fig.set_dpi(WEB_DPI)
    try:
        canvas = FigureCanvasAgg(fig)
        canvas.draw()
        return np.asarray(canvas.buffer_rgba()).copy()
    finally:
        fig.set_dpi(dpi)
        FigureCanvasPdf(fig)


def _cut(pixels, box):
    """The part of a drawn page inside ``box`` (points), as PNG bytes: the picture the PDF shows."""
    from PIL import Image

    scale = WEB_DPI / 72
    x0, y0, x1, y1 = (max(0, round(value * scale)) for value in box)
    buffer = io.BytesIO()
    Image.fromarray(pixels[y0:y1, x0:x1]).convert("RGB").save(buffer, format="png", optimize=False)
    return buffer.getvalue()


def page_texts(document):
    """What each page says, in the order drawn: for the tests, which cannot read a PDF's text."""
    from matplotlib.text import Text

    words = lambda text: re.sub(r"\$_\{\\mathregular\{(\w+)\}\}\$", r"_\1", text)
    return [[words(item.get_text()) for item in fig.findobj(Text) if item.get_text()] for fig in document.pages]
