"""HTML in the shapes real mail has (no real mail is copied into the repo): layout tables nested a
dozen deep, Word's export with its conditional comments and ``o:p`` tags, quoted replies nested one
level per message, and the sloppy HTML 4 that leaves ``</p>``, ``</li>``, ``</td>`` and ``</tr>``
out. Each builder returns a document with far more than 512 ``<`` characters, so the guard has to
read it. Used to prove that nothing legitimate is refused (``test_htmlguard``) and that it comes
out of the sanitizer as HTML, not as the plain-text fallback (``mail/test_sanitize``)."""

from __future__ import annotations

from collections.abc import Callable


def newsletter(rows: int = 40) -> str:
    """A marketing mail: head with ``<style>`` and Outlook conditional comments, a 600 px layout
    table holding a table per row, ``<font>``/``<b>``/``<a>``/``<span>``, spacer images."""
    items = "".join(
        f'<tr><td align="left" valign="top" style="padding:0 10px;font-family:Arial">'
        f'<table width="100%" cellpadding="0" cellspacing="0" border="0"><tr><td>'
        f'<font face="Arial" size="2" color="#333333"><b>Item {i}</b></font><br>'
        f'<a href="https://shop.example/item/{i}?utm_source=mail&amp;utm_campaign=x" '
        f'style="color:#0066cc;text-decoration:none">View item {i}</a>'
        f'<p style="margin:0">Description for item {i} with &amp; entities and '
        f'<span style="color:#cc0000">spans</span>.</p></td>'
        f'<td width="80"><img src="https://cdn.shop.example/{i}.jpg" width="80" height="80" '
        f'alt="item {i}"></td></tr></table></td></tr>\n'
        for i in range(rows)
    )
    return (
        '<!DOCTYPE html PUBLIC "-//W3C//DTD XHTML 1.0 Transitional//EN" '
        '"http://www.w3.org/TR/xhtml1/DTD/xhtml1-transitional.dtd">'
        '<html xmlns="http://www.w3.org/1999/xhtml" xmlns:v="urn:schemas-microsoft-com:vml">'
        '<head><meta http-equiv="Content-Type" content="text/html; charset=utf-8">'
        "<title>Spring sale</title><style>td{font-size:13px} a:hover{color:red}</style>"
        "<!--[if gte mso 9]><xml><o:OfficeDocumentSettings><o:AllowPNG/></o:OfficeDocumentSettings>"
        "</xml><![endif]--></head>"
        '<body bgcolor="#f4f4f4" style="margin:0"><center>'
        '<table width="600" cellpadding="0" cellspacing="0" border="0" align="center"><tr><td>'
        "<!--[if mso]><table><tr><td><![endif]-->"
        '<table width="100%"><tr><td align="center"><img src="https://cdn.shop.example/logo.png" '
        'width="200" alt="Shop"></td></tr><tr><td>'
        '<table width="100%" cellpadding="0" cellspacing="0">' + items + "</table></td></tr>"
        '<tr><td style="font-size:11px;color:#999999">You are receiving this mail because you '
        'signed up. <a href="https://shop.example/unsubscribe?id=1">Unsubscribe</a></td></tr>'
        "</table><!--[if mso]></td></tr></table><![endif]-->"
        "</td></tr></table></center></body></html>"
    )


def word_export(paragraphs: int = 150) -> str:
    """Word's "save as HTML": ``MsoNormal`` paragraphs with ``o:p``, VML, conditional comments,
    ``<![if !supportLists]>`` markers."""
    body = "".join(
        f'<p class=MsoNormal style="margin:0cm;font-size:11.0pt;font-family:Calibri">'
        f"<span lang=EN-GB>Paragraph {i} of the report with <b>bold</b> and "
        f"<i>italic</i> text.<o:p></o:p></span></p>\n"
        f'<p class=MsoListParagraph style="margin-left:36.0pt;text-indent:-18.0pt">'
        f"<![if !supportLists]><span style='font-family:Symbol'>&middot;</span><![endif]>"
        f"<span lang=EN-GB>List entry {i}<o:p></o:p></span></p>\n"
        for i in range(paragraphs)
    )
    return (
        '<html xmlns:v="urn:schemas-microsoft-com:vml" xmlns:o="urn:schemas-microsoft-com:office:'
        'office" xmlns:w="urn:schemas-microsoft-com:office:word"><head>'
        '<meta http-equiv=Content-Type content="text/html; charset=utf-8">'
        "<!--[if gte mso 9]><xml><w:WordDocument><w:View>Normal</w:View></w:WordDocument></xml>"
        "<![endif]--><style><!-- p.MsoNormal{margin:0cm} --></style></head>"
        '<body lang=EN-GB link="#0563C1"><div class=WordSection1>' + body + "</div></body></html>"
    )


def gmail_thread(depth: int = 40) -> str:
    """A reply chain as Gmail writes it: one ``gmail_quote`` div and ``blockquote`` per message."""
    markup = "<div>The oldest message.</div>"
    for i in range(depth):
        markup = (
            f'<div dir="ltr">Reply {i}<br></div><br>'
            f'<div class="gmail_quote"><div dir="ltr" class="gmail_attr">On Mon, Oct {i % 28 + 1}, '
            f'2026 at 10:00, Person {i} &lt;<a href="mailto:p{i}@example.net">p{i}@example.net</a>'
            f'&gt; wrote:<br></div><blockquote class="gmail_quote" style="margin:0px 0px 0px '
            f'0.8ex;border-left:1px solid rgb(204,204,204);padding-left:1ex">{markup}'
            f"</blockquote></div>"
        )
    return f'<div dir="ltr">{markup}</div>'


def apple_thread(depth: int = 45) -> str:
    """A reply chain as Apple Mail writes it: ``<blockquote type="cite">`` per message."""
    markup = "<div>Where we started.</div>"
    for i in range(depth):
        markup = (
            f'<html><head><meta http-equiv="content-type" content="text/html; charset=utf-8">'
            f'</head><body style="word-wrap:break-word"><div>Answer {i}</div><div><br>'
            f'<blockquote type="cite"><div>On 12 Oct 2026, at 09:{i % 60:02d}, Person {i} '
            f'&lt;p{i}@example.net&gt; wrote:</div><br class="Apple-interchange-newline">'
            f"{markup}</blockquote></div></body></html>"
        )
    return markup


def sloppy_page(items: int = 120) -> str:
    """Hand-written HTML 4 with upper-case tags and every optional end tag left out, quoted and
    unquoted attributes, misnested ``<B><I>``, unclosed ``<FONT>``."""
    rows = "".join(
        f"<TR><TD><B><I>Name {i}</B></I><TD ALIGN=right>{i * 7}<TD><FONT COLOR=red>late"
        for i in range(items)
    )
    return (
        "<HTML><HEAD><TITLE>Report</TITLE></HEAD><BODY BGCOLOR=white><H1>Weekly report</H1>"
        "<P>Intro paragraph<P>Second paragraph<UL>"
        + "".join(f"<LI>Point {i} with <A HREF=http://x.example/{i}>link</A>" for i in range(items))
        + f"</UL><DL>{''.join(f'<DT>Term {i}<DD>Meaning {i}' for i in range(items // 2))}</DL>"
        f"<TABLE BORDER=1>{rows}</TABLE><HR><P>Bye<BR>Alice</BODY></HTML>"
    )


def long_list(items: int = 1500) -> str:
    """A list of ``<li>`` with no ``</li>`` (a log pasted into mail)."""
    return "<ul>" + "".join(f"<li>entry {i}" for i in range(items)) + "</ul>"


def table_report(rows: int = 400) -> str:
    """A report table with no ``</tr>`` or ``</td>``, a ``<tbody>`` and a ``<caption>``."""
    body = "".join(f"<tr><td>{i}<td>name {i}<td>{i * 3}.5" for i in range(rows))
    return (
        "<table border=1><caption>Totals</caption><thead><tr><th>#<th>Name<th>Value</thead>"
        f"<tbody>{body}</tbody><tfoot><tr><td>Sum<td><td>done</tfoot></table>"
    )


def outlook_reply(depth: int = 60) -> str:
    """Outlook's reply chain: a bordered ``<div>`` header and the previous message after it, so the
    nesting is one level per reply, with ``<hr>`` and ``<font>`` headers."""
    markup = "<p>First message.</p>"
    for i in range(depth):
        markup = (
            f'<div><p>Reply {i}</p></div><div style="border:none;border-top:solid #E1E1E1 1.0pt;'
            f'padding:3.0pt 0cm 0cm 0cm"><p><b>From:</b> Person {i}<br><b>Sent:</b> Monday<br>'
            f"<b>Subject:</b> RE: plans</p></div><hr><div>{markup}</div>"
        )
    return f"<html><body>{markup}</body></html>"


REAL_WORLD: dict[str, Callable[[], str]] = {
    "newsletter": newsletter,
    "word_export": word_export,
    "gmail_thread": gmail_thread,
    "apple_thread": apple_thread,
    "sloppy_page": sloppy_page,
    "long_list": long_list,
    "table_report": table_report,
    "outlook_reply": outlook_reply,
}
