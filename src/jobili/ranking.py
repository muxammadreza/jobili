from __future__ import annotations

import re
from dataclasses import dataclass, field

from jobili.models import JobSearchResult
from jobili.text import normalize_text

RELEVANCE_TOKEN_RE = re.compile(r"[A-Za-z0-9À-ÿ]+")
RELEVANCE_TOKEN_PREFIX_MIN_LENGTH = 5


def relevance_tokens(value: str) -> list[str]:
    return [token.casefold() for token in RELEVANCE_TOKEN_RE.findall(value) if len(token) >= 3]


def token_matches_query(candidate_token: str, query_token: str) -> bool:
    if candidate_token == query_token:
        return True
    if len(query_token) >= RELEVANCE_TOKEN_PREFIX_MIN_LENGTH and candidate_token.startswith(query_token):
        return True
    return len(candidate_token) >= RELEVANCE_TOKEN_PREFIX_MIN_LENGTH and query_token.startswith(candidate_token)


def result_relevance_score(result: JobSearchResult, query: str | None) -> int:
    if not query:
        return 0
    query_text = _normalized(query)
    query_tokens = relevance_tokens(query_text)
    if not query_tokens:
        return 0

    title = _normalized(result.title)
    title_tokens = relevance_tokens(title)
    employer_tokens = relevance_tokens(_normalized(result.employer))
    snippet_tokens = relevance_tokens(_normalized(result.snippet or ""))

    score = 100 if query_text and query_text in title else 0
    if _all_query_tokens_match(query_tokens, title_tokens):
        score += 60
    score += 18 * _matching_query_token_count(query_tokens, title_tokens)
    score += 6 * _matching_query_token_count(query_tokens, employer_tokens)
    score += 3 * _matching_query_token_count(query_tokens, snippet_tokens)
    return score


def search_display_key(result: JobSearchResult) -> tuple[str, str, str]:
    return (_normalized(result.title), _normalized(result.employer), _normalized(result.location or ""))


def merge_search_results_round_robin(
    provider_results: list[list[JobSearchResult]],
    max_results: int,
) -> list[JobSearchResult]:
    if max_results <= 0:
        return []

    queues = _deduped_provider_queues(provider_results)
    selection = _Selection()
    _round_robin_pass(queues, selection, max_results, skip_display_duplicates=True)
    _round_robin_pass(queues, selection, max_results, skip_display_duplicates=False)
    return selection.items


def merge_search_results(
    provider_results: list[list[JobSearchResult]],
    max_results: int,
    *,
    query: str | None = None,
    sort: str = "relevance",
) -> list[JobSearchResult]:
    """Merge provider results without disturbing a single provider's native order.

    Cross-provider relevance ranking is applied only when multiple providers contribute results. With
    ``sort="newest"`` every result (single- or multi-provider) is ordered by posting date, newest first,
    with undated results last and provider order as the stable tie-breaker. Provider job IDs remain the
    source of truth. Repeated display keys are deferred rather than discarded because upstream providers
    may expose distinct requisitions with the same title, employer, and location.
    """
    if max_results <= 0:
        return []

    provider_queues = _deduped_provider_queues(provider_results)
    if sort == "newest":
        dated = [item for queue in provider_queues for item in queue]
        dated.sort(
            key=lambda item: (item.posting_date is None, -(item.posting_date.toordinal() if item.posting_date else 0))
        )
        selection = _Selection()
        _linear_pass(dated, selection, max_results, skip_display_duplicates=True)
        _linear_pass(dated, selection, max_results, skip_display_duplicates=False)
        return selection.items
    if len(provider_queues) <= 1:
        return provider_queues[0][:max_results] if provider_queues else []
    if not query:
        return merge_search_results_round_robin(provider_queues, max_results)

    candidates = _ranked_candidates(provider_queues, query)
    selection = _Selection()
    _linear_pass(candidates, selection, max_results, skip_display_duplicates=True)
    _linear_pass(candidates, selection, max_results, skip_display_duplicates=False)
    return selection.items


@dataclass
class _Selection:
    items: list[JobSearchResult] = field(default_factory=list)
    provider_jobs: set[tuple[str, str]] = field(default_factory=set)
    display_keys: set[tuple[str, str, str]] = field(default_factory=set)

    def is_full(self, max_results: int) -> bool:
        return len(self.items) >= max_results

    def can_add(self, item: JobSearchResult, *, skip_display_duplicates: bool) -> bool:
        if _provider_key(item) in self.provider_jobs:
            return False
        return not skip_display_duplicates or search_display_key(item) not in self.display_keys

    def add(self, item: JobSearchResult) -> None:
        self.items.append(item)
        self.provider_jobs.add(_provider_key(item))
        self.display_keys.add(search_display_key(item))


def _round_robin_pass(
    queues: list[list[JobSearchResult]],
    selection: _Selection,
    max_results: int,
    *,
    skip_display_duplicates: bool,
) -> None:
    while not selection.is_full(max_results):
        progressed = False
        for queue in queues:
            progressed = (
                _add_first_selectable(
                    queue,
                    selection,
                    max_results,
                    skip_display_duplicates=skip_display_duplicates,
                )
                or progressed
            )
        if not progressed:
            return


def _linear_pass(
    candidates: list[JobSearchResult],
    selection: _Selection,
    max_results: int,
    *,
    skip_display_duplicates: bool,
) -> None:
    for item in candidates:
        if selection.is_full(max_results):
            return
        if selection.can_add(item, skip_display_duplicates=skip_display_duplicates):
            selection.add(item)


def _add_first_selectable(
    queue: list[JobSearchResult],
    selection: _Selection,
    max_results: int,
    *,
    skip_display_duplicates: bool,
) -> bool:
    if selection.is_full(max_results):
        return False
    for item in queue:
        if selection.can_add(item, skip_display_duplicates=skip_display_duplicates):
            selection.add(item)
            return True
    return False


def _deduped_provider_queues(provider_results: list[list[JobSearchResult]]) -> list[list[JobSearchResult]]:
    seen_provider_jobs: set[tuple[str, str]] = set()
    queues: list[list[JobSearchResult]] = []
    for provider_items in provider_results:
        queue = [item for item in provider_items if _mark_unseen_provider_job(item, seen_provider_jobs)]
        if queue:
            queues.append(queue)
    return queues


def _ranked_candidates(provider_results: list[list[JobSearchResult]], query: str) -> list[JobSearchResult]:
    seen_provider_jobs: set[tuple[str, str]] = set()
    candidates: list[tuple[int, int, int, JobSearchResult]] = []
    for provider_index, provider_items in enumerate(provider_results):
        for provider_rank, item in enumerate(provider_items):
            if _mark_unseen_provider_job(item, seen_provider_jobs):
                candidates.append((provider_index, provider_rank, result_relevance_score(item, query), item))

    return [item for _provider_index, _provider_rank, _score, item in sorted(candidates, key=_rank_sort_key)]


def _rank_sort_key(row: tuple[int, int, int, JobSearchResult]) -> tuple[int, int, int]:
    provider_index, provider_rank, score, _item = row
    return -score, provider_index, provider_rank


def _mark_unseen_provider_job(item: JobSearchResult, seen: set[tuple[str, str]]) -> bool:
    provider_key = _provider_key(item)
    if provider_key in seen:
        return False
    seen.add(provider_key)
    return True


def _provider_key(item: JobSearchResult) -> tuple[str, str]:
    return item.provider_id, item.provider_job_id


def _normalized(value: str) -> str:
    return normalize_text(value).casefold()


def _all_query_tokens_match(query_tokens: list[str], candidate_tokens: list[str]) -> bool:
    return all(_token_matches_any_candidate(token, candidate_tokens) for token in query_tokens)


def _matching_query_token_count(query_tokens: list[str], candidate_tokens: list[str]) -> int:
    return sum(_token_matches_any_candidate(token, candidate_tokens) for token in query_tokens)


def _token_matches_any_candidate(query_token: str, candidate_tokens: list[str]) -> bool:
    return any(token_matches_query(candidate_token, query_token) for candidate_token in candidate_tokens)
