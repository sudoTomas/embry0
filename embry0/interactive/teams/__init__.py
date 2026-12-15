"""The Microsoft Teams channel of question cards (spec 2026-12-10, section 7).

embry0 is its own Teams bot: it talks to the Bot Connector service directly,
with no Teams SDK (D8):

- :mod:`~embry0.interactive.teams.verifier`: authenticates each request the Bot Connector service sends;
- :mod:`~embry0.interactive.teams.connector`: the thin REST client, with its token acquisition;
- :mod:`~embry0.interactive.teams.credential`: the bot's app credential, from the registry;
- :mod:`~embry0.interactive.teams.renderer`: a card as an Adaptive Card 1.5 with Universal Actions;
- :mod:`~embry0.interactive.teams.channel`: the :class:`~embry0.interactive.channel.InteractiveChannel` they make.

Teams is a platform, as the Telegram channel is, so these are named for it.
"""
