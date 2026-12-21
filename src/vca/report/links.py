"""vca-report links: every relative link and image in README.md and docs/*.md must point at a file
that exists. Web links and in-page anchors are not followed; a link's #anchor is dropped."""

import re
from pathlib import Path
from urllib.parse import unquote

# [text](target) or ![alt](target), with an optional "title"; the text may wrap onto the next line.
LINK = re.compile(r"!?\[[^\]]*\]\(\s*<?([^)\s>]+)>?(?:\s+\"[^\"]*\")?\s*\)")
FENCE = re.compile(r"^\s*(```|~~~).*?^\s*\1[^\n]*$", re.DOTALL | re.MULTILINE)
INLINE = re.compile(r"`[^`\n]*`")
SCHEME = re.compile(r"^[a-z][a-z0-9+.-]*:", re.IGNORECASE)


def documents(root: Path) -> list[Path]:
    return [root / "README.md", *sorted((root / "docs").glob("*.md"))]


def _blank(match: re.Match) -> str:
    """Code is not a link: blank it out but keep its newlines, so line numbers stay right."""
    return re.sub(r"[^\n]", " ", match.group(0))


def broken(root: Path) -> list[str]:
    """`file:line: target` for each relative link whose file does not exist."""
    root = Path(root)
    found = []
    for doc in documents(root):
        text = INLINE.sub(_blank, FENCE.sub(_blank, doc.read_text()))
        for match in LINK.finditer(text):
            target = match.group(1)
            if target.startswith("#") or SCHEME.match(target):
                continue
            path = unquote(target.split("#", 1)[0].split("?", 1)[0])
            base = root if path.startswith("/") else doc.parent
            if not (base / path.lstrip("/")).exists():
                line = text.count("\n", 0, match.start()) + 1
                found.append(f"{doc.relative_to(root)}:{line}: {target}")
    return found
