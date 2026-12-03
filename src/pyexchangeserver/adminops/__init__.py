"""The logic of the admin operations, shared by the CLI and the web panel.

It imports ``store``, ``config`` and the like, and never ``web``, ``eas`` or ``ews``, so the two
surfaces cannot diverge.
"""
