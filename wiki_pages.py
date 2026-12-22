"""Find relevant excerpts from local DokuWiki page files."""

import heapq
import os
import re
from pathlib import Path
from urllib.parse import unquote


PAGES_ROOT = "/var/www/html/data/pages"
_PAGE_LINK = re.compile(r"\[\[([^\[\]|]+)(?:\|[^\]]*)?\]\]")
_WORD = re.compile(r"\w{2,}")
_COMMON = set("about are can could does for from have how into please should that the them this "
              "use was were what when where which who will with would you your".split())


def find_excerpts(root, question):
    """Return up to five excerpts, with their DokuWiki page IDs."""
    requested = {name.strip().strip(":").casefold() for name in _PAGE_LINK.findall(question)}
    terms = set(_WORD.findall(question.casefold())) - _COMMON
    if not requested and not terms:
        return []
    matches = _matching_excerpts(root.resolve(), requested, terms)
    return [excerpt for _, excerpt in heapq.nlargest(5, matches, key=lambda match: match[0])]


def _matching_excerpts(root, requested, terms):
    for folder, dirs, files in os.walk(root):
        dirs.sort()
        for name in sorted(files):
            if not name.endswith(".txt"):
                continue
            path = Path(folder) / name
            page = unquote(":".join(path.relative_to(root).with_suffix("").parts))
            if requested and page.casefold() not in requested:
                continue
            try:
                # DokuWiki pages are regular files inside the page tree.
                if path.resolve(strict=True) != path or not path.is_file():
                    continue
                content = path.read_text(encoding="utf-8", errors="replace").strip()
            except (OSError, RuntimeError):
                continue
            title_words = set(_WORD.findall(page.casefold().replace("_", " ")))
            title_score = 3 * len(terms & title_words)
            # Overlap excerpts so an answer near a boundary has its surrounding text.
            for offset in range(0, len(content), 1200):
                text = content[offset:offset + 1500]
                words = set(_WORD.findall(text.casefold()))
                score = title_score + len(terms & words)
                if requested or score:
                    yield score, {"page": page, "text": text}
