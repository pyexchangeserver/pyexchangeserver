"""The Notes model: text rules, cleaning, saving, listing, searching, folders, moving."""

from __future__ import annotations

import re

from pyexchangeserver.ews import serializers as ews_serializers
from pyexchangeserver.store import create_folder
from pyexchangeserver.web.apps.notes import model as m

from .conftest import Box


def _note(box: Box, subject: str, body: str, native: int = 2, fid: int = 0) -> int:
    item = box.write(m.add_note, fid, subject=subject, body=body, native=native)
    return item.mid


def _stored(session, mailbox_id: int, mid: int):  # noqa: ANN001, ANN202
    item = m._note_item(session, mailbox_id, mid)
    assert item is not None
    return (
        item.subject,
        item.native_body_type,
        item.body,
        item.message_class,
        {p.prop_key: p.value_text for p in item.properties},
        m.is_empty(item),
    )


# What macOS Notes stored for an Exchange-account note on 2026-10-23 (an Exchange account offers
# bold, italic and underline only), verbatim.
_MAC_EXCHANGE_NOTE = (
    '<html><head></head><body style="overflow-wrap: break-word; -webkit-nbsp-mode: space; '
    'line-break: after-white-space;">'
    '<span style="caret-color: rgb(0, 0, 0); color: rgb(0, 0, 0); '
    'font-family: -webkit-standard; font-size: medium;">'
    "PYX format test</span><div>"
    '<span style="caret-color: rgb(0, 0, 0); color: rgb(0, 0, 0); '
    'font-family: -webkit-standard; font-size: medium;">'
    "<br></span></div>"
    "<div>"
    '<span style="caret-color: rgb(0, 0, 0); color: rgb(0, 0, 0); '
    'font-family: -webkit-standard; font-size: medium;">'
    "<b>Head 1</b></span></div>"
    "<div>"
    '<span style="caret-color: rgb(0, 0, 0); color: rgb(0, 0, 0); '
    'font-family: -webkit-standard; font-size: medium;">'
    "<b><br></b></span></div>"
    "<div>にっぽんご 🇯🇵"
    '<span style="caret-color: rgb(0, 0, 0); color: rgb(0, 0, 0); '
    'font-family: -webkit-standard; font-size: medium;">'
    "<b><br></b></span></div>"
    "<div><br></div>"
    "<div><i>Italian</i></div>"
    "<div><i><br></i></div>"
    "<div><u>Unders</u></div>"
    "<div><u><br></u></div>"
    "<div>Colour</div>"
    "</body></html>"
)


def test_the_text_rules() -> None:
    text = "  \nWeekend plan\n\nSaturday: hike\nSunday: rest\n"
    assert m.title_of(text) == "Weekend plan"
    assert m.snippet_of(text) == "Saturday: hike Sunday: rest"
    assert m.title_of("") == "" and m.snippet_of("only a title") == ""
    assert len(m.title_of("x" * 400)) == m.SUBJECT_LIMIT
    assert len(m.snippet_of("t\n" + "word " * 100)) == m.SNIPPET_LIMIT
    assert m.note_text("<html><body><div>a</div><div>b</div></body></html>", 2) == "a\nb"
    assert m.note_text("a\r\nb\r\n", 1) == "a\nb"
    assert m.text_blocks("a <b>\n\nc") == "<div>a &lt;b&gt;</div><div><br></div><div>c</div>"
    assert m.editor_fragment(None, 1) == "" and m.editor_fragment("  \n", 1) == ""


def test_markup_is_cleaned_to_what_the_editor_makes() -> None:
    dirty = (
        '<html><head><style>x{}</style></head><body onload="x()">'
        '<div style="position:fixed" class="a" onclick="x()">hi <b>b</b><script>x()</script></div>'
        '<img src="http://evil/x.png"><a href="javascript:x()">j</a><a href="https://ok.example/">ok</a>'
        '<ul class="dashed evil"><li>one</li></ul><!-- c --><table><tr><td>t</td></tr></table>'
        "</body></html>"
    )
    clean = m.clean_fragment(dirty)
    for bad in ("<script", "onclick", "onload", "style", "<img", "javascript:", "<!--", "<table"):
        assert bad not in clean, bad
    assert "<b>b</b>" in clean and 'href="https://ok.example/"' in clean
    assert 'rel="noopener noreferrer"' in clean and "<li>one</li>" in clean
    assert m.document_of("<div>x</div>") == "<html><body><div>x</div></body></html>"
    # the doubled wrapper an iPhone writes is tolerated
    assert m.clean_fragment("<html><html><body><div>x</div></body></html></html>") == "<div>x</div>"


def test_a_new_note_has_the_shape_macos_creates_and_the_key_matches_ews(box: Box) -> None:
    made = box.write(m.create_note, 0)
    assert made.note is not None and made.note.folder == "Notes"
    subject, native, body, message_class, _bag, empty = box.read(_stored, made.note.mid)
    assert (subject, native, message_class) == ("", 2, "IPM.StickyNote")
    assert empty and m.note_text(body, native) == ""
    assert m.MODIFIED_KEY == ews_serializers.MSG_MODIFIED
    assert box.write(m.create_note, 999_999).problem == "no-folder"


def test_save_sets_the_subject_the_body_and_the_edited_flag(box: Box) -> None:
    made = box.write(m.create_note, 0).note
    assert made is not None
    first = box.write(m.save_note, made.mid, made.change_number, "<h1>Plan</h1><div>A</div>")
    assert first.note is not None and first.note.title == "Plan"
    subject, native, body, _class, bag, _empty = box.read(_stored, made.mid)
    assert (subject, native) == ("Plan", 2)
    assert body == "<html><body><h1>Plan</h1><div>A</div></body></html>"
    assert bag == {}  # a first text is the creation
    second = box.write(
        m.save_note, made.mid, first.note.change_number, "<div>New first line</div><div>A</div>"
    )
    assert second.note is not None and second.note.title == "New first line"
    subject, _native, _body, _class, bag, _empty = box.read(_stored, made.mid)
    assert subject == "New first line" and bag == {m.MODIFIED_KEY: "1"}


def test_a_save_that_changes_nothing_writes_nothing_and_a_stale_or_missing_one_is_refused(
    box: Box,
) -> None:
    made = box.write(m.create_note, 0).note
    assert made is not None
    saved = box.write(m.save_note, made.mid, made.change_number, "<div>One</div>").note
    assert saved is not None
    again = box.write(m.save_note, made.mid, saved.change_number, "<div>One</div>")
    assert again.note is not None and again.note.change_number == saved.change_number
    assert (
        box.write(m.save_note, made.mid, made.change_number, "<div>Two</div>").problem == "conflict"
    )
    assert box.write(m.save_note, 10**9, 1, "<div>x</div>").problem == "missing"
    big = "<div>" + "x" * m.HTML_LIMIT + "</div>"
    assert box.write(m.save_note, made.mid, saved.change_number, big).problem == "too-long"
    after = box.read(m.get_note, made.mid)
    assert after is not None and after.html == "<div>One</div>"
    assert box.read(m.note_change_number, made.mid) == saved.change_number
    assert box.read(m.note_change_number, 10**9) is None


def test_a_mac_note_keeps_its_old_subject_until_the_web_saves(box: Box) -> None:
    mid = _note(box, "Old title", "<html><body><div>New first line</div></body></html>")
    row = box.read(lambda s, mb: m.notes_page(s, mb).rows[0])
    assert row.title == "New first line"  # the list shows what the editor shows
    note = box.read(m.get_note, mid)
    assert note is not None
    box.write(m.save_note, mid, note.change_number, "<div>New first line</div>")
    assert box.read(_stored, mid)[0] == "New first line"


def test_a_real_macos_exchange_note_keeps_its_bold_italic_and_underline_through_a_web_save(
    box: Box,
) -> None:
    mid = _note(box, "PYX format test", _MAC_EXCHANGE_NOTE)
    before = box.read(_stored, mid)[2]
    note = box.read(m.get_note, mid)
    assert note is not None
    box.write(m.save_note, mid, note.change_number, note.html)  # the editor saves what it opened
    _subject, native, body, *_rest = box.read(_stored, mid)
    assert native == 2
    for kept in ("<b>Head 1</b>", "<i>Italian</i>", "<u>Unders</u>"):
        assert kept in body, kept
    assert m.note_text(body, 2) == m.note_text(before, 2)  # the same text, the same lines
    # The Mac labels every span with its defaults (black, the system font, medium), so dropping
    # them loses nothing and keeps the text readable in the web's dark mode.
    assert "style=" not in body and "color" not in body


def test_the_list_is_newest_edit_first_with_title_snippet_and_folder(box: Box) -> None:
    old = _note(box, "Alpha", "<html><body><div>Alpha</div><div>one two</div></body></html>")
    fresh = _note(box, "Beta", "Beta\nthree four", native=1)
    page = box.read(lambda s, mb: m.notes_page(s, mb))
    assert [r.mid for r in page.rows] == [fresh, old]
    assert [(r.title, r.snippet, r.folder) for r in page.rows] == [
        ("Beta", "three four", "Notes"),
        ("Alpha", "one two", "Notes"),
    ]
    note = box.read(m.get_note, old)
    assert note is not None
    box.write(m.save_note, old, note.change_number, "<div>Alpha</div><div>edited</div>")
    page = box.read(lambda s, mb: m.notes_page(s, mb))
    assert [r.mid for r in page.rows] == [old, fresh]  # editing brings a note to the top
    assert (page.total, page.folders[0].count) == (2, 2)


def test_search_matches_title_and_text_not_markup_and_escapes_wildcards(box: Box) -> None:
    _note(box, "Garden", "<html><body><div>Garden</div><div>plant the roses</div></body></html>")
    _note(box, "Shopping", "Shopping\n100% organic milk\nroses are red", native=1)
    _note(box, "Other", "<html><body><div>Other</div><div>nothing</div></body></html>")

    def titles(query: str) -> list[str]:
        return sorted(
            r.title for r in box.read(lambda s, mb: m.notes_page(s, mb, query=query)).rows
        )

    assert titles("roses") == ["Garden", "Shopping"]  # the body
    assert titles("garden") == ["Garden"]  # the title, any case
    assert titles("plant roses") == ["Garden"]  # every word
    assert titles("div") == [] and titles("html") == []  # markup is not text
    assert titles("100%") == ["Shopping"] and titles("%") == ["Shopping"]  # LIKE is escaped
    assert titles("_") == []
    assert titles("") == ["Garden", "Other", "Shopping"]


def test_folders_create_rename_delete_and_the_default_refuses(box: Box) -> None:
    made = box.write(m.create_notes_folder, "  Recipes ")
    assert made is not None and made.name == "Recipes"
    assert box.write(m.create_notes_folder, "recipes") is None  # a sibling has the name
    assert box.write(m.create_notes_folder, "Notes") is None  # the default folder is a sibling
    assert box.write(m.create_notes_folder, "   ") is None
    folders = box.read(lambda s, mb: m.notes_page(s, mb).folders)
    assert [f.name for f in folders] == ["Notes", "Recipes"] and folders[0].is_default
    default = folders[0]
    assert box.write(m.rename_notes_folder, made.fid, "Cooking") == ""
    assert box.write(m.rename_notes_folder, made.fid, "Notes") == "name"
    assert box.write(m.rename_notes_folder, made.fid, " ") == "name"
    assert box.write(m.rename_notes_folder, default.fid, "X") == "default"
    assert box.write(m.rename_notes_folder, 10**9, "X") == "missing"
    mid = _note(box, "In folder", "<html><body>x</body></html>", fid=made.fid)
    assert box.write(m.delete_notes_folder, default.fid) == "default"
    assert box.write(m.delete_notes_folder, made.fid) == ""
    assert box.read(m.get_note, mid) is None  # the notes went with the folder
    assert box.write(m.delete_notes_folder, made.fid) == "missing"


def test_move_gives_a_new_address_and_unknown_targets_are_refused(box: Box) -> None:
    target = box.write(m.create_notes_folder, "Archive")
    assert target is not None
    mid = _note(box, "Move me", "<html><body>x</body></html>")
    moved = box.write(m.move_note, mid, target.fid)
    assert moved.note is not None and moved.note.mid != mid and moved.note.folder == "Archive"
    assert box.read(m.get_note, mid) is None
    assert box.write(m.move_note, moved.note.mid, 10**9).problem == "no-folder"
    assert box.write(m.move_note, 10**9, target.fid).problem == "missing"
    same = box.write(m.move_note, moved.note.mid, target.fid)
    assert same.note is not None and same.note.mid == moved.note.mid  # already there


def test_discard_only_removes_an_empty_note_and_delete_removes_any(box: Box) -> None:
    blank = box.write(m.create_note, 0).note
    written = _note(box, "Written", "<html><body>x</body></html>")
    assert blank is not None
    assert box.write(m.discard_if_empty, written) is False
    assert box.write(m.discard_if_empty, blank.mid) is True
    assert box.write(m.discard_if_empty, blank.mid) is False
    assert box.write(m.delete_note, written) is True and box.write(m.delete_note, written) is False


def test_another_mailbox_cannot_reach_a_note_by_its_id(box: Box) -> None:
    mid = _note(box, "Mine", "<html><body>x</body></html>")
    other = box.mailbox_id + 1
    with box.factory.begin() as session:
        assert m.get_note(session, other, mid) is None
        assert m.delete_note(session, other, mid) is False
        assert m.save_note(session, other, mid, 1, "<div>x</div>").problem == "missing"


# ---- audit fixes (C1) --------------------------------------------------------------------------

#: What XML 1.0 cannot carry (restated here so the test does not trust the code it checks).
_XML_ILLEGAL = re.compile("[\x00-\x08\x0b\x0c\x0e-\x1f\ud800-\udfff￾￿]")


def test_a_control_character_in_a_note_is_never_stored(box: Box) -> None:
    """The body is written into XML for the Mac. nh3 keeps a raw U+000B and also turns the
    numeric reference ``&#1;`` into a raw U+0001 when it writes the cleaned HTML out, so the
    characters go before the allow-list and after it."""
    made = box.write(m.create_note, 0).note
    assert made is not None
    html = "<h1>Pl\x0can\x01</h1><div>a\x0bb &#1;c &#x0b;d &#xD800;e</div><div>tab\there</div>"
    saved = box.write(m.save_note, made.mid, made.change_number, html)
    assert saved.note is not None, saved.problem
    subject, _native, body, _class, _bag, _empty = box.read(_stored, made.mid)
    assert not _XML_ILLEGAL.search(subject) and not _XML_ILLEGAL.search(body)
    assert subject == "Plan"
    assert "<div>ab c d \ufffde</div>" in body and "<div>tab\there</div>" in body


def test_a_control_character_in_a_folder_name_is_never_stored(box: Box) -> None:
    """The folder is hierarchy the Mac reads over EWS; one such character in its DisplayName
    makes FindFolder / SyncFolderHierarchy ill-formed XML for the whole mailbox."""
    made = box.write(m.create_notes_folder, "Recip\x01es\x0b2")
    assert made is not None and made.name == "Recipes2"
    assert box.write(m.rename_notes_folder, made.fid, "Coo\x02king") == ""
    names = box.read(lambda s, mb: [f.name for f in m.notes_page(s, mb).folders])
    assert names == ["Notes", "Cooking"]


# ---- audit fixes (C10) -------------------------------------------------------------------------


def _nested(box: Box, parent_fid: int, name: str) -> int:
    """A notes folder below ``parent_fid`` (a Mac can nest them; the web makes them at the top)."""
    with box.factory.begin() as session:
        folder = create_folder(
            session,
            mailbox_id=box.mailbox_id,
            parent_fid=parent_fid,
            display_name=name,
            folder_class=m.FOLDER_CLASS,
        )
        return folder.fid


def test_a_rename_is_checked_against_the_folders_own_siblings_not_the_top_folders(
    box: Box,
) -> None:
    """The check always looked at the children of the mailbox's top folder. A folder nested
    in another has its own siblings: a name taken only at the top is free there, and a name taken
    next to it is not."""
    work = box.write(m.create_notes_folder, "Work")
    top_plans = box.write(m.create_notes_folder, "Plans")
    assert work is not None and top_plans is not None
    inner = _nested(box, work.fid, "Drafts")
    _nested(box, work.fid, "Ideas")
    assert box.write(m.rename_notes_folder, inner, "Plans") == ""  # only the top has a "Plans"
    assert box.write(m.rename_notes_folder, inner, "ideas") == "name"  # a sibling has it
    assert box.write(m.rename_notes_folder, inner, "Plans") == ""  # its own name is no clash
    assert box.write(m.rename_notes_folder, top_plans.fid, "Work") == "name"  # a top-level clash
    names = box.read(lambda s, mb: [f.name for f in m.notes_page(s, mb).folders])
    assert names.count("Plans") == 2


def test_the_subtree_of_a_folder_is_counted_at_every_depth(box: Box) -> None:
    """Deleting a folder deletes its subfolders and what they hold (store.delete_folder)."""
    work = box.write(m.create_notes_folder, "Work")
    other = box.write(m.create_notes_folder, "Other")
    assert work is not None and other is not None
    inner = _nested(box, work.fid, "Inner")
    deeper = _nested(box, inner, "Deeper")
    _note(box, "a", "<html><body>a</body></html>", fid=work.fid)
    _note(box, "b", "<html><body>b</body></html>", fid=inner)
    _note(box, "c", "<html><body>c</body></html>", fid=deeper)
    _note(box, "d", "<html><body>d</body></html>", fid=deeper)
    _note(box, "e", "<html><body>e</body></html>", fid=other.fid)
    assert box.read(m.subtree_counts, work.fid) == (2, 3)  # Inner, Deeper; b, c, d
    assert box.read(m.subtree_counts, inner) == (1, 2)
    assert box.read(m.subtree_counts, deeper) == (0, 0)
    assert box.read(m.subtree_counts, other.fid) == (0, 0)
    assert box.write(m.delete_notes_folder, work.fid) == ""
    names = box.read(lambda s, mb: [f.name for f in m.notes_page(s, mb).folders])
    assert names == ["Notes", "Other"]  # the nested folders went with it
