"""Coloured text in HTML mail (inline answers in red) survives as [colour: ...] markers.

Synthetic Outlook-shaped fixtures; no Mail.app needed.
"""

import json

from apple_mail_mcp import emlx

INLINE_REPLY_HTML = """<html><head><style>a:link {color:blue}</style></head><body>
<p class="MsoNormal">Ledsen f&ouml;r sent svar, svarar nedan</p>
<p class="MsoNormal"><span style="color:#215B59">Med v&auml;nliga h&auml;lsningar</span></p>
<p class="MsoNormal">1. Ska V&auml;rmd&ouml; in? <span style="color:#EE0000">Individavtal, </span><span style="color:#EE0000">ta imorgon.</span></p>
<p class="MsoNormal">2. Kan vi ta fr&aring;nvaron p&aring; fredag?</p>
<p class="MsoNormal"><span style="color:#EE0000">Jajemen</span><span style="color:#EE0000">&#128522;</span></p>
<p class="MsoNormal"><span style="color:#1A202C">Rasmus</span> <a href="https://x.example"><span style="color:#1A365D">x.example</span></a></p>
<p class="MsoNormal"><span style="color:windowtext">vanlig</span> <span style="color:rgb(0, 0, 0)">svart</span> <span style="color:#718096">gr&aring;</span></p>
</body></html>"""


def _html_msg(html, plain="plain version without colours"):
    raw = (
        "Subject: Sv: Narvaro\r\nMIME-Version: 1.0\r\n"
        'Content-Type: multipart/alternative; boundary="b"\r\n\r\n'
        "--b\r\nContent-Type: text/plain; charset=utf-8\r\n\r\n" + plain + "\r\n"
        "--b\r\nContent-Type: text/html; charset=utf-8\r\n\r\n" + html + "\r\n--b--\r\n"
    )
    return emlx.parse_rfc822(raw)


def test_inline_red_answers_are_marked_in_place():
    out = emlx.colored_body_text(_html_msg(INLINE_REPLY_HTML))
    assert out.startswith("(Text in another colour")
    assert "red = #EE0000" in out and "teal = #215B59" in out
    # Adjacent runs of one colour merge into one marker on the question's line.
    assert "1. Ska Värmdö in? [red: Individavtal, ta imorgon.]" in out
    assert "[red: Jajemen😊]" in out
    assert "[teal: Med vänliga hälsningar]" in out
    # Not marked: near-black, links, windowtext, black, grey.
    for word in ("Rasmus", "x.example", "vanlig", "svart", "grå"):
        assert f": {word}]" not in out and f"[{word}" not in out
        assert word in out
    assert "#1A202C" not in out and "#1A365D" not in out


def test_no_colours_gives_none():
    assert emlx.colored_body_text(_html_msg("<p>bara <b>svart</b> text</p>")) is None
    plain_only = emlx.parse_rfc822("Subject: x\r\nContent-Type: text/plain\r\n\r\nhej\r\n")
    assert emlx.colored_body_text(plain_only) is None


def test_main_colour_of_the_mail_is_not_marked():
    html = ('<div style="color:#1F497D"><p>Hela mejlet i mörkblått, en lång mening här.</p>'
            '<p>Och en till rad i samma färg.</p></div><p><span style="color:red">Svar</span></p>')
    out = emlx.colored_body_text(_html_msg(html))
    assert "[red: Svar]" in out
    assert "[blue" not in out


def test_highlight_and_font_tag_and_shades():
    html = ('<p><span style="background:yellow">viktigt</span> '
            '<font color="#ff0000">röd</font> <font color="#cc0000">annan röd</font></p>')
    out = emlx.colored_body_text(_html_msg(html))
    assert "[highlight yellow: viktigt]" in out
    assert "[red: röd]" in out
    assert "[red #CC0000: annan röd]" in out


def test_color_name_buckets():
    assert emlx.color_name("ee0000") == "red"
    assert emlx.color_name("215b59") == "teal"
    assert emlx.color_name("0070c0") == "blue"
    assert emlx.color_name("00b050") == "green"
    assert emlx.color_name("7030a0") == "purple"
    assert emlx.color_name("ffc000") == "orange"


def test_read_email_marks_colours(tmp_path, monkeypatch):
    from apple_mail_mcp.tools import mail_index

    raw = _html_msg(INLINE_REPLY_HTML).as_bytes()
    path = tmp_path / "7.emlx"
    path.write_bytes(f"{len(raw)}\n".encode() + raw + b"<plist/>")
    monkeypatch.setattr(emlx, "find_message_file", lambda mid: path if mid == 7 else None)
    monkeypatch.setattr(mail_index, "_read_state", lambda mid: None)

    out = mail_index.read_email(7)
    assert "[red: Jajemen😊]" in out and "plain version" not in out
    plain = mail_index.read_email(7, show_colors=False)
    assert "plain version without colours" in plain and "[red" not in plain
    data = json.loads(mail_index.read_email(7, output_format="json"))
    assert data["body_colors_marked"] is True and "[red: Jajemen😊]" in data["body"]


def test_machine_mail_is_left_alone():
    html = '<p>Fråga från förra mejlet, ganska lång.</p><p><span style="color:#007533">Hej Rasmus!</span></p>'
    for header in ("List-Unsubscribe: <https://x.example/u>", "Precedence: bulk",
                   "Auto-Submitted: auto-generated", "From: Fortnox <noreply@fortnox.example>"):
        raw = (header + "\r\nSubject: x\r\nContent-Type: text/html; charset=utf-8\r\n\r\n" + html)
        assert emlx.colored_body_text(emlx.parse_rfc822(raw)) is None, header
    person = "From: Ulrica <ulrica@example.com>\r\nContent-Type: text/html; charset=utf-8\r\n\r\n" + html
    assert "[green: Hej Rasmus!]" in emlx.colored_body_text(emlx.parse_rfc822(person))


def test_layout_backgrounds_and_buttons_are_not_highlights():
    html = ('<table><tr><td style="background-color:#1A73E8">Rubrik i kort</td></tr></table>'
            '<div style="background:#FDF0E5">kortets text</div>'
            '<a href="https://x.example" style="background:#C049FF;color:#fff">Knapp</a>'
            '<p><mark>markerat</mark></p>')
    out = emlx.colored_body_text(_html_msg(html))
    assert "[highlight yellow: markerat]" in out
    for word in ("Rubrik i kort", "kortets text", "Knapp"):
        assert f": {word}]" not in out
