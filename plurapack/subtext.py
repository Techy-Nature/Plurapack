"""Small "subtext" lines written as ``-# text``.

Fluxer renders ``-# text`` as small, dimmed text on its own. Stoat has no
subtext, but its clients render inline math, so on Stoat each subtext line is
rewritten into small grey math text before it is sent. Anything the chat app
must still recognise (mentions, channels, links, emoji, timestamps, code and
other formatting) is left outside the math, at normal size, so it keeps
working. :func:`stoat_subtext_to_markdown` turns a sent message back into the
``-# text`` the member wrote, for edits, re-proxies and speech.
"""
from __future__ import annotations

import re

__all__ = [
    "SUBTEXT_LINE",
    "markdown_to_stoat_subtext",
    "stoat_subtext_to_markdown",
    "strip_subtext_markers",
]

# Optional quote marker, then "-# " and the text. A space after "#" is required,
# matching Fluxer and Discord, so "-#tag" stays plain text.
SUBTEXT_LINE = re.compile(r"^(?P<lead>(?:>\s?)*)-# +(?P<text>\S.*)$")

# The math that one shrunk run of words becomes. ``\textsf`` keeps a plain
# sans-serif look, closer to the chat font than KaTeX's default serif.
_OPEN = r"$\color{gray}\scriptsize\textsf{"
_CLOSE = "}$"
_RUN = re.compile(re.escape(_OPEN) + r"(?P<body>(?:\\[{}]|[^{}$]|\{\})*?)" + re.escape(_CLOSE))
# Marks the start of a converted line so it can be found again later.
_MARK = "\u2063"  # INVISIBLE SEPARATOR

# Pieces that must stay outside the math so the chat app still recognises them.
_KEEP = re.compile(
    r"`[^`\n]+`"                        # inline code
    r"|<[@#%][A-Za-z0-9]+>"             # user, channel and role mentions
    r"|<t:\d+(?::[A-Za-z])?>"           # timestamps
    r"|:[A-Za-z][A-Za-z0-9_+-]*:|:[0-9A-Z]{26}:"  # named and custom emoji
    r"|\[[^\]\n]*\]\([^)\s]+\)"         # Markdown links
    r"|<?https?://[^\s>]+>?"            # bare links
    r"|\*\*[^*\n]+\*\*|__[^_\n]+__"     # bold and underline
    r"|\*[^*\n]+\*|_[^_\n]+_"           # italics
    r"|~~[^~\n]+~~|\|\|[^|\n]+\|\|"     # strikethrough and spoilers
    r"|@everyone|@here|@online"
    r"|[\U0001F000-\U0001FAFF\u2600-\u27BF\u2B00-\u2BFF\u2190-\u21FF\u2300-\u23FF"
    r"\uFE0F\u200D\U000E0020-\U000E007F]+"  # emoji
)

_ESCAPES = {
    "\\": r"\textbackslash{}",
    "{": r"\{",
    "}": r"\}",
    "$": r"\textdollar{}",
    "%": r"\%",
    "#": r"\#",
    "&": r"\&",
    "_": r"\_",
    "^": r"\textasciicircum{}",
    "~": r"\textasciitilde{}",
}
_UNESCAPES = {value: key for key, value in _ESCAPES.items()}
_UNESCAPE = re.compile("|".join(re.escape(value) for value in sorted(_UNESCAPES, key=len, reverse=True)))


def _escape(text: str) -> str:
    return "".join(_ESCAPES.get(character, character) for character in text)


def _unescape(text: str) -> str:
    return _UNESCAPE.sub(lambda match: _UNESCAPES[match.group(0)], text)


def _shrink(text: str) -> str:
    """Wrap each plain run of *text* in small math, keeping special pieces as they are."""
    pieces: list[str] = []
    position = 0
    for match in _KEEP.finditer(text):
        pieces.append(_shrink_plain(text[position:match.start()]))
        pieces.append(match.group(0))
        position = match.end()
    pieces.append(_shrink_plain(text[position:]))
    return "".join(pieces)


def _shrink_plain(text: str) -> str:
    if not text.strip():
        return text
    # Spaces at the edges stay outside so math never begins or ends with one,
    # which some Markdown math parsers refuse to treat as math.
    lead = text[:len(text) - len(text.lstrip())]
    trail = text[len(text.rstrip()):]
    return f"{lead}{_OPEN}{_escape(text.strip())}{_CLOSE}{trail}"


def _lines_outside_code(content: str):
    """Yield ``(line, inside_code_block)`` for each line of *content*."""
    fenced = False
    for line in content.split("\n"):
        if line.lstrip().startswith("```"):
            yield line, True
            fenced = not fenced
            continue
        yield line, fenced


def markdown_to_stoat_subtext(content: str, limit: int = 2000) -> str:
    """Rewrite ``-# text`` lines as small grey text that Stoat can show.

    The message is returned unchanged when it has no subtext lines, or when the
    rewritten message would go over Stoat's *limit* in characters.
    """
    lines: list[str] = []
    changed = False
    for line, in_code in _lines_outside_code(content):
        match = None if in_code else SUBTEXT_LINE.match(line)
        if match is None:
            lines.append(line)
            continue
        lines.append(f"{match.group('lead')}{_MARK}{_shrink(match.group('text'))}")
        changed = True
    if not changed:
        return content
    rewritten = "\n".join(lines)
    return rewritten if len(rewritten) <= limit else content


def stoat_subtext_to_markdown(content: str) -> str:
    """Turn lines made by :func:`markdown_to_stoat_subtext` back into ``-# text``."""
    if _MARK not in content:
        return content
    lines: list[str] = []
    for line in content.split("\n"):
        lead, mark, rest = line.partition(_MARK)
        if not mark or lead.strip(">\t ") != "":
            lines.append(line)
            continue
        text = _RUN.sub(lambda match: _unescape(match.group("body")), rest)
        lines.append(f"{lead}-# {text}")
    return "\n".join(lines)


def strip_subtext_markers(content: str) -> str:
    """Drop the ``-# `` marker from subtext lines, leaving their words."""
    lines: list[str] = []
    for line, in_code in _lines_outside_code(content):
        match = None if in_code else SUBTEXT_LINE.match(line)
        lines.append(line if match is None else match.group("lead") + match.group("text"))
    return "\n".join(lines)
