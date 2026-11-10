"""What an alert mail says, as blocks: paragraphs and tables, with code in them.

A mail has room that a desktop notification or a phone's push does not: a
whole sentence about what happened, a table of the nodes that failed, the
command to run next set apart as code.  So a mail's body is built once, as a
`Mail` of `Text` paragraphs and `Table` s (an alert's detail says which, in its
``report``), and rendered twice: `Mail.plain`, for ``format = "text"`` and the plain
part of an HTML mail, and `Mail.html`.

The plain rendering is Markdown-like on purpose (code in backticks, tables
with pipes): it reads well as is in a mail client that shows plain text in a
fixed-width font, and renders if someone pastes it into Markdown.  Nothing is
hard-wrapped: a run directory is a long path, and a client wraps a paragraph
to its window anyway.

The HTML uses inline styles only, since mail clients drop ``<style>`` blocks and
external sheets, and escapes everything it shows: paths and factor values come
from the user's config, and an alert from a newer scut from anywhere.
"""

from __future__ import annotations

from dataclasses import dataclass
from html import escape

#: Set apart from the words around it, and broken anywhere rather than
#: widening the mail: a run directory is longer than a phone's screen.
CODE_STYLE = "background: #f2f2f2; padding: 0 3px; border-radius: 3px; overflow-wrap: anywhere"


@dataclass(frozen=True, slots=True)
class Code:
    """A path, a command or a name, set in a fixed-width font."""

    text: str


@dataclass(frozen=True, slots=True)
class Text:
    """A paragraph, or a table's cell: plain words and `Code` in turn."""

    parts: tuple[str | Code, ...]

    @classmethod
    def of(cls, *parts: str | Code) -> Text:
        return cls(parts)

    def plain(self) -> str:
        return "".join(f"`{p.text}`" if isinstance(p, Code) else p for p in self.parts)

    def html(self) -> str:
        return "".join(
            f'<code style="{CODE_STYLE}">{escape(p.text)}</code>'
            if isinstance(p, Code)
            else escape(p)
            for p in self.parts
        )

    def block_html(self) -> str:
        """The text as a paragraph of its own."""
        return f"<p>{self.html()}</p>"


@dataclass(frozen=True, slots=True)
class Table:
    """A table with a header row; every row has as many cells as the header."""

    header: tuple[Text, ...]
    rows: tuple[tuple[Text, ...], ...]

    def plain(self) -> str:
        """A Markdown pipe table, its columns padded to line up in a fixed-width font."""
        cells = [[c.plain() for c in self.header]] + [[c.plain() for c in r] for r in self.rows]
        widths = [max(len(row[i]) for row in cells) for i in range(len(self.header))]

        def line(row: list[str]) -> str:
            return "| " + " | ".join(c.ljust(w) for c, w in zip(row, widths, strict=True)) + " |"

        rule = "|" + "|".join("-" * (w + 2) for w in widths) + "|"
        return "\n".join([line(cells[0]), rule, *(line(r) for r in cells[1:])])

    def block_html(self) -> str:
        cell = "border: 1px solid #bbb; padding: 4px 8px; text-align: left"
        head = "".join(
            f'<th style="{cell}; background: #f2f2f2">{c.html()}</th>' for c in self.header
        )
        body = "".join(
            "<tr>" + "".join(f'<td style="{cell}">{c.html()}</td>' for c in row) + "</tr>"
            for row in self.rows
        )
        return (
            '<table style="border-collapse: collapse; margin: 0 0 1em 0">'
            f"<thead><tr>{head}</tr></thead><tbody>{body}</tbody></table>"
        )


Block = Text | Table


@dataclass(frozen=True, slots=True)
class Mail:
    """A mail's body: the sentence that opens it, then the rest."""

    #: What happened, to which campaign; set off by the severity's colour in HTML.
    opening: Text
    blocks: tuple[Block, ...]

    def plain(self) -> str:
        """The body as plain text, a blank line between blocks."""
        return "\n\n".join(b.plain() for b in (self.opening, *self.blocks)) + "\n"

    def html(self, colour: str) -> str:
        """The body as an HTML document, the opening beside a bar of `colour`."""
        rest = "".join(b.block_html() for b in self.blocks)
        return (
            '<html><body style="font-family: sans-serif; line-height: 1.4">'
            f'<p style="border-left: 4px solid {colour}; padding-left: 8px">'
            f"{self.opening.html()}</p>{rest}</body></html>\n"
        )
