"""SRS (Sender Rewriting Scheme) codec — pure, DNS-free, stdlib-only.

Every timestamp-sensitive test passes an explicit ``now=`` so results never
depend on wall-clock time.
"""

from __future__ import annotations

import pytest

from pyexchangeserver.smtp.srs import (
    SrsBadHash,
    SrsExpired,
    SrsMalformed,
    is_srs,
    srs_forward,
    srs_reverse,
)

SECRET = "correct-horse-battery-staple"
NOW = 1_800_000_000.0  # an arbitrary, fixed instant


@pytest.mark.parametrize(
    "address",
    [
        "alice@ext.com",
        "bob.smith@sub.example.org",
        "user+tag@ext.com",  # a plus-tag origlocal
        "a=b=c@ext.com",  # an origlocal containing "="
        "SRS0=WXYZ=AB=other.example=carol@ext.com",  # a foreign SRS0 as the whole origlocal
    ],
)
def test_round_trip(address: str) -> None:
    wrapped = srs_forward(address, "our.example", SECRET, now=NOW)
    localpart = wrapped.split("@", 1)[0]
    assert wrapped.endswith("@our.example")
    assert is_srs(localpart)
    assert srs_reverse(localpart, SECRET, now=NOW) == address


def test_tampered_mac_raises_bad_hash() -> None:
    wrapped = srs_forward("alice@ext.com", "our.example", SECRET, now=NOW)
    localpart = wrapped.split("@", 1)[0]
    tag, mac, tt, domain, local = localpart.split("=", 4)
    tampered_mac = ("A" if mac[0] != "A" else "B") + mac[1:]
    tampered = "=".join([tag, tampered_mac, tt, domain, local])
    with pytest.raises(SrsBadHash):
        srs_reverse(tampered, SECRET, now=NOW)


def test_wrong_secret_fails_hash() -> None:
    wrapped = srs_forward("alice@ext.com", "our.example", SECRET, now=NOW)
    localpart = wrapped.split("@", 1)[0]
    with pytest.raises(SrsBadHash):
        srs_reverse(localpart, "a-different-secret", now=NOW)


def test_hand_rolled_expired_timestamp_raises_expired() -> None:
    # Mint honestly, then hand-roll a TT 30 days in the past (outside the
    # 21-day window) while recomputing the MAC over that stale TT so the
    # hash itself still validates — isolating the timestamp check.
    from pyexchangeserver.smtp.srs import _mac, _timestamp

    unixdays_now = int(NOW // 86400)
    stale_tt = _timestamp(unixdays_now - 30)
    mac = _mac(SECRET, stale_tt, "ext.com", "alice")
    stale_localpart = f"SRS0={mac}={stale_tt}=ext.com=alice"
    with pytest.raises(SrsExpired):
        srs_reverse(stale_localpart, SECRET, now=NOW)


def test_future_skew_within_one_day_is_accepted() -> None:
    from pyexchangeserver.smtp.srs import _mac, _timestamp

    unixdays_now = int(NOW // 86400)
    tomorrow_tt = _timestamp(unixdays_now + 1)
    mac = _mac(SECRET, tomorrow_tt, "ext.com", "alice")
    localpart = f"SRS0={mac}={tomorrow_tt}=ext.com=alice"
    assert srs_reverse(localpart, SECRET, now=NOW) == "alice@ext.com"


def test_two_days_future_is_rejected() -> None:
    from pyexchangeserver.smtp.srs import _mac, _timestamp

    unixdays_now = int(NOW // 86400)
    future_tt = _timestamp(unixdays_now + 2)
    mac = _mac(SECRET, future_tt, "ext.com", "alice")
    localpart = f"SRS0={mac}={future_tt}=ext.com=alice"
    with pytest.raises(SrsExpired):
        srs_reverse(localpart, SECRET, now=NOW)


@pytest.mark.parametrize(
    "bad_localpart",
    [
        "not-srs-at-all",
        "SRS0=onlyonefield",
        "SRS0=AB=CD",  # too few "=" fields
        "mailto:alice@ext.com",
    ],
)
def test_malformed_local_part_raises_malformed(bad_localpart: str) -> None:
    with pytest.raises(SrsMalformed):
        srs_reverse(bad_localpart, SECRET, now=NOW)


@pytest.mark.parametrize(
    ("localpart", "expected"),
    [
        ("SRS0=ABCD=EF=ext.com=alice", True),
        ("srs0=abcd=ef=ext.com=alice", True),  # case-insensitive
        ("SRS1=ABCD=EF=ext.com=alice", False),
        ("alice", False),
        ("", False),
    ],
)
def test_is_srs(localpart: str, expected: bool) -> None:
    assert is_srs(localpart) is expected


@pytest.mark.parametrize("null_sender", ["", "<>"])
def test_null_return_path_passes_through_unchanged(null_sender: str) -> None:
    assert srs_forward(null_sender, "our.example", SECRET, now=NOW) == ""


def test_already_srs_is_rewrapped_not_chained() -> None:
    """A first-cut policy choice (documented in srs_forward's docstring):
    an already-SRS0 envelope_from is re-wrapped as a plain SRS0 of the whole
    thing rather than nested per the real SRS1 scheme. The previous SRS0's
    entire local-part (its own "=" signs included) survives as the new
    origlocal, and round-trips back out exactly."""
    already_srs = "SRS0=WXYZ=AB=other.example=carol@some-other-forwarder.example"
    wrapped = srs_forward(already_srs, "our.example", SECRET, now=NOW)
    localpart = wrapped.split("@", 1)[0]
    assert wrapped.endswith("@our.example")
    assert srs_reverse(localpart, SECRET, now=NOW) == already_srs


def test_forward_rejects_addressless_sender() -> None:
    with pytest.raises(SrsMalformed):
        srs_forward("not-an-address", "our.example", SECRET, now=NOW)


# --------------------------------------------------------------------------- #
# The wider check, the separator, and the old 4-character form
# --------------------------------------------------------------------------- #


# What the old ``srs_forward`` returned for these senders at KAT_NOW (with SECRET), copied from
# that code before it was changed: a 4-character check over the date, domain and local part run
# together. KAT_NOW is 2026-11-01 12:00 UTC, before LEGACY_MAC_UNTIL.
KAT_NOW = 1_793_534_400.0
MINTED_BEFORE_MAIL_1 = [
    ("alice@ext.com", "SRS0=SxVW=IW=ext.com=alice"),
    ("a=b=c@ext.com", "SRS0=JhBx=IW=ext.com=a=b=c"),
    ("User+Tag@Mixed.Example", "SRS0=RUl7=IW=Mixed.Example=User+Tag"),
]


def _old_form(address: str, now: float) -> str:
    """``address`` in the old 4-character form as minted at ``now`` (by ``_legacy_mac``, which the
    test of ``MINTED_BEFORE_MAIL_1`` pins to what the old code produced)."""
    from pyexchangeserver.smtp.srs import _legacy_mac, _timestamp

    local, _, domain = address.rpartition("@")
    tt = _timestamp(int(now // 86400))
    return f"SRS0={_legacy_mac(SECRET, tt, domain, local)}={tt}={domain}={local}"


@pytest.mark.parametrize(
    "shift",
    [
        pytest.param(1, id="last-character-of-the-domain-moves-into-the-local-part"),
        pytest.param(4, id="four-characters-move"),
        pytest.param(-1, id="first-character-of-the-local-part-moves-into-the-domain"),
    ],
)
def test_the_check_covers_where_the_domain_ends(shift: int) -> None:
    """The check used to cover the date, domain and local part run together, so a holder
    of one valid address could move the boundary between domain and local part ('bcd.example' +
    'x' is 'bcd.exampl' + 'ex') and still pass. Now the boundary is part of what is checked."""
    wrapped = srs_forward("long@bcd.example", "our.example", SECRET, now=NOW)
    tag, mac, tt, domain, local = wrapped.split("@", 1)[0].split("=", 4)
    assert (domain, local) == ("bcd.example", "long")
    cut = len(domain) - shift
    moved = "=".join([tag, mac, tt, (domain + local)[:cut], (domain + local)[cut:]])
    assert moved != wrapped.split("@", 1)[0]
    with pytest.raises(SrsBadHash):
        srs_reverse(moved, SECRET, now=NOW)


def test_a_domain_holding_an_at_sign_is_malformed() -> None:
    """The check puts '@' between its fields, which only tells them apart while no domain holds
    one. The callers cut the local part at the first '@', so none ever does; the codec says so
    too."""
    wrapped = srs_forward("alice@ext.com", "our.example", SECRET, now=NOW)
    tag, mac, tt, _domain, local = wrapped.split("@", 1)[0].split("=", 4)
    with pytest.raises(SrsMalformed):
        srs_reverse("=".join([tag, mac, tt, "ext@com", local]), SECRET, now=NOW)


@pytest.mark.parametrize("length", [0, 1, 3, 5, 6, 7, 9, 28])
def test_a_check_of_any_other_length_is_malformed(length: int) -> None:
    """Only the two lengths the code has ever minted exist: 8 now, and the old 4."""
    wrapped = srs_forward("alice@ext.com", "our.example", SECRET, now=NOW)
    tag, mac, tt, domain, local = wrapped.split("@", 1)[0].split("=", 4)
    resized = ((mac * 4)[:length]) if length else ""
    with pytest.raises(SrsMalformed):
        srs_reverse("=".join([tag, resized, tt, domain, local]), SECRET, now=NOW)


@pytest.mark.parametrize(("original", "minted"), MINTED_BEFORE_MAIL_1)
def test_an_address_the_old_code_minted_still_decodes(original: str, minted: str) -> None:
    """Forwards made before the deploy carry exactly this kind of Return-Path, and their bounces
    must still arrive during the grace period: these are the old code's own outputs, frozen."""
    assert srs_reverse(minted, SECRET, now=KAT_NOW) == original


def test_an_address_minted_before_the_change_is_decoded_until_the_end_date() -> None:
    """Bounces of forwards made just before the deploy still arrive: the 4-character form stays
    valid until LEGACY_MAC_UNTIL (it can only have been minted before the deploy, so by then every
    one of them is past its own 21 days anyway)."""
    from pyexchangeserver.smtp import srs

    until = srs.LEGACY_MAC_UNTIL.timestamp()
    minted_at = until - 5 * 86400
    old = _old_form("alice@ext.com", minted_at)
    assert srs_reverse(old, SECRET, now=minted_at) == "alice@ext.com"
    assert srs_reverse(old, SECRET, now=until - 60) == "alice@ext.com"


def test_the_old_form_is_refused_from_the_end_date_even_with_a_right_check() -> None:
    """After LEGACY_MAC_UNTIL a 4-character check is not decoded at all (not even a right one, and
    with a date that is still inside the 21 days), so it can no longer be guessed at 24 bits."""
    from pyexchangeserver.smtp import srs

    until = srs.LEGACY_MAC_UNTIL.timestamp()
    old = _old_form("alice@ext.com", until + 3600)
    with pytest.raises(SrsExpired):
        srs_reverse(old, SECRET, now=until + 3600)
    # a new-form address minted at the same instant is untouched by the end date
    new = srs_forward("alice@ext.com", "our.example", SECRET, now=until + 3600).split("@", 1)[0]
    assert srs_reverse(new, SECRET, now=until + 3600) == "alice@ext.com"


def test_a_wrong_old_check_is_still_a_bad_hash_during_the_grace_period() -> None:
    from pyexchangeserver.smtp import srs

    minted_at = srs.LEGACY_MAC_UNTIL.timestamp() - 5 * 86400
    old = _old_form("alice@ext.com", minted_at)
    tag, mac, tt, domain, local = old.split("=", 4)
    wrong = ("A" if mac[0] != "A" else "B") + mac[1:]
    with pytest.raises(SrsBadHash):
        srs_reverse("=".join([tag, wrong, tt, domain, local]), SECRET, now=minted_at)


def test_the_old_form_gets_no_longer_life_than_its_own_21_days() -> None:
    """The grace period does not stretch the date window: an old address older than 21 days is
    expired whatever the end date says."""
    from pyexchangeserver.smtp import srs

    now = srs.LEGACY_MAC_UNTIL.timestamp() - 3600
    old = _old_form("alice@ext.com", now - 30 * 86400)
    with pytest.raises(SrsExpired):
        srs_reverse(old, SECRET, now=now)
