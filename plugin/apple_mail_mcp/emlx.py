"""Read message bodies from Mail's on-disk store instead of asking Mail.app.

Asking Mail for ``content of <message>`` makes Mail convert HTML to plain text
on its main thread through legacy WebKit (NSHTMLReader). That costs roughly
0.35-0.7 s per message, blocks every other client while it runs, and is the
frame in Mail's recurring ExcUserFault crash reports. This server therefore
never requests ``content``. AppleScript returns message ids and metadata only,
and the body is read here:

1. from ``~/Library/Mail/V<n>/<account>/**/<Box>.mbox/<uuid>/Data/<sub>/
   Messages/<id>.emlx`` (or ``<id>.partial.emlx``), where ``V<n>`` is the
   newest store that holds ``MailData/Envelope Index`` (ids of older stores
   mean other messages) and ``<sub>`` is the digits of ``id // 1000``
   reversed, one per directory level (empty below 1000);
2. if the file is missing, unreadable or incomplete (no Full Disk Access, not
   downloaded, truncated, a partial file without a text part), from
   ``source of <message>`` over AppleScript: raw MIME, which Mail returns
   without any HTML conversion.

Both are parsed with the stdlib email package. Every inline text/plain part
is used in order; HTML parts are converted to text with html.parser only when
there is no plain text.

Tool scripts that need a body inline in their output emit a token built by
``body_token_script`` and the caller replaces it with ``fill_body_tokens``,
passing the same per-call nonce from ``new_body_nonce`` so text inside a
message (a subject, say) can never forge a token.
"""

import email
import os
import re
import secrets
import time
from email import policy
from email.message import EmailMessage
from html.parser import HTMLParser
from pathlib import Path
from typing import Dict, List, Optional

MAIL_DIR = Path(os.environ.get("APPLE_MAIL_DIR", Path.home() / "Library" / "Mail"))

# A missing id rescans the store at most this often (the first lookup always
# scans): Mail may have written the file since, but a tree walk per miss would
# make every unknown id cost a full scan.
RESCAN_INTERVAL_S = 60

_path_cache: Dict[int, Path] = {}
_data_dirs: Optional[List[Path]] = None
_last_scan = 0.0


# ---------------------------------------------------------------------------
# Locating the file
# ---------------------------------------------------------------------------


def message_subpath(message_id: int) -> Path:
    """Directory of *message_id* below a mailbox's ``Data`` directory.

    >>> message_subpath(52102)
    PosixPath('2/5/Messages')
    """
    bucket = int(message_id) // 1000
    digits = list(str(bucket))[::-1] if bucket else []
    return Path(*digits, "Messages")


def _store_root() -> Optional[Path]:
    """Mail's live store: the newest ``V<n>`` holding ``MailData/Envelope Index``.

    Older stores left behind by upgrades number their messages independently,
    so the same id there is a different message.
    """
    try:
        roots = [
            p for p in MAIL_DIR.iterdir()
            if re.fullmatch(r"V\d+", p.name) and (p / "MailData" / "Envelope Index").is_file()
        ]
    except OSError:
        return None
    return max(roots, key=lambda p: int(p.name[1:]), default=None)


def _scan_data_dirs() -> List[Path]:
    """Every ``<Box>.mbox/<uuid>/Data`` directory of every account."""
    found = []
    root = _store_root()
    if root is not None:
        for dirpath, dirnames, _ in os.walk(root):
            if os.path.basename(dirpath) == "Data":
                found.append(Path(dirpath))
                dirnames[:] = []  # message files live below; nothing else to find
                continue
            dirnames[:] = [d for d in dirnames if d not in ("Attachments", "MailData")]
    return found


def _rescan() -> None:
    global _data_dirs, _last_scan
    _data_dirs = _scan_data_dirs()
    _last_scan = time.monotonic()


def find_message_file(message_id: int) -> Optional[Path]:
    """Return the ``.emlx``/``.partial.emlx`` file of *message_id*, or None."""
    message_id = int(message_id)
    cached = _path_cache.get(message_id)
    if cached is not None and cached.exists():
        return cached

    subpath = message_subpath(message_id)
    names = (f"{message_id}.emlx", f"{message_id}.partial.emlx")
    for attempt in range(2):
        if _data_dirs is None:
            _rescan()
        elif attempt:
            if time.monotonic() - _last_scan < RESCAN_INTERVAL_S:
                return None
            _rescan()
        for data_dir in _data_dirs:
            for name in names:
                candidate = data_dir / subpath / name
                if candidate.is_file():
                    _path_cache[message_id] = candidate
                    return candidate
    return None


# ---------------------------------------------------------------------------
# Parsing
# ---------------------------------------------------------------------------


def parse_emlx(data: bytes) -> EmailMessage:
    """Parse an ``.emlx`` file: a byte-count line, the RFC 822 bytes, a plist.

    Raises ValueError when the file holds fewer bytes than it declares (Mail is
    still writing it, or it was truncated): a partial body is never returned
    as if it were complete.
    """
    newline = data.index(b"\n")
    length = int(data[:newline].strip())
    raw = data[newline + 1:newline + 1 + length]
    if len(raw) < length:
        raise ValueError(f"truncated .emlx: {len(raw)} of {length} bytes")
    return parse_rfc822(raw)


def parse_rfc822(raw) -> EmailMessage:
    if isinstance(raw, str):
        raw = raw.encode("utf-8", errors="surrogateescape")
    return email.message_from_bytes(raw, policy=policy.default)


class _HTMLToText(HTMLParser):
    _SKIP = {"script", "style", "head", "title"}
    _BREAK = {
        "br", "p", "div", "tr", "li", "h1", "h2", "h3", "h4", "h5", "h6",
        "table", "blockquote", "pre", "hr", "ul", "ol",
    }

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.parts: List[str] = []
        self._skip_depth = 0

    def handle_starttag(self, tag, attrs):
        if tag in self._SKIP:
            self._skip_depth += 1
        elif tag in self._BREAK:
            self.parts.append("\n")

    def handle_endtag(self, tag):
        if tag in self._SKIP:
            self._skip_depth = max(0, self._skip_depth - 1)
        elif tag in self._BREAK:
            self.parts.append("\n")

    def handle_data(self, data):
        if not self._skip_depth:
            self.parts.append(data)


def html_to_text(html: str) -> str:
    parser = _HTMLToText()
    parser.feed(html)
    parser.close()
    text = "".join(parser.parts).replace("\xa0", " ")
    text = re.sub(r"[ \t\r\f\v]+", " ", text)
    text = re.sub(r" *\n *", "\n", text)
    return re.sub(r"\n{3,}", "\n\n", text).strip()


# ---------------------------------------------------------------------------
# Coloured text
# ---------------------------------------------------------------------------
#
# People answer "inline" by typing into the quoted mail in another colour
# (Outlook: red text between the questions). Plain text loses that, so the
# answers look like part of the original. colored_body_text() renders the HTML
# with every run in a deliberate colour marked ``[red: ...]``.
#
# Not marked: black, white and greys (signatures, quote grey, Apple's
# rgb(0,0,0)), system colours such as windowtext, link text (links are coloured
# by the client), and the main text colour of the message when one colour
# covers most of it (someone who writes everything in dark blue).

_VOID_TAGS = {
    "area", "base", "br", "col", "embed", "hr", "img", "input", "link", "meta",
    "param", "source", "track", "wbr",
}

_NAMED_COLORS = {
    "black": "000000", "white": "ffffff", "red": "ff0000", "maroon": "800000",
    "darkred": "8b0000", "crimson": "dc143c", "orange": "ffa500",
    "darkorange": "ff8c00", "yellow": "ffff00", "gold": "ffd700", "lime": "00ff00",
    "green": "008000", "darkgreen": "006400", "olive": "808000", "teal": "008080",
    "cyan": "00ffff", "aqua": "00ffff", "blue": "0000ff", "navy": "000080",
    "darkblue": "00008b", "purple": "800080", "magenta": "ff00ff",
    "fuchsia": "ff00ff", "pink": "ffc0cb", "brown": "a52a2a", "gray": "808080",
    "grey": "808080", "silver": "c0c0c0", "lightgray": "d3d3d3",
    "lightgrey": "d3d3d3", "darkgray": "a9a9a9", "darkgrey": "a9a9a9",
}

# Highlighting is set on text-level tags (Outlook, Apple Mail and Gmail all use
# <span style="background...">); a background on a block is page design.
_HIGHLIGHT_TAGS = {"span", "font", "mark", "b", "strong", "i", "em", "u", "s"}

_CSS_DECL = re.compile(r"(?:^|;)\s*(color|background-color|background)\s*:\s*([^;]+)", re.IGNORECASE)


def _parse_color(value: Optional[str]) -> Optional[str]:
    """A CSS or ``<font color>`` value as lowercase ``rrggbb``, or None."""
    if not value:
        return None
    value = value.strip().lower().replace("!important", "").strip()
    m = re.search(r"#([0-9a-f]{6}|[0-9a-f]{3})\b", value)
    if m:
        hex_ = m.group(1)
        return "".join(c * 2 for c in hex_) if len(hex_) == 3 else hex_
    m = re.search(r"rgba?\(\s*(\d+)%?\s*[, ]\s*(\d+)%?\s*[, ]\s*(\d+)%?", value)
    if m:
        return "".join(f"{min(255, int(c)):02x}" for c in m.groups())
    if re.fullmatch(r"[0-9a-f]{6}", value):  # <font color=ee0000>
        return value
    for word in re.findall(r"[a-z]+", value):
        if word in _NAMED_COLORS:
            return _NAMED_COLORS[word]
    return None  # windowtext, inherit, currentcolor, transparent, url(...), ...


def _hsl(hex_: str):
    r, g, b = (int(hex_[i:i + 2], 16) / 255 for i in (0, 2, 4))
    hi, lo = max(r, g, b), min(r, g, b)
    light = (hi + lo) / 2
    if hi == lo:
        return 0.0, 0.0, light
    d = hi - lo
    sat = d / (2 - hi - lo) if light > 0.5 else d / (hi + lo)
    if hi == r:
        hue = (g - b) / d % 6
    elif hi == g:
        hue = (b - r) / d + 2
    else:
        hue = (r - g) / d + 4
    return hue * 60, sat, light


def _is_neutral(hex_: str) -> bool:
    """Black, white, greys and colours too dark or pale to read as a colour."""
    _, sat, light = _hsl(hex_)
    return sat < 0.15 or light < 0.2 or light > 0.95  # #1A202C slate reads as black


def color_name(hex_: str) -> str:
    """A plain word for a colour: red, orange, yellow, green, teal, blue, purple, pink."""
    hue, _, _ = _hsl(hex_)
    # Outlook's "Orange" FFC000 has hue 45°, so orange reaches 48°.
    for limit, name in ((15, "red"), (48, "orange"), (70, "yellow"), (165, "green"),
                        (195, "teal"), (255, "blue"), (290, "purple"), (345, "pink")):
        if hue < limit:
            return name
    return "red"


def _is_bulk(msg: EmailMessage) -> bool:
    """Newsletters, notifications and other machine mail: their colours are design."""
    if msg.get("List-Unsubscribe") or msg.get("List-Id"):
        return True
    if str(msg.get("Precedence") or "").strip().lower() in ("bulk", "list", "junk"):
        return True
    auto = str(msg.get("Auto-Submitted") or "").strip().lower()
    if auto and auto != "no":
        return True
    sender = str(msg.get("From") or "").lower()
    return re.search(r"\b(no-?reply|do-?not-?reply|notify|notifications?|mailer-daemon)\b", sender) is not None


class _HTMLColorRuns(_HTMLToText):
    """html_to_text that also records the text and background colour of each run."""

    def __init__(self):
        super().__init__()
        self.runs: List[tuple] = []  # (text, fg rrggbb|None, bg rrggbb|None)
        self._stack: List[tuple] = []  # (tag, fg, bg, in_link)

    def _current(self):
        fg = bg = None
        link = False
        for _, f, b, a in self._stack:
            fg = f if f is not None else fg
            bg = b if b is not None else bg
            link = link or a
        return fg, bg, link

    def handle_starttag(self, tag, attrs):
        super().handle_starttag(tag, attrs)
        if tag in self._BREAK:
            self.runs.append(("\n", None, None))
        if tag in _VOID_TAGS:
            return
        fg = bg = None
        attrs = dict(attrs)
        if tag == "font":
            fg = _parse_color(attrs.get("color"))
        for prop, value in _CSS_DECL.findall(attrs.get("style") or ""):
            parsed = _parse_color(value)
            if prop.lower() == "color":
                fg = parsed if parsed is not None else fg
            else:
                bg = parsed if parsed is not None else bg
        if tag not in _HIGHLIGHT_TAGS:
            bg = None  # a table cell or div background is layout, not a highlight
        elif tag == "mark" and bg is None:
            bg = "ffff00"
        self._stack.append((tag, fg, bg, tag == "a" and "href" in attrs))

    def handle_endtag(self, tag):
        super().handle_endtag(tag)
        if tag in self._BREAK:
            self.runs.append(("\n", None, None))
        for i in range(len(self._stack) - 1, -1, -1):
            if self._stack[i][0] == tag:
                del self._stack[i:]
                break

    def handle_data(self, data):
        super().handle_data(data)
        if self._skip_depth:
            return
        fg, bg, link = self._current()
        if link:
            fg = bg = None  # links and buttons are coloured by the sender's design
        self.runs.append((data, fg, bg))


def colored_body_text(msg: EmailMessage) -> Optional[str]:
    """The HTML body as text with coloured runs marked, or None if nothing is coloured.

    A run in a colour (not black/grey, not a link, not the message's main
    colour) becomes ``[red: text]``; highlighted text becomes
    ``[highlight yellow: text]``. When two different shades get the same word,
    the second is named with its hex code. The first line is a legend.
    """
    if _is_bulk(msg):
        return None
    html_parts = _text_parts(msg, "html")
    runs: List[tuple] = []
    for part in html_parts:
        parser = _HTMLColorRuns()
        parser.feed(_part_text(part))
        parser.close()
        runs.extend(parser.runs)
        runs.append(("\n", None, None))

    def visible(text):
        return len(re.sub(r"\s", "", text))

    # The main colour: one colour on most of the visible text is not a highlight.
    totals: Dict[Optional[str], int] = {}
    for text, fg, _ in runs:
        totals[fg] = totals.get(fg, 0) + visible(text)
    all_chars = sum(totals.values()) or 1
    main = max(totals, key=totals.get) if totals else None
    if main is not None and totals[main] / all_chars <= 0.5:
        main = None

    labels: Dict[tuple, str] = {}
    used_names: Dict[str, str] = {}

    def label_for(kind, hex_):
        key = (kind, hex_)
        if key not in labels:
            name = color_name(hex_)
            word = name if kind == "fg" else f"highlight {name}"
            if used_names.get(word, hex_) != hex_:
                word = f"{word} #{hex_.upper()}"
            used_names.setdefault(word, hex_)
            labels[key] = word
        return labels[key]

    def marking(fg, bg):
        bits = []
        if fg is not None and fg != main and not _is_neutral(fg):
            bits.append(label_for("fg", fg))
        if bg is not None and not _is_neutral(bg):
            bits.append(label_for("bg", bg))
        return ", ".join(bits)

    # Merge runs by marking; whitespace takes the marking of what surrounds it.
    chunks: List[list] = []  # [text, mark]
    for text, fg, bg in runs:
        mark = marking(fg, bg)
        if chunks and (chunks[-1][1] == mark or not text.strip()):
            chunks[-1][0] += text
        elif chunks and not chunks[-1][0].strip():
            chunks[-1] = [chunks[-1][0] + text, mark]
        else:
            chunks.append([text, mark])
    if not any(mark and text.strip() for text, mark in chunks):
        return None

    out = []
    for text, mark in chunks:
        if not mark:
            out.append(text)
            continue
        # One marker per line, outside the line's leading/trailing spaces.
        pieces = []
        for line in text.split("\n"):
            core = line.strip()
            if core:
                lead = line[: len(line) - len(line.lstrip())]
                trail = line[len(line.rstrip()):]
                pieces.append(f"{lead}[{mark}: {core}]{trail}")
            else:
                pieces.append(line)
        out.append("\n".join(pieces))

    text = "".join(out).replace("\xa0", " ")
    text = re.sub(r"[ \t\r\f\v]+", " ", text)
    text = re.sub(r" *\n *", "\n", text)
    text = re.sub(r"\n{3,}", "\n\n", text).strip()
    legend = ", ".join(f"{word} = #{hex_.upper()}" for (kind, hex_), word in labels.items())
    return (
        f"(Text in another colour than the main text is marked [colour: ...]; {legend}.)\n\n{text}"
    )


def _decode(payload: bytes, charset: Optional[str]) -> str:
    """Decode with the declared charset, else UTF-8, else Latin-1; never raises."""
    if charset:
        try:
            return payload.decode(charset, errors="replace")
        except LookupError:
            pass  # unknown or misspelled charset name
    try:
        return payload.decode("utf-8")
    except UnicodeDecodeError:
        return payload.decode("latin-1")


def _part_text(part) -> str:
    try:
        return part.get_content()
    except (LookupError, UnicodeError, AssertionError, ValueError, KeyError):
        payload = part.get_payload(decode=True) or b""
        if isinstance(payload, str):
            return payload
        try:
            charset = part.get_content_charset()
        except (LookupError, ValueError):
            charset = None
        return _decode(payload, charset)


def _is_attachment(part) -> bool:
    return part.get_content_disposition() == "attachment" or part.get_filename() is not None


def _text_parts(part, subtype: str, root: bool = True) -> List:
    """Inline text/<subtype> parts of *part* in reading order.

    Attachments are skipped. Of a multipart/alternative only the first
    alternative that has such a part counts, so a message's plain and HTML
    versions are never both used.
    """
    if not root and _is_attachment(part):
        return []
    if part.is_multipart():
        children = part.get_payload()  # also covers an inline message/rfc822
        if part.get_content_type() == "multipart/alternative":
            for child in children:
                found = _text_parts(child, subtype, root=False)
                if found:
                    return found
            return []
        return [found for child in children for found in _text_parts(child, subtype, root=False)]
    if part.get_content_type() == f"text/{subtype}":
        return [part]
    return []


def body_text(msg: EmailMessage) -> Optional[str]:
    """Plain-text body of *msg*: every inline text/plain part, else HTML as text.

    A multipart/mixed message can carry text, then an attachment, then more
    text; all text parts are joined in order. Some senders ship an empty
    text/plain alternative next to the real HTML body; the HTML is used then.
    """
    plain = _text_parts(msg, "plain")
    html = _text_parts(msg, "html")
    if not plain and not html:
        return None
    texts = [text for text in (_part_text(p) for p in plain) if text.strip()]
    if not texts:
        texts = [text for text in (html_to_text(_part_text(p)) for p in html) if text.strip()]
    if not texts:
        if any(p.get("X-Apple-Content-Length") for p in plain + html):
            return None  # .partial.emlx whose body part was left on the server
        return ""
    if len(texts) == 1:
        return texts[0]
    return "\n".join(text.rstrip("\n") for text in texts)


# ---------------------------------------------------------------------------
# Public entry point
# ---------------------------------------------------------------------------


def _source_via_applescript(
    message_id: int, account: Optional[str], mailbox: Optional[str], timeout: int = 60
) -> Optional[str]:
    """Raw MIME source of a message from Mail (never ``content``)."""
    from apple_mail_mcp.core import build_mailbox_ref, escape_applescript, run_applescript

    if account:
        accounts = f'{{account "{escape_applescript(account)}"}}'
    else:
        accounts = "every account"
    direct = ""
    if account and mailbox:
        direct = f"""
            try
                {build_mailbox_ref(mailbox, account_var="item 1 of searchAccounts", var_name="targetMailbox")}
                return source of (first message of targetMailbox whose id is {int(message_id)})
            end try"""
    script = f"""
    tell application "Mail"
        set searchAccounts to {accounts}
        {direct}
        repeat with anAccount in searchAccounts
            repeat with aMailbox in (every mailbox of anAccount)
                try
                    return source of (first message of aMailbox whose id is {int(message_id)})
                end try
            end repeat
        end repeat
        return ""
    end tell
    """
    try:
        result = run_applescript(script, timeout=max(1, int(timeout)))
    except Exception:
        return None
    return result or None


def get_message(
    message_id,
    account: Optional[str] = None,
    mailbox: Optional[str] = None,
    allow_fallback: bool = True,
    timeout: int = 60,
) -> Optional[EmailMessage]:
    """Parsed Mail message *message_id*: from disk, else from its source.

    *timeout* bounds the AppleScript source fallback, in seconds.
    """
    try:
        message_id = int(str(message_id).strip())
    except ValueError:
        return None

    path = find_message_file(message_id)
    if path is not None:
        try:
            message = parse_emlx(path.read_bytes())
        except (OSError, ValueError):
            message = None
        if message is not None and body_text(message) is not None:
            return message

    if not allow_fallback:
        return None
    source = _source_via_applescript(message_id, account, mailbox, timeout)
    if not source:
        return None
    try:
        return parse_rfc822(source)
    except ValueError:
        return None


def get_message_body(
    message_id,
    account: Optional[str] = None,
    mailbox: Optional[str] = None,
    allow_fallback: bool = True,
) -> Optional[str]:
    """Plain-text body of Mail message *message_id*, or None if unavailable."""
    message = get_message(message_id, account, mailbox, allow_fallback)
    if message is None:
        return None
    try:
        return body_text(message)
    except (ValueError, LookupError):
        return None


def preview(text: Optional[str], max_length: int, strip_tabs: bool = False) -> Optional[str]:
    """Collapse line breaks to spaces and truncate like the old AppleScript did."""
    if text is None:
        return None
    text = re.sub(r"[\r\n\t]" if strip_tabs else r"[\r\n]", " ", text)
    if max_length > 0 and len(text) > max_length:
        return text[:max_length] + "..."
    return text


def new_body_nonce() -> str:
    """A fresh secret for one script's body tokens (see fill_body_tokens)."""
    return secrets.token_hex(16)


def body_token_script(
    nonce: str,
    message_expr: str = "aMessage",
    account_expr: str = "accountName",
    mailbox_expr: str = '"INBOX"',
) -> str:
    """AppleScript expression producing a body token for fill_body_tokens().

    Account and mailbox names are only used for the source fallback.
    """
    return (
        f'"⟦body:{nonce}:" & ((id of {message_expr}) as string) & "|" & {account_expr} '
        f'& "|" & {mailbox_expr} & "⟧"'
    )


def fill_body_tokens(
    text: str, max_length: int, nonce: str, missing: Optional[str] = None, strip_tabs: bool = False
) -> str:
    """Replace the body tokens carrying *nonce* with body previews from disk.

    Only tokens with this call's nonce are replaced, so a token-shaped string
    in a subject or sender is left alone. When a body is unavailable the token
    becomes *missing*; with ``missing=None`` the whole line holding the token
    is dropped instead.
    """
    token_re = re.compile(r"⟦body:" + re.escape(nonce) + r":(\d+)\|([^|⟧]*)\|([^⟧]*)⟧")
    if not nonce or token_re.search(text) is None:
        return text
    out_lines = []
    for line in text.split("\n"):
        dropped = False

        def fill(match):
            nonlocal dropped
            body = get_message_body(match.group(1), match.group(2) or None, match.group(3) or None)
            snippet = preview(body, max_length, strip_tabs)
            if snippet is None:
                if missing is None:
                    dropped = True
                    return ""
                snippet = missing
            return snippet

        filled = token_re.sub(fill, line)
        if not dropped:
            out_lines.append(filled)
    return "\n".join(out_lines)
