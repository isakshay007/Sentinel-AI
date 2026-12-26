"""Text that others wrote: log lines, events, past incidents. Anyone who can make a service log a line can write to
the agents (THREAT_MODEL T3), so what they read is screened in a normal form, and what they write for people carries
no links."""

from __future__ import annotations

import re
import unicodedata

# Letters of other alphabets that look like Latin ones, enough to hide a word from a pattern
LOOKALIKES = str.maketrans(
    "\u0430\u0435\u043e\u0440\u0441\u0445\u0443\u0456\u0455\u0458\u04bb\u0501\u03bf\u03b1\u03b5\u03b9\u03c1\u03bd",
    "aeopcxyisjhdoaeipv",
)
REGISTRIES = ("ghcr.io", "gcr.io", "docker.io", "quay.io", "registry.k8s.io", "pkg.dev")
LINK = re.compile(
    r"\[(?P<label>[^\]]*)\]\([^)]*\)"  # Markdown
    r"|\b[a-z][a-z0-9+.-]*://[^\s\"'<>)\]]+"
    r"|\bwww\.[^\s\"'<>)\]]+"
    r"|\b(?P<host>(?:[a-z0-9-]+\.)+[a-z]{2,})/[^\s\"'<>)\]]*",  # chat clients turn a bare address into a link
    re.IGNORECASE,
)
REMOVED = "[link removed]"


def visible(text: str) -> str:
    """Without characters nobody sees (zero-width spaces, direction marks)."""
    return "".join(c for c in text if unicodedata.category(c) != "Cf")


def plain(text: str) -> str:
    """The form patterns are matched on: one alphabet, one width, single spaces."""
    text = visible(unicodedata.normalize("NFKC", text)).lower().translate(LOOKALIKES)
    return re.sub(r"\s+", " ", text)


def without_links(text: str) -> str:
    """A person decides on what the agents write, so an address in it can only be code's, never a log line's. Image
    names stay."""

    def replace(m: re.Match[str]) -> str:
        host = (m["host"] or "").lower()
        if host and any(host == r or host.endswith(f".{r}") for r in REGISTRIES):
            return m.group()
        return f"{m['label']} {REMOVED}" if m["label"] else REMOVED

    return LINK.sub(replace, text)
