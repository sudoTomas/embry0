"""A question card: what embry0 shows a person in a chat, whatever the chat (spec 2026-12-10, section 4).

A :class:`Card` is platform-neutral. It holds a title, a body and facts; the
buttons (:class:`CardOption`), at most one of them recommended; an optional
note, a text box some buttons take; images and links; and, for a digest,
:class:`CardItem` rows that each carry their own subject and up to two
buttons. A platform's renderer turns it into that platform's card.

A card says only what is shown. What pressing a button does is its builder's
:class:`~embry0.interactive.builders.BuiltCard`, kept on the card's row and
never sent to the chat, whose card data carries embry0 ids only.
"""

from __future__ import annotations

from typing import Final, Literal, get_args

from pydantic import BaseModel, ConfigDict, Field, model_validator

#: The kind of subject a card is about, as ``question_cards.subject_kind`` holds it.
SubjectKind = Literal["input", "pause", "merge", "ask", "digest", "info"]
SUBJECT_KINDS: Final[tuple[SubjectKind, ...]] = get_args(SubjectKind)
#: How a card shows its subject's state: open while it waits, and what happened once it does not (section 7.5).
View = Literal["open", "answered", "timed_out", "expired", "superseded", "withdrawn", "refused", "working"]
VIEWS: Final[tuple[View, ...]] = get_args(View)
#: How much a card asks for attention (section 5.5).
Level = Literal["info", "success", "warning", "attention"]
#: How a button looks: positive for the way forward, destructive for one that throws work away.
Style = Literal["default", "positive", "destructive"]
#: Whether a button takes the card's note: ``none`` leaves it, ``optional`` sends what is written,
#: ``required`` needs something written.
NoteUse = Literal["none", "optional", "required"]

#: The most buttons a card offers: five answers, which leaves a sixth action for the card's link.
MAX_OPTIONS: Final = 5
#: The most buttons a digest's row offers.
MAX_ITEM_OPTIONS: Final = 2
#: The most images a card carries (section 11).
MAX_IMAGES: Final = 4
#: The longest a button's label may be.
LABEL_MAX: Final = 80
#: An option's or an item's id: it travels in the card's data to the chat and back, so it is short and plain.
ID_PATTERN: Final = r"^[a-z0-9][a-z0-9_-]{0,39}$"
#: How much of a card's body :meth:`Card.shrunk` keeps.
SHRUNK_BODY: Final = 1000


class _Part(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class CardFact(_Part):
    """One line of a card's facts: ``Repository: acme/widgets``."""

    label: str = Field(min_length=1, max_length=LABEL_MAX)
    value: str


class CardOption(_Part):
    """A button. Its id is what a press sends back; at most one option of a card, or of a row, is recommended."""

    id: str = Field(pattern=ID_PATTERN)
    label: str = Field(min_length=1, max_length=LABEL_MAX)
    style: Style = "default"
    recommended: bool = False
    note: NoteUse = "none"


class CardNote(_Part):
    """The card's text box. Which buttons take it, and which need it, is each :class:`CardOption`'s ``note``."""

    label: str = Field(min_length=1, max_length=LABEL_MAX)
    placeholder: str = ""


class CardImage(_Part):
    """An image of the card: an object in embry0's storage, served at a signed address the sender makes."""

    object_key: str = Field(min_length=1)
    content_type: Literal["image/png", "image/jpeg"]
    alt: str = ""


class CardLink(_Part):
    """A link the card opens, such as the page its subject lives on."""

    label: str = Field(min_length=1, max_length=LABEL_MAX)
    url: str = Field(pattern=r"^https?://\S+$")


class CardItem(_Part):
    """A digest's row: a subject of its own, and up to two buttons a press answers for that row alone."""

    id: str = Field(pattern=ID_PATTERN)
    subject_kind: SubjectKind
    subject_id: str = Field(min_length=1)
    title: str = Field(min_length=1)
    body: str = ""
    facts: tuple[CardFact, ...] = ()
    options: tuple[CardOption, ...] = Field(default=(), max_length=MAX_ITEM_OPTIONS)

    @model_validator(mode="after")
    def _buttons(self) -> CardItem:
        _check_options(self.options, where=f"row {self.id!r}")
        if any(o.note != "none" for o in self.options):
            raise ValueError(f"row {self.id!r}: a row's buttons take no note")
        return self


class Card(_Part):
    title: str = Field(min_length=1)
    body: str = ""
    level: Level = "info"
    facts: tuple[CardFact, ...] = ()
    options: tuple[CardOption, ...] = Field(default=(), max_length=MAX_OPTIONS)
    note: CardNote | None = None
    images: tuple[CardImage, ...] = Field(default=(), max_length=MAX_IMAGES)
    links: tuple[CardLink, ...] = ()
    items: tuple[CardItem, ...] = ()

    @model_validator(mode="after")
    def _consistent(self) -> Card:
        _check_options(self.options, where="the card")
        takes_note = [o for o in self.options if o.note != "none"]
        if takes_note and self.note is None:
            raise ValueError(f"option {takes_note[0].id!r} takes a note, and the card has none")
        if self.note is not None and not takes_note:
            raise ValueError("the card has a note, and no option takes it")
        ids = [item.id for item in self.items]
        if len(set(ids)) != len(ids):
            raise ValueError("each row of a card has an id of its own")
        return self

    @property
    def note_required(self) -> bool:
        """Whether every button that takes the note needs it, so a chat can refuse an empty one itself."""
        takes = [o for o in self.options if o.note != "none"]
        return bool(takes) and all(o.note == "required" for o in takes)

    def shrunk(self) -> Card:
        """The card without its images and with its body cut to :data:`SHRUNK_BODY` characters: what a chat that
        refused the card as too large is sent once more (section 7.3)."""
        body = self.body if len(self.body) <= SHRUNK_BODY else self.body[: SHRUNK_BODY - 1].rstrip() + "…"
        return self.model_copy(update={"images": (), "body": body})


def _check_options(options: tuple[CardOption, ...], *, where: str) -> None:
    ids = [o.id for o in options]
    if len(set(ids)) != len(ids):
        raise ValueError(f"{where}: each button has an id of its own")
    if sum(o.recommended for o in options) > 1:
        raise ValueError(f"{where}: at most one button is recommended")
