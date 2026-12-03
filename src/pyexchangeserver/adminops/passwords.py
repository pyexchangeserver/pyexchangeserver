"""The password policy and generator.

The policy applies to a password a person sets on the web: self-service change, and the admin's
reset. At least :data:`MIN_LENGTH` characters, not containing the local part of the account's
address, not on the bundled list of common passwords (``data/common_passwords.txt``), not a
repeated or sequential pattern. The command line is NOT subject to it (root may set anything).

:func:`problems` returns plain sentences meant to be shown to the person; :func:`strength` scores
0 to 4 for a meter; :func:`generate` makes a strong one the admin can hand over.
"""

from __future__ import annotations

import functools
import re
import secrets
import unicodedata
from importlib import resources

#: Shortest password accepted.
MIN_LENGTH = 12
#: Longest: the sign-in forms read at most 1024 characters, and nobody types more than this.
MAX_LENGTH = 200
#: Letters and digits a person can read aloud (no 0/O, 1/l/I).
_ALPHABET = "abcdefghjkmnpqrstuvwxyz23456789"
GENERATED_GROUPS = 4
GENERATED_GROUP_LENGTH = 4

_FOLD = re.compile(r"[\W_]+")


@functools.cache
def common_passwords() -> frozenset[str]:
    """The bundled list, folded the way :func:`fold` folds a candidate."""
    text = resources.files(__package__ or "pyexchangeserver.adminops").joinpath(
        "data/common_passwords.txt"
    )
    words = set()
    for line in text.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if line and not line.startswith("#"):
            words.add(fold(line))
    return frozenset(words)


@functools.cache
def _common_leet() -> frozenset[str]:
    return frozenset(_leet_fold(w) for w in common_passwords())


_LEET = str.maketrans(
    {"0": "o", "1": "l", "3": "e", "4": "a", "5": "s", "7": "t", "@": "a", "$": "s", "!": "i"}
)


def fold(text: str) -> str:
    """Lower case, accents off, symbols and spaces out: ``Pa55 word!`` and ``pa55word`` meet."""
    plain = unicodedata.normalize("NFKD", text).casefold()
    return _FOLD.sub("", "".join(ch for ch in plain if not unicodedata.combining(ch)))


def _leet_fold(text: str) -> str:
    plain = unicodedata.normalize("NFKD", text).casefold()
    plain = "".join(ch for ch in plain if not unicodedata.combining(ch)).translate(_LEET)
    return _FOLD.sub("", plain)


def _repetitive(password: str) -> bool:
    """Three or fewer different characters, or a block of up to four repeated (``abcabcabcabc``)."""
    folded = fold(password)
    if len(set(folded)) <= 3:
        return True
    return any(folded == (folded[:size] * len(folded))[: len(folded)] for size in range(1, 5))


def _sequential(password: str) -> bool:
    """A run of 8 or more consecutive characters (``12345678``, ``abcdefgh``, reversed too)."""
    run = 1
    last_step = 0
    for before, after in zip(password, password[1:], strict=False):
        step = ord(after) - ord(before)
        if step in (1, -1) and (run == 1 or step == last_step):
            run += 1
            last_step = step
            if run >= 8:
                return True
        else:
            run = 1
            last_step = 0
    return False


def local_part(address: str) -> str:
    return address.split("@", 1)[0]


def problems(password: str, address: str = "", *, current: str | None = None) -> list[str]:
    """Why ``password`` is not acceptable for the account ``address``, as sentences (empty: fine).

    ``current`` is the password being replaced: the new one must differ from it.
    """
    found: list[str] = []
    if any(unicodedata.category(ch).startswith("C") for ch in password):
        return ["Use only printable characters."]
    if len(password) < MIN_LENGTH:
        found.append(f"Use at least {MIN_LENGTH} characters.")
    if len(password) > MAX_LENGTH:
        found.append(f"Use at most {MAX_LENGTH} characters.")
    if current is not None and password == current:
        found.append("Choose a password different from the current one.")
    name = fold(local_part(address)) if address else ""
    if len(name) >= 3 and name in fold(password):
        found.append("Do not use the name of your address in the password.")
    if len(password) >= MIN_LENGTH:
        folded = fold(password)
        common = common_passwords()
        if folded in common or _leet_fold(password) in _common_leet():
            found.append("That is a very common password. Choose another.")
        elif _repetitive(password) or _sequential(password):
            found.append("Avoid repeated or sequential characters.")
    return found


def strength(password: str, address: str = "") -> int:
    """0 (refused) to 4 (strong), for a meter. A password the policy refuses scores 0 or 1."""
    if problems(password, address):
        return 1 if len(password) >= MIN_LENGTH else 0
    classes = sum(
        bool(re.search(pattern, password))
        for pattern in (r"[a-z]", r"[A-Z]", r"[0-9]", r"[^A-Za-z0-9]")
    )
    words = len(re.findall(r"[A-Za-z]+", password))
    score = 2
    if len(password) >= 16 or classes >= 3:
        score += 1
    if len(password) >= 20 or (len(password) >= 16 and classes >= 3) or words >= 4:
        score += 1
    return min(score, 4)


def generate() -> str:
    """A strong password someone can read out: four groups of four from an unambiguous alphabet
    (about 78 bits), e.g. ``k7mq-x3ra-9dpw-hn4c``."""
    groups = [
        "".join(secrets.choice(_ALPHABET) for _ in range(GENERATED_GROUP_LENGTH))
        for _ in range(GENERATED_GROUPS)
    ]
    return "-".join(groups)
