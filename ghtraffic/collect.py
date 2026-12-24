"""The collection run: list repos, fetch what GitHub still holds, merge it in.

:func:`collect` is the one orchestrator. It is safe to run any number of times
a day and in any order: every table merges idempotently (see
:mod:`ghtraffic.tables`), so the cold start (the first 14-day backfill) and the
daily update are the same call.

Repos the token cannot push to have no readable traffic: they are counted and
listed in ``last_run.json``, never treated as a failure.
"""

from __future__ import annotations

import inspect
import json
import logging
import time
from collections.abc import Callable, Iterable, MutableMapping
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict, dataclass, field
from functools import partial
from datetime import date, datetime, timezone

import csvledger

from ghtraffic.config import DFLT_DATA_DIR, Settings
from ghtraffic.github import GitHubError, GraphQL, Rest, make_graphql, make_rest
from ghtraffic.repos import list_repos
from ghtraffic.tables import (
    MANIFEST_KEY,
    SCHEMA_VERSION,
    TABLES,
    Files,
    read_table,
    table_files,
    write_rows,
)
from ghtraffic.traffic import (
    fetch_daily,
    fetch_popular,
    SOURCE_UNKNOWN,
    popular_latest_rows,
    star_history,
)

LAST_RUN_KEY = "last_run.json"
_log = logging.getLogger("ghtraffic")
#: HTTP statuses meaning "this token cannot read this repo's traffic".
NO_ACCESS_STATUSES = frozenset({401, 403, 404})


@dataclass
class RunReport:
    """What a run did, for logs and ``last_run.json``."""

    started_at: str
    duration_s: float = 0.0
    repos_listed: int = 0
    repos_collected: int = 0
    snapshots: int = 0
    no_access: list[str] = field(default_factory=list)
    errors: dict[str, str] = field(default_factory=dict)
    owner_errors: dict[str, str] = field(default_factory=dict)
    #: Repos whose referrers and paths both came back empty when last read, and that day.
    #: Carried from run to run until the repo is read again.
    no_popular: dict[str, str] = field(default_factory=dict)
    files_changed: int = 0

    @property
    def nothing_listed(self) -> bool:
        """Whether owners failed and no repo at all could be listed.

        >>> RunReport("t", owner_errors={"me": "HTTP 401"}).nothing_listed
        True
        >>> RunReport("t", owner_errors={"me": "HTTP 401"}, repos_listed=3).nothing_listed
        False
        """
        return bool(self.owner_errors) and not self.repos_listed

    def summary(self) -> str:
        """One human line, with no repo names (safe for public logs)."""
        return (
            f"ghtraffic: {self.repos_listed} repos listed, "
            f"{self.repos_collected} collected ({self.snapshots} snapshots), "
            f"{len(self.no_access)} without push access, "
            f"{len(self.errors)} errors, {len(self.owner_errors)} owner errors, "
            f"{self.files_changed} files changed in {self.duration_s:.1f}s"
        )


def _last_snapshots(store: MutableMapping, today: date) -> dict[str, str]:
    years = {str(today.year), str(today.year - 1)}
    last: dict[str, str] = {}
    for r in read_table(store, TABLES["windows"], years=years):
        last[r["repo"]] = max(last.get(r["repo"], ""), str(r["fetched"]))
    return last


def _snapshot_due(last: str | None, today: date, every_days: int) -> bool:
    if not last:
        return True
    return (today - date.fromisoformat(last)).days >= every_days


def write_manifest(store: MutableMapping, *, updated: str) -> dict:
    """Write ``manifest.json``: the schema and the files of every table."""
    return csvledger.write_manifest(
        store, TABLES, key=MANIFEST_KEY, schema_version=SCHEMA_VERSION, updated=updated
    )


def _transports(fn: Callable, graphql, rest) -> dict:
    """The transports ``fn`` takes: ``graphql`` always, ``rest`` when it accepts it."""
    try:
        params = inspect.signature(fn).parameters
    except (TypeError, ValueError):  # a builtin or C callable: graphql only
        params = {}
    takes_rest = "rest" in params or any(
        p.kind is inspect.Parameter.VAR_KEYWORD for p in params.values()
    )
    return {"graphql": graphql, **({"rest": rest} if takes_rest else {})}


def _forget_backfilled(store: MutableMapping, repo: str, cutoff: str) -> None:
    """Drop ``repo``'s backfilled star rows (forks unknown) before ``cutoff``.

    A redo must *replace* the old lower-bound series: merging would leave its rows on the
    days the new series lacks (a day off, a shorter list), a sawtooth. The merge cannot
    delete, so this rewrites the file; live rows (forks known) stay.
    """
    spec = TABLES["stars"]
    path = spec.path_for({"date": cutoff, "repo": repo})
    text = store.get(path)
    if not text:
        return
    rows = csvledger.parse_csv(spec, text)
    keep = [
        r
        for r in rows
        if not (r["repo"] == repo and r["forks"] == "" and r["date"] < cutoff)
    ]
    if len(keep) != len(rows):
        store[path] = csvledger.dump_csv(spec, keep)


def _clear_popular_latest(store: MutableMapping, repos: Iterable[str]) -> int:
    """Drop the ``popular_latest`` rows of ``repos``; return how many files changed.

    ``replace_group`` learns its groups from the new rows, so a repo that now has
    none would keep its previous window. The file stays, with its header.
    """
    spec, gone = TABLES["popular_latest"], set(repos)
    changed = 0
    for path in table_files(store, spec):
        rows = csvledger.parse_csv(spec, store[path])
        keep = [r for r in rows if r["repo"] not in gone]
        if len(keep) != len(rows):
            store[path] = csvledger.dump_csv(spec, keep)
            changed += 1
    return changed


def _last_no_popular(store: MutableMapping) -> dict[str, str]:
    """``no_popular`` as the previous run left it (empty before the key existed)."""
    try:
        last = json.loads(store.get(LAST_RUN_KEY) or "{}").get("no_popular")
    except (ValueError, AttributeError):  # not ours, or cut short
        return {}
    if not isinstance(last, dict):
        return {}
    return {repo: day for repo, day in last.items() if isinstance(day, str)}


def _live_from(store: MutableMapping) -> dict[str, str]:
    """The first day each repo has a live-measured stars row (its forks are known)."""
    first: dict[str, str] = {}
    for r in read_table(store, TABLES["stars"]):
        if r["forks"] != "" and r["date"] < first.get(r["repo"], "9999-99-99"):
            first[r["repo"]] = r["date"]
    return first


def _safely(fn: Callable, repo: str):
    """``(repo, fn(repo), None)``, or ``(repo, None, error)``: one repo never sinks a run."""
    try:
        return repo, fn(repo), None
    except Exception as e:  # noqa: BLE001 - any failure is recorded per repo
        return repo, None, e


def _first_seen(store: MutableMapping, today: date) -> dict[str, str]:
    """When collection of each known repo began: the oldest ``first_seen`` on record.

    A repo recorded before the column existed has none: its earliest snapshot day
    stands in (the earliest data we can prove we held), else nothing, and the
    caller then uses today.
    """
    first: dict[str, str] = {}
    for r in read_table(store, TABLES["repos"]):
        if r.get("first_seen"):
            first[r["repo"]] = str(r["first_seen"])
    years = {str(today.year), str(today.year - 1)}
    for r in read_table(store, TABLES["windows"], years=years):
        first[r["repo"]] = min(first.get(r["repo"], r["fetched"]), str(r["fetched"]))
    return first


def _repo_row(r: dict, last_seen: str, first_seen: str | None = None) -> dict:
    """The ``repos`` row: ``last_seen`` is today; ``first_seen`` keeps its oldest value."""
    return {
        **{c: r.get(c, "") for c in TABLES["repos"].columns},
        "last_seen": last_seen,
        "first_seen": min(first_seen or last_seen, last_seen),
    }


def collect(
    settings: Settings,
    *,
    store: MutableMapping | None = None,
    rest: Rest | None = None,
    graphql: GraphQL | None = None,
    list_repos: Callable[..., Iterable[dict]] = list_repos,
    star_history: Callable[..., list[dict]] = star_history,
    now: Callable[[], datetime] = lambda: datetime.now(timezone.utc),
    log: Callable[[str], None] = _log.info,
) -> RunReport:
    """Run one collection into ``store`` and return its report.

    Args:
        settings: what to collect (:func:`~ghtraffic.config.load_settings`).
        store: where the history lives; default ``~/.local/share/ghtraffic/data``.
        rest, graphql: GitHub transports; default urllib with an env token.
        list_repos: ``(owners, *, graphql, rest, exclude, include_forks,
            include_archived, on_error) -> records`` with the keys of
            :data:`~ghtraffic.repos.REPO_FIELDS`.
        star_history: ``(repo, *, graphql[, rest]) -> stars rows``, for the backfill
            (``rest`` is passed when the callable accepts it; rows with a ``source``
            attribute, see :class:`~ghtraffic.traffic.StarRows`, record it in
            ``backfills``).
        now: the clock; log: where the one-line summary goes.
    """
    store = Files(DFLT_DATA_DIR) if store is None else store
    rest = rest or make_rest()
    graphql = graphql or make_graphql()
    t0 = time.monotonic()
    started = now()
    today = started.date()
    fetched = today.isoformat()
    report = RunReport(started_at=started.isoformat(timespec="seconds"))
    workers = max(1, settings.max_workers)

    def on_owner_error(owner: str, e: Exception) -> None:
        report.owner_errors[owner] = str(e)

    repos = list(
        list_repos(
            settings.owners,
            graphql=graphql,
            rest=rest,
            exclude=settings.exclude,
            include_forks=settings.include_forks,
            include_archived=settings.include_archived,
            on_error=on_owner_error,
        )
    )
    report.repos_listed = len(repos)
    rows: dict[str, list[dict]] = {name: [] for name in TABLES}
    known_first = _first_seen(store, today)
    rows["repos"] = [_repo_row(r, fetched, known_first.get(r["repo"])) for r in repos]

    # star history first, so today's live values (below) win a same-day merge
    if settings.backfill_stars:
        # done: backfilled from a known source. Rows from before the column existed
        # (source unknown) came from the stargazers listing, a lower bound: they are
        # redone once, from the star-history endpoint where it is available.
        done = {
            r["repo"]
            for r in read_table(store, TABLES["backfills"])
            if r["kind"] == "stars"
            and r.get("source", SOURCE_UNKNOWN) != SOURCE_UNKNOWN
        }
        todo = [r["repo"] for r in repos if r["stars"] and r["repo"] not in done]
        backfill = partial(star_history, **_transports(star_history, graphql, rest))
        live_from = _live_from(store) if todo else {}
        with ThreadPoolExecutor(max_workers=workers) as pool:
            for repo, got, err in pool.map(lambda r: _safely(backfill, r), todo):
                if err is not None:
                    report.errors[repo] = f"star backfill: {err}"  # retried next run
                else:
                    # a day measured live is never overwritten by the history's cumulative
                    cutoff = live_from.get(repo, "9999-99-99")
                    _forget_backfilled(store, repo, cutoff)  # the old lower bound goes
                    rows["stars"] += [s for s in got if s["date"] < cutoff]
                    rows["backfills"].append(
                        {
                            "repo": repo,
                            "kind": "stars",
                            "date": fetched,
                            "source": getattr(got, "source", "custom"),
                        }
                    )
    rows["stars"] += [
        {"date": fetched, **{k: r[k] for k in ("repo", "stars", "forks", "watchers")}}
        for r in repos
    ]

    # traffic: only where the token can push
    readable = [r["repo"] for r in repos if r["can_push"]]
    report.no_access = sorted(r["repo"] for r in repos if not r["can_push"])
    last_snap = _last_snapshots(store, today)
    due = {
        repo: _snapshot_due(last_snap.get(repo), today, settings.snapshot_every_days)
        for repo in readable
    }

    def fetch(repo: str) -> dict[str, list[dict]]:
        got = fetch_daily(repo, rest=rest, fetched=fetched)
        popular = fetch_popular(repo, rest=rest, fetched=fetched)
        got["popular_latest"] = popular_latest_rows(popular)  # every run
        if not due[repo]:
            got.pop("windows")
            return got
        return {**got, **popular}

    # a repo no longer listed is dropped, unless its owner may just have failed
    listed = {r["repo"] for r in repos}
    no_popular = {
        repo: day
        for repo, day in _last_no_popular(store).items()
        if repo in listed or report.owner_errors
    }
    with ThreadPoolExecutor(max_workers=workers) as pool:
        for repo, got, err in pool.map(lambda r: _safely(fetch, r), readable):
            if err is not None:
                if (
                    isinstance(err, GitHubError)
                    and err.status in NO_ACCESS_STATUSES
                    and not (err.is_rate_limit or err.is_policy_block)
                ):
                    report.no_access.append(repo)
                else:
                    report.errors[repo] = f"{type(err).__name__}: {err}"
                continue
            report.repos_collected += 1
            report.snapshots += bool(due[repo])
            no_popular.pop(repo, None)
            if not got["popular_latest"]:
                no_popular[repo] = fetched
            for name, table_rows in got.items():
                rows[name] += table_rows
    report.no_access.sort()
    report.no_popular = dict(sorted(no_popular.items()))

    for name, spec in TABLES.items():
        if name != "runs" and rows[name]:
            report.files_changed += write_rows(store, spec, rows[name])
    report.files_changed += _clear_popular_latest(store, report.no_popular)

    report.duration_s = round(time.monotonic() - t0, 1)
    report.files_changed += write_rows(
        store,
        TABLES["runs"],
        [
            {
                "started_at": report.started_at,
                "duration_s": report.duration_s,
                "repos_listed": report.repos_listed,
                "repos_collected": report.repos_collected,
                "repos_no_access": len(report.no_access),
                "snapshots": report.snapshots,
                "errors": len(report.errors) + len(report.owner_errors),
            }
        ],
    )
    store[LAST_RUN_KEY] = json.dumps(asdict(report), indent=2) + "\n"
    write_manifest(store, updated=fetched)
    log(report.summary())
    return report


def has_private_data(store: MutableMapping) -> bool:
    """Whether the history holds anything about a private repo."""
    return any(r["private"] == "true" for r in read_table(store, TABLES["repos"]))


def window_days(store: MutableMapping) -> dict[str, int]:
    """How many distinct days each daily table holds (a quick health check)."""
    return {
        name: len({r["date"] for r in read_table(store, TABLES[name])})
        for name in ("views", "clones")
    }
