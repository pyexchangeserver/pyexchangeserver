"""The admin panels' one way to the privileged helper (``pyx-admin-helper``, spec 2.8).

:func:`helper_client` is called at the moment of use, so a test swaps it for a fake. A panel never
holds a client: it asks :func:`probe` for the helper's state, which is either present (with the
status the helper reported) or absent with the plain reason, and shows the commands to run by hand
when absent. Nothing here raises for an unreachable helper.
"""

from __future__ import annotations

from dataclasses import dataclass

from ....adminops import deployment, selfrestart
from ....adminops.helperclient import (
    HelperClient,
    HelperError,
    HelperRefused,
    HelperUnavailable,
    RestartState,
    ServerStatus,
)

#: the words for an absent helper on a systemd machine; :func:`absent_words` picks the right ones
ABSENT_WORDS = deployment.HELPER_ABSENT


def absent_words() -> str:
    """Why the helper cannot be used: the systemd words, or the container's."""
    return deployment.absent_words()


def helper_client() -> HelperClient:
    return HelperClient()


@dataclass(frozen=True)
class HelperView:
    status: ServerStatus | None
    #: plain words when absent or when it refused the status call
    problem: str = ""
    #: the server may restart itself for a safe apply (a container, or PYEXCHANGE_SELF_RESTART=1)
    self_restart: bool = False
    #: the outcome of the last self-restart, from its marker file
    marker: RestartState | None = None

    @property
    def present(self) -> bool:
        return self.status is not None

    @property
    def can_restart(self) -> bool:
        """A settings apply can be done from the panel: by the helper, or by the server itself."""
        return self.present or self.self_restart

    @property
    def restart(self) -> RestartState | None:
        """The last restart's outcome, from whichever way it was done."""
        if self.status is not None and self.status.restart is not None:
            return self.status.restart
        return self.marker


async def probe() -> HelperView:
    own = deployment.self_restart_enabled()
    marker = selfrestart.current_state(deployment.state_dir()) if own else None
    if deployment.in_docker():
        # no helper in a container: do not even try its socket
        return HelperView(None, absent_words(), own, marker)
    try:
        return HelperView(await helper_client().status(), "", own, marker)
    except HelperUnavailable:
        return HelperView(None, absent_words(), own, marker)
    except HelperRefused as refused:
        return HelperView(
            None, f"The helper refused the status request ({refused.code}).", own, marker
        )
    except HelperError:
        return HelperView(None, absent_words(), own, marker)
