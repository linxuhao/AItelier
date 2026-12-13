"""A context entry its producer has already bounded.

The prompt assembler clips any pre-resolved context entry past
MAX_CONTEXT_LINES, recoverably, because most entries (a repository directory,
a design folder) have no size contract of their own. An entry whose producer
enforces one — and fails loudly rather than shipping an oversized bundle —
puts this line near its top, and the assembler passes it through whole.

state_probe is the producer today: it refuses a novel's settings material
past its character cap BEFORE it appends the earlier chapters in full, and the
chapters themselves are deliberately unbounded. Clipping that bundle by line
count cut exactly the part a chapter needs most, the end of the previous
chapter (2026-12-13, chapter 3: 1569 lines against a 1500 budget).
"""

BOUNDED_UPSTREAM_MARKER = "<!-- aitelier:context-bounded-upstream -->"


def is_bounded_upstream(content: str, head_lines: int = 5) -> bool:
    """True when the marker is one of the entry's first few lines (a step entry
    starts with its `### FILE:` header, so the marker is the second line)."""
    return any(line.strip() == BOUNDED_UPSTREAM_MARKER
               for line in content.splitlines()[:head_lines])
