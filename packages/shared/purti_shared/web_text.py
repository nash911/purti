"""Takes the readable words out of HTML."""

import re
from html.parser import HTMLParser

_HIDDEN = {"script", "style", "noscript", "template", "svg", "head"}
_NEW_LINE = {"p", "div", "br", "li", "tr", "h1", "h2", "h3", "h4", "h5", "h6", "section", "table"}


class _Words(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.parts: list[str] = []
        self._hidden = 0
        self._cells = 0  # Open table cells.
        self._first_cell = True

    def handle_starttag(self, tag: str, attrs: object) -> None:
        self._hidden += tag in _HIDDEN
        if tag in ("td", "th"):
            # A form keeps each label and its value in one cell, so a cell stays on one line.
            self.parts.append(" " if self._first_cell else " | ")
            self._first_cell = False
            self._cells += 1
        elif tag in ("table", "tr"):
            self.parts.append("\n")
            self._cells, self._first_cell = 0, True
        elif tag in _NEW_LINE:
            self.parts.append(" " if self._cells else "\n")

    def handle_endtag(self, tag: str) -> None:
        if tag in _HIDDEN and self._hidden:
            self._hidden -= 1
        elif tag in ("td", "th"):
            self._cells = max(0, self._cells - 1)
        elif tag == "table":
            self.parts.append("\n")

    def handle_data(self, data: str) -> None:
        if not self._hidden:
            in_table = self._cells or not data.strip()
            self.parts.append(" ".join(data.splitlines()) if in_table else data)


def text_of(html: str) -> str:
    words = _Words()
    words.feed(html)
    words.close()
    lines = (" ".join(line.split()) for line in "".join(words.parts).splitlines())
    return re.sub(r"\*\*", "", "\n".join(line for line in lines if line))
