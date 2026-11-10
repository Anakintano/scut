"""The markup an alert mail is made of: a small document tree, and nothing else.

A mail has room that a desktop notification or a phone's push does not: a
whole sentence about what happened, the nodes that failed, the command to run
next set apart as code.  So what a mail says is built once, as a `Document`
(`scut.alerts.messages.mail`, from each kind's ``occasion`` and ``report``),
and written out by a writer (`scut.alerts.writers`): plain text for
``format = "text"`` and the plain part of an HTML mail, HTML for the rest.
This is pandoc's arrangement in miniature: the tree says what each piece *is*
(a lead, a paragraph, a table, a bit of code) and never how it looks, so a
writer is free to show a table as a table or as a list, and a new format is a
new writer, not a change to every kind.

The tree:

* a `Document` is a sequence of blocks;
* a block is a `Lead` (the sentence that opens the mail), a `Paragraph`, or
  a `Table` (a header row, then rows of cells);
* a paragraph, a lead and a table cell each hold a `Text`: plain words and
  `Code` in turn.
"""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True, slots=True)
class Code:
    """A path, a command or a name, set apart from the words around it."""

    text: str


@dataclass(frozen=True, slots=True)
class Text:
    """A run of words and `Code`, in reading order."""

    parts: tuple[str | Code, ...]

    @classmethod
    def of(cls, *parts: str | Code) -> Text:
        return cls(parts)


@dataclass(frozen=True, slots=True)
class Lead:
    """The sentence that opens a mail: what happened, to which campaign."""

    text: Text

    @classmethod
    def of(cls, *parts: str | Code) -> Lead:
        return cls(Text(parts))


@dataclass(frozen=True, slots=True)
class Paragraph:
    text: Text

    @classmethod
    def of(cls, *parts: str | Code) -> Paragraph:
        return cls(Text(parts))


@dataclass(frozen=True, slots=True)
class Table:
    """A header row, then rows; every row has as many cells as the header."""

    header: tuple[Text, ...]
    rows: tuple[tuple[Text, ...], ...]


Block = Lead | Paragraph | Table


@dataclass(frozen=True, slots=True)
class Document:
    blocks: tuple[Block, ...]
