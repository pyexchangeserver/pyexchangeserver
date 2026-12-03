"""The security verify tests for the ops findings."""

from __future__ import annotations

import sys

#: These check the box's file modes and run the OPS shell tooling (umask and permission bits,
#: bash, file owners, the box's paths): the Linux server only, like ``tests/ops``
#: (``tests/conftest.py``). The Windows smoke job collects the whole suite, so they are left
#: out there; the other OPS verify tests run on Windows too.
_LINUX_ONLY = [
    "test_ops_database_files_world_readable.py",
    "test_ops_restore_tools_world_readable_copies.py",
    "test_ops_downgrade_hint_fixed_tmp_path.py",
    "test_ops_deploy_lock_in_shared_directory.py",
    "test_ops_rspamd_password_on_command_line.py",
]
collect_ignore = _LINUX_ONLY if sys.platform == "win32" else []
