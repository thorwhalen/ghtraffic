"""Fetching one repo's traffic and turning API payloads into table rows.

GitHub keeps traffic for 14 days only. ``views`` and ``clones`` come as daily
series (plus window totals, whose ``uniques`` are *not* the sum of the daily
uniques), while ``popular/referrers`` and ``popular/paths`` are 14-day
aggregates with no daily breakdown, so those are stored as dated snapshots.

Functions here are pure translations (payload in, rows out) plus thin fetchers
that take a ``rest`` or ``graphql`` transport. Daily series and the popular
aggregates are fetched separately, so a caller can take them at different
cadences (and route popular rows to different tables).
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Iterator, Mapping
from datetime import datetime, timedelta, timezone
from typing import Any

from ghtraffic.github import GitHubError, GraphQL, Rest

DAILY_KINDS = ("views", "clones")
SNAPSHOT_KINDS = ("referrers", "paths")


def daily_rows(repo: str, kind: str, payload: Mapping[str, Any]) -> list[dict]:
    """Rows ``{date, repo, count, uniques}`` from a views/clones payload.

    GitHub lists zero days explicitly; they are dropped (absence means zero),
    which keeps a mostly quiet fleet's files small.

    >>> daily_rows("a/b", "views", {"views": [
    ...     {"timestamp": "2026-11-01T00:00:00Z", "count": 5, "uniques": 2}]})
    [{'date': '2026-11-01', 'repo': 'a/b', 'count': 5, 'uniques': 2}]
    >>> daily_rows("a/b", "views", {"views": [
    ...     {"timestamp": "2026-11-01T00:00:00Z", "count": 0, "uniques": 0}]})
    []
    """
    return [
        {
            "date": d["timestamp"][:10],
            "repo": repo,
            "count": d["count"],
            "uniques": d["uniques"],
        }
        for d in payload.get(kind, [])
        if d["count"] or d["uniques"]
    ]


def window_row(
    repo: str, kind: str, payload: Mapping[str, Any], *, fetched: str
) -> dict:
    """The 14-day totals of a views/clones payload, as one snapshot row."""
    return {
        "fetched": fetched,
        "repo": repo,
        "kind": kind,
        "count": payload.get("count", 0),
        "uniques": payload.get("uniques", 0),
    }


def referrer_rows(repo: str, payload: list, *, fetched: str) -> list[dict]:
    """Snapshot rows from a ``popular/referrers`` payload."""
    return [
        {
            "fetched": fetched,
            "repo": repo,
            "referrer": r["referrer"],
            "count": r["count"],
            "uniques": r["uniques"],
        }
        for r in payload
    ]


def path_rows(repo: str, payload: list, *, fetched: str) -> list[dict]:
    """Snapshot rows from a ``popular/paths`` payload."""
    return [
        {
            "fetched": fetched,
            "repo": repo,
            "path": p["path"],
            "title": p.get("title", ""),
            "count": p["count"],
            "uniques": p["uniques"],
        }
        for p in payload
    ]


def fetch_daily(repo: str, *, rest: Rest, fetched: str) -> dict[str, list[dict]]:
    """Views and clones of one repo: daily rows, plus the 14-day window totals.

    Two calls. The window totals come free with the daily payloads; the caller
    decides whether to keep them (they are stored only with a snapshot).
    """
    base = f"/repos/{repo}/traffic"
    out: dict[str, list[dict]] = {"windows": []}
    for kind in DAILY_KINDS:
        payload = rest(f"{base}/{kind}?per=day") or {}
        out[kind] = daily_rows(repo, kind, payload)
        out["windows"].append(window_row(repo, kind, payload, fetched=fetched))
    return out


def fetch_popular(repo: str, *, rest: Rest, fetched: str) -> dict[str, list[dict]]:
    """Top-10 referrers and paths of one repo over the last 14 days (two calls)."""
    base = f"/repos/{repo}/traffic/popular"
    return {
        "referrers": referrer_rows(
            repo, rest(f"{base}/referrers") or [], fetched=fetched
        ),
        "paths": path_rows(repo, rest(f"{base}/paths") or [], fetched=fetched),
    }


def popular_latest_rows(popular: dict[str, list[dict]]) -> list[dict]:
    """``popular_latest`` rows from :func:`fetch_popular`'s referrers and paths.

    >>> rows = popular_latest_rows({"referrers": [{"fetched": "d", "repo": "a/b", "referrer": "x.com", "count": 3, "uniques": 2}], "paths": []})
    >>> [(r["kind"], r["name"], r["count"]) for r in rows]
    [('referrer', 'x.com', 3)]
    """
    common = ("fetched", "repo", "count", "uniques")
    return [
        {
            **{k: r[k] for k in common},
            "kind": "referrer",
            "name": r["referrer"],
            "title": "",
        }
        for r in popular.get("referrers", [])
    ] + [
        {
            **{k: r[k] for k in common},
            "kind": "path",
            "name": r["path"],
            "title": r.get("title", ""),
        }
        for r in popular.get("paths", [])
    ]


STARGAZERS_QUERY = """
query($owner: String!, $name: String!, $after: String) {
  repository(owner: $owner, name: $name) {
    stargazers(first: 100, after: $after, orderBy: {field: STARRED_AT, direction: ASC}) {
      pageInfo { hasNextPage endCursor }
      edges { starredAt }
    }
  }
}
"""


def starred_dates(repo: str, *, graphql: GraphQL) -> Iterator[str]:
    """Yield the ``YYYY-MM-DD`` on which each current stargazer starred ``repo``."""
    owner, _, name = repo.partition("/")
    after = None
    while True:
        data = graphql(STARGAZERS_QUERY, {"owner": owner, "name": name, "after": after})
        if not (data or {}).get("repository"):
            raise GitHubError(404, f"repository {repo} not found (renamed or deleted?)")
        conn = data["repository"]["stargazers"]
        yield from (e["starredAt"][:10] for e in conn["edges"] if e.get("starredAt"))
        if not conn["pageInfo"]["hasNextPage"]:
            return
        after = conn["pageInfo"]["endCursor"]


def star_history_rows(repo: str, dates: list[str]) -> list[dict]:
    """Cumulative star counts per day from starring dates (one row per day).

    Only *current* stargazers are visible, so unstars are invisible and the
    history is a lower bound; forks and watchers stay empty in these rows.

    >>> star_history_rows("a/b", ["2026-01-02", "2026-01-01", "2026-01-02"])
    ... # doctest: +NORMALIZE_WHITESPACE
    [{'date': '2026-01-01', 'repo': 'a/b', 'stars': 1, 'forks': '', 'watchers': ''},
     {'date': '2026-01-02', 'repo': 'a/b', 'stars': 3, 'forks': '', 'watchers': ''}]
    """
    per_day = Counter(dates)
    rows, total = [], 0
    for day in sorted(per_day):
        total += per_day[day]
        rows.append(
            {"date": day, "repo": repo, "stars": total, "forks": "", "watchers": ""}
        )
    return rows


#: Weeks per page of the star-history endpoint (its maximum), and its page limit (57 years).
HISTORY_PER_PAGE = 30
HISTORY_MAX_PAGES = 100
#: ``backfills.source`` values: the star-history endpoint (complete, any public repo),
#: the stargazers listing (a lower bound, push access only), or unknown (rows written
#: before the column existed, which were all stargazer-based).
SOURCE_HISTORY, SOURCE_STARGAZERS, SOURCE_UNKNOWN = "history", "stargazers", ""
#: Statuses meaning "this endpoint is not available here" (as opposed to a transient failure).
HISTORY_UNAVAILABLE_STATUSES = frozenset({404, 410, 422})


class StarRows(list):
    """Star rows that know which source they came from (``source``), for ``backfills``."""

    def __init__(self, rows=(), *, source: str = SOURCE_UNKNOWN):
        super().__init__(rows)
        self.source = source


def star_weeks(repo: str, *, rest: Rest) -> Iterator[Mapping[str, Any]]:
    """The weekly entries of ``GET /repos/{repo}/stargazers/history``, newest first.

    Each is ``{"week": <unix start>, "total": n, "days": [7 daily counts, Sunday first]}``.
    Pages walk back to the repository's creation week; an empty or short page ends it.
    """
    for page in range(1, HISTORY_MAX_PAGES + 1):
        try:
            weeks = rest(
                f"/repos/{repo}/stargazers/history?per_page={HISTORY_PER_PAGE}&page={page}"
            )
        except GitHubError as e:
            # past the last page is an error, not an empty list, for some repos: the end
            if (
                page > 1
                and e.status in HISTORY_UNAVAILABLE_STATUSES
                and not e.is_rate_limit
            ):
                return
            raise
        yield from weeks or ()
        if not weeks or len(weeks) < HISTORY_PER_PAGE:
            return


def star_history_from_weeks(repo: str, weeks) -> list[dict]:
    """Cumulative star rows (one per day with new stars) from the endpoint's weekly entries.

    The endpoint counts stars *created*, so an unstar is never subtracted: the last
    cumulative value can exceed the live count, and the live rows ``collect`` writes
    each run correct it from then on.

    >>> weeks = [{"week": 1767484800, "total": 3, "days": [0, 2, 0, 1, 0, 0, 0]},
    ...          {"week": 1766880000, "total": 1, "days": [0, 0, 0, 0, 0, 1, 0]}]
    >>> [(r["date"], r["stars"]) for r in star_history_from_weeks("a/b", weeks)]
    [('2026-01-02', 1), ('2026-01-05', 3), ('2026-01-07', 4)]
    """
    per_day: Counter = Counter()
    for entry in weeks:
        start = datetime.fromtimestamp(entry["week"], tz=timezone.utc).date()
        days = list(entry.get("days", ()))[:7]
        for offset, n in enumerate(days):
            if n:
                per_day[(start + timedelta(days=offset)).isoformat()] += n
        missing = entry.get("total", 0) - sum(days)
        if (
            missing > 0
        ):  # a week whose days do not add up: keep its stars, on its first day
            per_day[start.isoformat()] += missing
    return star_history_rows(
        repo, [day for day, n in sorted(per_day.items()) for _ in range(n)]
    )


def star_history(repo: str, *, graphql: GraphQL, rest: Rest | None = None) -> StarRows:
    """A repo's star history rows (the default ``star_history=`` of ``collect``).

    From GitHub's star-history endpoint when ``rest`` is given: complete back to the
    repo's creation, for any repo the token can see, with no identities. Where the
    endpoint is unavailable (an older GitHub Enterprise Server, a refused request) it
    falls back to the stargazers listing, a lower bound for repos you can push to.
    A rate limit is not a refusal: it raises, and the backfill is retried next run.
    """
    if rest is not None:
        try:
            rows = star_history_from_weeks(repo, star_weeks(repo, rest=rest))
            return StarRows(rows, source=SOURCE_HISTORY)
        except GitHubError as e:
            if e.is_rate_limit or e.status not in HISTORY_UNAVAILABLE_STATUSES:
                raise
    rows = star_history_rows(repo, list(starred_dates(repo, graphql=graphql)))
    if not rows:  # no starredAt without push access: nothing learned, so not a backfill
        raise GitHubError(
            0,
            f"no star history for {repo}: the endpoint is unavailable and the stargazers listing is empty",
        )
    return StarRows(rows, source=SOURCE_STARGAZERS)
