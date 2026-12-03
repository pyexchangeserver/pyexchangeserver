"""Mail settings: the Auto-Reply writer and the Viewing / Composing preferences.

WRITE TABLE (what the settings sheet stores, and what stores the same):

=========================  =========================================  ==============================
What                       Stored as                                  Same as
=========================  =========================================  ==============================
Auto-Reply on / off,       the user's ``OofSettings`` row: ``state``  EWS SetUserOofSettings, EAS
dates, messages, audience  (disabled / enabled / scheduled),          Settings/Oof Set
                           ``start_utc`` / ``end_utc``, the replies
                           (HTML), ``external_audience``;
                           ``oof.note_reenabled`` on a re-enable
Viewing, Composing         ``web_pref`` rows ``mail.*`` (web only)    no protocol carries them
=========================  =========================================  ==============================

The Auto-Reply writer is the web's OWN version of ``ews/operations/setuseroofsettings.py`` and
follows its rules: a ``Scheduled`` state needs both a start and an end, the end after the start
and in the future (ErrorInvalidScheduledOofDuration otherwise); replies are stored as HTML
([MS-OXWOOF] replies are HTML; a plain text typed in the form is converted); a Set that leaves the
internal audience on (EWS has no switch for it). Differences by design: the form always sends every
field (EWS only the ones present), and "on with no dates" is ``Enabled`` while "on with both dates"
is ``Scheduled`` -- the two states EWS names. The row is the same one the phone's Settings/Oof and
the Mac's Out of Office read, and ``oof.maybe_oof_reply`` answers from it at delivery.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime
from zoneinfo import ZoneInfo

from sqlalchemy.orm import Session

from ....content.textconv import html_to_text, text_to_html
from ....oof import oof_active, save_oof_settings
from ....store import OofSettings, OofState
from ...core.dates import long_date
from ...core.prefs import delete_pref, set_pref
from .model import (
    MARK_READ_CHOICES,
    PREF_INCLUDE_ORIGINAL,
    PREF_MARK_READ,
    PREF_REMOTE_ALL,
    PREF_REMOTE_PREFIX,
    PREF_SIGNATURE,
    PREF_SIGNATURE_ON,
    PREF_THREADS,
    SIGNATURE_MAX,
)

AUDIENCES = ("none", "known", "all")
AUDIENCE_LABELS = {
    "none": "No one outside",
    "known": "People in my contacts",
    "all": "Everyone",
}
REPLY_MAX = 10_000
#: What ``<input type="datetime-local">`` sends.
LOCAL_FORMAT = "%Y-%m-%dT%H:%M"


@dataclass(frozen=True, slots=True)
class AutoReply:
    """The Auto-Reply form's values, display-ready (dates in the user's zone)."""

    enabled: bool = False
    start: str = ""
    end: str = ""
    internal: str = ""
    external: str = ""
    audience: str = "all"
    #: The line under the form ("Your auto-reply response is currently inactive.").
    status: str = "Your auto-reply response is currently inactive."


def _plain(reply: str, body_type: str) -> str:
    """A stored reply as the plain text the form edits."""
    if not reply:
        return ""
    return html_to_text(reply, links=False).strip() if body_type.upper() == "HTML" else reply


def _local(when: datetime | None, zone: ZoneInfo) -> str:
    return when.astimezone(zone).strftime(LOCAL_FORMAT) if when is not None else ""


def _active(settings: OofSettings, now: datetime) -> bool:
    """Whether the engine replies right now: ``oof.oof_active``'s rule (Enabled always;
    Scheduled inside its window; never a half-open window)."""
    return oof_active(settings, now)


def status_line(settings: OofSettings | None, zone: ZoneInfo, clock: str, now: datetime) -> str:
    if settings is None or settings.state == OofState.DISABLED:
        return "Your auto-reply response is currently inactive."
    if _active(settings, now):
        if settings.state == OofState.SCHEDULED and settings.end_utc is not None:
            return f"Your auto-reply is on until {long_date(settings.end_utc, zone, clock=clock)}."
        return "Your auto-reply is on."
    if settings.start_utc is not None and settings.start_utc > now:
        return f"Your auto-reply starts {long_date(settings.start_utc, zone, clock=clock)}."
    return "Your auto-reply response is currently inactive."


def load_auto_reply(
    session: Session, user_id: int, zone: ZoneInfo, clock: str, now: datetime | None = None
) -> AutoReply:
    settings = session.get(OofSettings, user_id)
    now = now or datetime.now(UTC)
    if settings is None:
        return AutoReply(status=status_line(None, zone, clock, now))
    return AutoReply(
        enabled=settings.state != OofState.DISABLED,
        start=_local(settings.start_utc, zone),
        end=_local(settings.end_utc, zone),
        internal=_plain(settings.internal_reply, settings.internal_body_type),
        external=_plain(settings.external_reply, settings.external_body_type),
        audience=settings.external_audience if settings.external_audience in AUDIENCES else "all",
        status=status_line(settings, zone, clock, now),
    )


def _parse_local(text: str, zone: ZoneInfo) -> datetime | None | str:
    """``datetime-local`` text in the user's zone as UTC; ``None`` for empty; ``""`` for junk."""
    text = text.strip()
    if not text:
        return None
    try:
        return datetime.strptime(text[:16], LOCAL_FORMAT).replace(tzinfo=zone).astimezone(UTC)
    except ValueError:
        return ""


def _same_text(typed: str, stored: str, body_type: str) -> bool:
    """Whether the form's text for a reply is the text the form showed for the stored one (the
    browser sends line breaks as CRLF): then the reply was not edited and is left as it is."""

    def norm(text: str) -> str:
        return text.replace("\r\n", "\n").replace("\r", "\n").strip()

    return norm(typed) == norm(_plain(stored, body_type))


def _html_reply(text: str) -> str:
    """A reply typed as text, stored as the HTML [MS-OXWOOF] says replies are (nothing wrapped
    around an empty one)."""
    stripped = text.strip()
    return text_to_html(stripped, document=False) if stripped else ""


def save_auto_reply(
    session: Session,
    user_id: int,
    form: AutoReply,
    zone: ZoneInfo,
    now: datetime | None = None,
) -> list[str]:
    """Write the user's Auto-Reply; the problems (nothing written) or ``[]``."""
    now = now or datetime.now(UTC)
    start = _parse_local(form.start, zone)
    end = _parse_local(form.end, zone)
    problems: list[str] = []
    if start == "" or end == "":
        problems.append("That date is not valid.")
    elif (start is None) != (end is None):
        problems.append("Give both a start and an end, or leave both empty.")
    elif isinstance(start, datetime) and isinstance(end, datetime):
        if end <= start:
            problems.append("The end must be after the start.")
        elif form.enabled and end <= now:
            problems.append("The end must be in the future.")  # ErrorInvalidScheduledOofDuration
    if form.audience not in AUDIENCES:
        problems.append("Choose who gets the reply outside your organisation.")
    if len(form.internal) > REPLY_MAX or len(form.external) > REPLY_MAX:
        problems.append("A reply can have at most 10,000 characters.")
    if problems:
        return problems
    assert start is None or isinstance(start, datetime)
    assert end is None or isinstance(end, datetime)
    stored = session.get(OofSettings, user_id)  # None: a new row, whose replies are empty
    if not form.enabled:
        state = OofState.DISABLED
    elif start is not None and end is not None:
        state = OofState.SCHEDULED
    else:
        state = OofState.ENABLED
    # The form shows a reply as plain text. A reply the user did not change is not written back: a
    # Mac-set HTML reply would lose its links and formatting to the plain-text round trip.
    # One that was changed is stored as the HTML [MS-OXWOOF] says replies are.
    replies: dict[str, str] = {}
    if (
        stored is None
        or not stored.internal_reply
        or not _same_text(form.internal, stored.internal_reply, stored.internal_body_type)
    ):
        replies["internal_reply"] = _html_reply(form.internal)
        replies["internal_body_type"] = "HTML"
    if (
        stored is None
        or not stored.external_reply
        or not _same_text(form.external, stored.external_reply, stored.external_body_type)
    ):
        replies["external_reply"] = _html_reply(form.external)
        replies["external_body_type"] = "HTML"
    save_oof_settings(
        session,
        user_id,
        state=state,
        start_utc=start,
        end_utc=end,
        external_audience=form.audience,
        internal_enabled=True,  # EWS has no switch for the internal audience
        **replies,
    )
    return []


# --------------------------------------------------------------------------------------------
# Viewing and Composing
# --------------------------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class ViewingForm:
    mark_read: str
    threads: bool
    remote_all: bool


@dataclass(frozen=True, slots=True)
class ComposingForm:
    include_original: bool
    signature_on: bool
    signature: str


def save_viewing(session: Session, user_id: int, form: ViewingForm) -> list[str]:
    if form.mark_read not in MARK_READ_CHOICES:
        return ["Choose when messages are marked as read."]
    set_pref(session, user_id, PREF_MARK_READ, form.mark_read)
    set_pref(session, user_id, PREF_THREADS, "1" if form.threads else "0")
    set_pref(session, user_id, PREF_REMOTE_ALL, "1" if form.remote_all else "0")
    return []


def save_composing(session: Session, user_id: int, form: ComposingForm) -> list[str]:
    signature = form.signature.replace("\r\n", "\n").strip()
    if len(signature) > SIGNATURE_MAX:
        return [f"A signature can have at most {SIGNATURE_MAX} characters."]
    set_pref(session, user_id, PREF_INCLUDE_ORIGINAL, "1" if form.include_original else "0")
    set_pref(session, user_id, PREF_SIGNATURE_ON, "1" if form.signature_on else "0")
    set_pref(session, user_id, PREF_SIGNATURE, signature)
    return []


def forget_sender(session: Session, user_id: int, key: str) -> bool:
    """Stop always loading remote content for one sender (``key`` is the pref's own key)."""
    suffix = key[len(PREF_REMOTE_PREFIX) :]
    if not key.startswith(PREF_REMOTE_PREFIX) or len(suffix) != 32:
        return False
    if not all(ch in "0123456789abcdef" for ch in suffix):
        return False
    delete_pref(session, user_id, key)
    return True
