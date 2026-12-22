---
name: driver
description: The human's /driver command (bind, listen, pause, stop, list, status) of the aitelier-driver plugin. Use only when the human typed /driver and it reached you.
---

The plugin's hook carries out `/driver …` itself. If a system message in this turn says that it did,
do what that message says. Otherwise one of these is so; tell the human which one fits, and do nothing else:

- The command was not alone in the message. It works only as the whole message, on one line, such
  as `/driver listen`.
- The plugin's hook does not run: `/hooks` shows whether it is enabled.

Only the human can bind a session, and only the human can open letters that were closed by hand.
You have the tools driver_listen and driver_pause.
