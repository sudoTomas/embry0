"""Question cards: embry0 asks people through interactive chat cards (spec 2026-12-10).

The core here is chat-agnostic:

- :mod:`embry0.interactive.card`: the :class:`~embry0.interactive.card.Card` a person sees, whatever the chat;
- :mod:`embry0.interactive.builders`: one builder per kind of subject, from the subject to a card;
- :mod:`embry0.interactive.channel`: the interface an interactive chat platform implements;
- :mod:`embry0.interactive.actions`: what answering a press gives back;
- :mod:`embry0.interactive.sender`: the outbox, which sends each stored card through its channel.

The core never imports a platform's module: a platform's adapter imports the core.
"""
