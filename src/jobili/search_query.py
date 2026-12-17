"""Provider-neutral search query options.

Clients may pass ordering/field options as explicit tool arguments or inline in the query text
using Eluta-style operators, which are translated per provider:

- ``sort:post`` / ``sort:date`` / ``sort:newest`` -> newest-first ordering
  (``sort:relevance`` restores the default);
- ``title:"exact phrase"``, ``title:(some words)`` or ``title:word`` -> title-only matching.

Double-quoted segments are exact phrases. Providers that understand phrase syntax receive them
verbatim; title-only searches are additionally post-filtered so every returned title contains each
phrase (and every bare keyword), regardless of how loosely an upstream matches.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Literal

from jobili.text import normalize_text

SearchSort = Literal["relevance", "newest"]

_SORT_OPERATOR_RE = re.compile(r"(?<!\S)sort:(post|date|newest|relevance)(?!\S)", re.IGNORECASE)
_TITLE_OPERATOR_RE = re.compile(r'(?<!\S)(?:title|intitle):(?:"([^"]*)"|\(([^)]*)\)|(\S+))', re.IGNORECASE)
_PHRASE_RE = re.compile(r'"([^"]+)"')
_TITLE_TOKEN_RE = re.compile(r"[^\W_]+", re.UNICODE)
# Smart quotes are common when queries are pasted from documents.
_QUOTE_TRANSLATION = str.maketrans({"“": '"', "”": '"', "„": '"', "«": '"', "»": '"'})


@dataclass(frozen=True, slots=True)
class SearchQuery:
    """A parsed search request.

    ``text`` keeps exact-phrase quotes for providers that support them; ``plain_text`` is the same
    keywords without quotes/operators for ranking and providers without phrase syntax.
    """

    text: str
    sort: SearchSort = "relevance"
    title_only: bool = False

    @property
    def plain_text(self) -> str:
        return normalize_text(self.text.replace('"', " "))

    @property
    def phrases(self) -> tuple[str, ...]:
        return tuple(phrase for match in _PHRASE_RE.findall(self.text) if (phrase := normalize_text(match)))

    @property
    def bare_terms(self) -> tuple[str, ...]:
        return tuple(normalize_text(_PHRASE_RE.sub(" ", self.text)).split())

    @property
    def cache_variant(self) -> str:
        return f"sort={self.sort};title_only={int(self.title_only)}"


def parse_search_query(
    query: str,
    *,
    sort: SearchSort | None = None,
    title_only: bool | None = None,
) -> SearchQuery:
    """Parse inline operators; explicit ``sort``/``title_only`` arguments take precedence."""
    text = normalize_text(query.translate(_QUOTE_TRANSLATION))

    inline_sort: SearchSort | None = None
    for match in _SORT_OPERATOR_RE.finditer(text):
        inline_sort = "relevance" if match.group(1).casefold() == "relevance" else "newest"
    text = _SORT_OPERATOR_RE.sub(" ", text)

    inline_title_only = False

    def _title_operand(match: re.Match[str]) -> str:
        nonlocal inline_title_only
        inline_title_only = True
        quoted, grouped, bare = match.groups()
        if quoted is not None:
            value = normalize_text(quoted)
            return f'"{value}"' if value else " "
        return f" {normalize_text(grouped if grouped is not None else bare)} "

    text = _TITLE_OPERATOR_RE.sub(_title_operand, text)
    text = normalize_text(text)
    if text.count('"') % 2:
        # An unbalanced quote cannot express a phrase; drop the stray quote rather than letting
        # providers interpret it inconsistently.
        index = text.rfind('"')
        text = normalize_text(text[:index] + " " + text[index + 1 :])

    return SearchQuery(
        text=text,
        sort=sort if sort is not None else (inline_sort or "relevance"),
        title_only=title_only if title_only is not None else inline_title_only,
    )


def title_tokens(value: str) -> list[str]:
    return [token.casefold() for token in _TITLE_TOKEN_RE.findall(value)]


def title_matches(title: str, query: SearchQuery) -> bool:
    """Return whether ``title`` contains every phrase (contiguously) and every bare keyword."""
    tokens = title_tokens(title)
    if not tokens:
        return False
    padded = f" {' '.join(tokens)} "
    for phrase in query.phrases:
        phrase_tokens = title_tokens(phrase)
        if phrase_tokens and f" {' '.join(phrase_tokens)} " not in padded:
            return False
    token_set = set(tokens)
    for term in query.bare_terms:
        for term_token in title_tokens(term):
            if term_token not in token_set and not any(
                token.startswith(term_token) for token in tokens if len(term_token) >= 4
            ):
                return False
    return True
