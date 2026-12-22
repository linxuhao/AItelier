---
name: driver
description: The human's $driver command (bind, listen, pause, stop, list, status) of the aitelier-driver plugin. Use only when the human typed $driver and it reached you.
---

The plugin's hook answers `$driver …` itself, before a model sees it. That this text reached you
means one of two things. Tell the human which one fits, and do nothing else:

- The command was not alone in the message. It works only as the whole message, on one line, such
  as `$driver listen`.
- The plugin's hooks do not run, because the human has not trusted them yet. They open `/hooks`,
  trust the hooks of aitelier-driver, and start the session again. An update of the plugin asks for this again.

Only the human can bind a session, and only the human can open letters that were closed by hand.
You have the tools driver_listen and driver_pause.
