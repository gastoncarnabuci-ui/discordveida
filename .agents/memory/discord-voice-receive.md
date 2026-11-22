---
name: Discord voice reception
description: DAVE encryption requirements for receiving Discord call audio.
---

Discord voice channels use DAVE end-to-end encryption. A voice receiver must decrypt DAVE frames before decoding Opus; joining successfully and playing audio does not prove that incoming audio can be heard.

**Why:** Without DAVE receive support, a bot can appear connected and speak normally while incoming audio is silent or undecodable.

**How to apply:** Keep the DAVE-aware receiver and `davey` compatible with `discord.py`. Before replacing or upgrading that stack, verify incoming audio in a live Discord call because mocked tests cannot validate the DAVE session.
