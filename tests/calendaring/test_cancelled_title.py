"""The title an attendee's calendar item takes when the organizer cancels the meeting.

The owner's call (2026-10-13): a cancelled meeting is retitled "Canceled: X" on the attendee's
calendar, so the iPhone and the Mac both show it. ``cancelled_meeting_title`` is the whole rule, a
pure function of the item's current subject, the CANCEL VEVENT's SUMMARY and (for one spelling
tie-break) the CANCEL mail's Subject. Delivery and both protocols are tested elsewhere
(``test_delivery_cancel.py``, ``scenarios/test_c23_cancelled_title.py``).
"""

from __future__ import annotations

import pytest

from pyexchangeserver.content.imip import cancelled_meeting_title

GOOGLE_MAIL_SUBJECT = "Canceled event: Sprint review @ Mon Jul 27, 2026 9am (alice@example.com)"


def test_the_outlook_form_is_kept_not_doubled() -> None:
    """An Exchange/Outlook organizer's SUMMARY already reads "Canceled: X"."""
    assert (
        cancelled_meeting_title(
            "Sprint review", "Canceled: Sprint review", "Canceled: Sprint review"
        )
        == "Canceled: Sprint review"
    )


@pytest.mark.parametrize(
    "summary",
    [
        "Cancelled: Sprint review",  # the UK spelling
        "CANCELLED:Sprint review",  # no space, upper case
        "canceled: Sprint review",
        "Canceled event: Sprint review",
    ],
)
def test_any_cancel_prefix_is_kept_whatever_its_spelling(summary: str) -> None:
    assert cancelled_meeting_title("Sprint review", summary) == summary


def test_the_google_form_is_prefixed_and_never_takes_the_mail_subject() -> None:
    """Google leaves SUMMARY = "X"; its mail Subject ("Canceled event: X @ <date> (<attendee>)")
    must not become the title."""
    assert (
        cancelled_meeting_title("Sprint review", "Sprint review", GOOGLE_MAIL_SUBJECT)
        == "Canceled: Sprint review"
    )


def test_the_apple_form_is_prefixed() -> None:
    assert (
        cancelled_meeting_title("Sprint review", "Sprint review", "Sprint review")
        == "Canceled: Sprint review"
    )


@pytest.mark.parametrize(
    "localized",
    ["Abgesagt: Sprint review", "Annulé : Sprint review", "已取消：Sprint review"],
)
def test_a_localized_organizer_prefix_is_kept(localized: str) -> None:
    """Longer than the item's subject and ends with it behind a colon-terminated label."""
    assert cancelled_meeting_title("Sprint review", localized) == localized


def test_a_renamed_meeting_that_ends_with_the_old_title_is_still_prefixed() -> None:
    """ "Weekly Review" (once "Review") is a new title, not a localized prefix: no colon label."""
    assert cancelled_meeting_title("Review", "Weekly Review") == "Canceled: Weekly Review"


def test_a_meeting_renamed_then_cancelled_takes_the_new_title() -> None:
    """The copy still holds "X" but the CANCEL names the renamed meeting "Y"."""
    assert cancelled_meeting_title("X", "Y", "Y") == "Canceled: Y"


def test_the_ms_ascal_cancel_is_found_by_the_mail_subject() -> None:
    """[MS-ASCAL] S02_TC05: SUMMARY "Cancelled:" + subject under the mail Subject "CANCELLED:" +
    subject, and the calendar item is then looked up by that exact (case-sensitive) Subject."""
    assert (
        cancelled_meeting_title("subject-1", "Cancelled:subject-1", "CANCELLED:subject-1")
        == "CANCELLED:subject-1"
    )


def test_the_mail_subject_only_settles_spelling() -> None:
    """A mail Subject that is not the SUMMARY up to case is never used."""
    assert cancelled_meeting_title("X", "Y", "Z") == "Canceled: Y"
    assert cancelled_meeting_title("X", "X", "Canceled: X") == "Canceled: X"
    assert cancelled_meeting_title("X", "", "Canceled: X") == "Canceled: X"  # (no SUMMARY at all)


@pytest.mark.parametrize(
    ("current", "summary", "mail_subject"),
    [
        ("Sprint review", "Sprint review", "Sprint review"),  # Apple
        ("Sprint review", "Sprint review", GOOGLE_MAIL_SUBJECT),  # Google
        ("Sprint review", "Canceled: Sprint review", "Canceled: Sprint review"),  # Outlook
        ("Sprint review", "Abgesagt: Sprint review", "Abgesagt: Sprint review"),  # localized
        ("subject-1", "Cancelled:subject-1", "CANCELLED:subject-1"),  # MS-ASCAL
        ("X", "Y", "Y"),  # renamed, then cancelled
        ("Review", "Weekly Review", "Weekly Review"),
        ("", "", ""),
    ],
)
def test_a_repeated_cancel_changes_nothing(current: str, summary: str, mail_subject: str) -> None:
    """The copy carries the cancelled bit after the first CANCEL; the second finds the title set."""
    first = cancelled_meeting_title(current, summary, mail_subject)
    second = cancelled_meeting_title(first, summary, mail_subject, already_cancelled=True)
    assert second == first


def test_a_repeat_that_names_no_new_title_leaves_the_current_one() -> None:
    """Already cancelled, and the CANCEL says nothing the copy does not hold."""
    assert cancelled_meeting_title("Abgesagt: X", "", already_cancelled=True) == "Abgesagt: X"
    assert cancelled_meeting_title("Abgesagt: X", "Abgesagt: X", already_cancelled=True) == (
        "Abgesagt: X"
    )


def test_a_first_cancel_whose_summary_is_the_current_subject_is_prefixed() -> None:
    """The same inputs without the cancelled bit are the Google/Apple first CANCEL."""
    assert cancelled_meeting_title("Abgesagt: X", "Abgesagt: X") == "Canceled: Abgesagt: X"


def test_an_empty_subject_becomes_canceled_with_no_trailing_space() -> None:
    assert cancelled_meeting_title("", "") == "Canceled:"
    assert cancelled_meeting_title("", "   ", "") == "Canceled:"
    assert cancelled_meeting_title("   ", "") == "Canceled:"
    assert cancelled_meeting_title("Canceled:", "") == "Canceled:"


def test_an_empty_subject_takes_the_summary_when_the_cancel_has_one() -> None:
    assert cancelled_meeting_title("", "Sprint review") == "Canceled: Sprint review"


def test_surrounding_whitespace_is_dropped() -> None:
    assert (
        cancelled_meeting_title(" Sprint review ", "  Sprint review ") == "Canceled: Sprint review"
    )
    assert cancelled_meeting_title("Sprint review", " Canceled: Sprint review ") == (
        "Canceled: Sprint review"
    )
