"""End-to-end tests of a collection run against a fake GitHub."""

import json
import sys
from datetime import datetime, timezone

import pytest

from ghtraffic.tables import dump_csv
from ghtraffic import TABLES, Files, GitHubError, collect, load_settings, read_table
from ghtraffic.__main__ import main
from ghtraffic.scaffold import WORKFLOW_PATH, init_data_repo


def _node(name, *, perm="WRITE", stars=0, private=False, fork=False):
    return {
        "nameWithOwner": name,
        "isPrivate": private,
        "isFork": fork,
        "isArchived": False,
        "viewerPermission": perm,
        "stargazerCount": stars,
        "forkCount": 1,
        "watchers": {"totalCount": 2},
        "createdAt": "2020-01-01T00:00:00Z",
        "pushedAt": "2026-11-01T00:00:00Z",
        "primaryLanguage": {"name": "Python"},
        "description": "d",
    }


class FakeGitHub:
    """Serves a fixed world; ``days`` is the 14-day window currently visible."""

    def __init__(
        self, days, *, views=3, forbidden=(), sso=(), star_fail=None, history=None
    ):
        self.days, self.views, self.forbidden = days, views, set(forbidden)
        self.sso, self.star_fail = set(sso), star_fail
        self.history = (
            history  # the star-history endpoint's weeks; None: unavailable (404)
        )
        self.calls = []
        self.nodes = {
            "me": [_node("me/a", stars=2), _node("me/b", perm="READ")],
            "org": [_node("org/c", private=True), _node("org/fork", fork=True)],
        }

    def rest(self, path):
        self.calls.append(path)
        if path == "/user":
            return {"login": "me"}
        if path.startswith("/user/orgs"):
            return [{"login": "org"}]
        repo = "/".join(path.split("/")[2:4])
        if repo in self.forbidden:
            raise GitHubError(403, "Must have push access to repository", path=path)
        if repo in self.sso:
            raise GitHubError(
                403, "Resource protected by organization SAML enforcement", path=path
            )
        if "/stargazers/history" in path:
            if self.history is None:
                raise GitHubError(404, "Not Found", path=path)
            page = int(path.split("&page=")[1])
            return self.history[(page - 1) * 30 : page * 30]
        kind = path.split("/traffic/")[1].split("?")[0]
        if kind in ("views", "clones"):
            series = [
                {"timestamp": f"{d}T00:00:00Z", "count": self.views, "uniques": 1}
                for d in self.days
            ]
            return {"count": self.views * len(series), "uniques": 2, kind: series}
        if kind == "popular/referrers":
            return [{"referrer": "google.com", "count": 4, "uniques": 2}]
        if kind == "popular/paths":
            return [
                {"path": f"/{repo}", "title": "t, with comma", "count": 4, "uniques": 2}
            ]
        raise AssertionError(path)

    def graphql(self, query, variables):
        if "stargazers" in query:
            if self.star_fail == "null":
                return {"repository": None}
            if self.star_fail == "502":
                raise GitHubError(502, "Bad gateway")
            return {
                "repository": {
                    "stargazers": {
                        "pageInfo": {"hasNextPage": False, "endCursor": None},
                        "edges": [
                            {"starredAt": "2025-03-01T10:00:00Z"},
                            {"starredAt": "2025-06-01T10:00:00Z"},
                        ],
                    }
                }
            }
        nodes = self.nodes.get(variables["owner"])
        if nodes is None:
            return {"repositoryOwner": None}
        return {
            "repositoryOwner": {
                "repositories": {
                    "pageInfo": {"hasNextPage": False, "endCursor": None},
                    "nodes": nodes,
                }
            }
        }


def _days(start, n):
    from datetime import date, timedelta

    d0 = date.fromisoformat(start)
    return [(d0 + timedelta(i)).isoformat() for i in range(n)]


def _run(store, gh, when, **settings):
    return collect(
        load_settings(**settings),
        store=store,
        rest=gh.rest,
        graphql=gh.graphql,
        now=lambda: datetime.fromisoformat(when).replace(tzinfo=timezone.utc),
        log=lambda s: None,
    )


def test_cold_start_then_update_is_idempotent(tmp_path):
    store = Files(tmp_path)
    gh = FakeGitHub(_days("2026-10-27", 14))
    r = _run(store, gh, "2026-11-10T03:17:00")

    assert r.repos_listed == 4
    assert r.no_access == ["me/b"]  # READ permission: skipped, not an error
    assert r.repos_collected == 3 and not r.errors
    views = read_table(store, TABLES["views"])
    assert len(views) == 3 * 14
    assert {v["repo"] for v in views} == {"me/a", "org/c", "org/fork"}

    snapshot = {k: store[k] for k in store if k.endswith(".csv")}
    _run(store, gh, "2026-11-10T09:00:00")  # same day, same data
    assert {k: store[k] for k in store if k.endswith(".csv") and k != "runs.csv"} == {
        k: v for k, v in snapshot.items() if k != "runs.csv"
    }

    # next day: window slides by one, today's partial count grew
    gh.days, gh.views = _days("2026-10-28", 14), 5
    _run(store, gh, "2026-11-11T03:17:00")
    views = read_table(store, TABLES["views"])
    assert len({v["date"] for v in views}) == 15  # history accumulates
    oldest = [v for v in views if v["date"] == "2026-10-27"]
    assert all(v["count"] == 3 for v in oldest)  # outside the window: kept
    newest = [v for v in views if v["date"] == "2026-11-10"]
    assert all(v["count"] == 5 for v in newest)  # max wins


def test_snapshots_follow_cadence(tmp_path):
    store = Files(tmp_path)
    gh = FakeGitHub(_days("2026-10-27", 14))
    assert _run(store, gh, "2026-11-10T03:00:00").snapshots == 3
    gh.calls.clear()
    assert _run(store, gh, "2026-11-12T03:00:00").snapshots == 0
    assert any(
        "popular" in c for c in gh.calls
    )  # the 'latest' table is refreshed every run
    assert len({r["fetched"] for r in read_table(store, TABLES["popular_latest"])}) == 1
    assert {r["fetched"] for r in read_table(store, TABLES["popular_latest"])} == {
        "2026-11-12"
    }
    assert {r["fetched"] for r in read_table(store, TABLES["referrers"])} == {
        "2026-11-10"
    }  # not a snapshot day
    assert _run(store, gh, "2026-11-23T03:00:00").snapshots == 0
    assert _run(store, gh, "2026-11-24T03:00:00").snapshots == 3
    refs = read_table(store, TABLES["referrers"])
    assert sorted({r["fetched"] for r in refs}) == ["2026-11-10", "2026-11-24"]
    paths = read_table(store, TABLES["paths"])
    assert paths[0]["title"] == "t, with comma"  # CSV quoting round-trips


def test_forbidden_repo_is_reported_not_failed(tmp_path):
    store = Files(tmp_path)
    gh = FakeGitHub(_days("2026-10-27", 14), forbidden={"org/c"})
    r = _run(store, gh, "2026-11-10T03:00:00")
    assert "org/c" in r.no_access and not r.errors
    last = json.loads(store["last_run.json"])
    assert "org/c" in last["no_access"]


def test_unknown_owner_is_reported(tmp_path):
    gh = FakeGitHub(_days("2026-10-27", 14))
    r = _run(Files(tmp_path), gh, "2026-11-10T03:00:00", owners=["me", "ghost"])
    assert "ghost" in r.owner_errors and r.repos_listed == 2


def test_exclusions_and_forks(tmp_path):
    gh = FakeGitHub(_days("2026-10-27", 14))
    r = _run(
        Files(tmp_path),
        gh,
        "2026-11-10T03:00:00",
        owners=["@me"],
        exclude=["org/c"],
        include_forks=False,
    )
    assert r.repos_listed == 2  # me/a, me/b


def test_stars_backfill_and_change_only(tmp_path):
    store = Files(tmp_path)
    gh = FakeGitHub(_days("2026-10-27", 14))
    _run(store, gh, "2026-11-10T03:00:00")
    stars = [s for s in read_table(store, TABLES["stars"]) if s["repo"] == "me/a"]
    assert [(s["date"], s["stars"]) for s in stars] == [
        ("2025-03-01", 1),
        ("2025-06-01", 2),
        ("2026-11-10", 2),  # forks/watchers now known: a change
    ]
    _run(store, gh, "2026-11-11T03:00:00")  # nothing changed: no new row
    assert (
        len([s for s in read_table(store, TABLES["stars"]) if s["repo"] == "me/a"]) == 3
    )
    gh.nodes["me"][0]["stargazerCount"] = 3
    _run(store, gh, "2026-11-12T03:00:00")
    assert (
        len([s for s in read_table(store, TABLES["stars"]) if s["repo"] == "me/a"]) == 4
    )


def test_manifest_lists_partitions(tmp_path):
    store = Files(tmp_path)
    gh = FakeGitHub(_days("2025-12-25", 14))  # spans two years
    _run(store, gh, "2026-01-07T03:00:00")
    m = json.loads(store["manifest.json"])
    assert m["tables"]["views"]["files"] == ["views/2025.csv", "views/2026.csv"]
    assert m["tables"]["repos"]["files"] == ["repos.csv"]


def test_init_and_cli(tmp_path, monkeypatch):
    written = init_data_repo(tmp_path, owners=["me", "org"])
    assert WORKFLOW_PATH in written
    wf = (tmp_path / WORKFLOW_PATH).read_text()
    assert "${{ secrets.GHTRAFFIC_TOKEN }}" in wf and "thorwhalen/ghtraffic@" in wf
    s = load_settings(tmp_path / "ghtraffic.toml")
    assert s.owners == ("me", "org") and s.snapshot_every_days == 14
    assert init_data_repo(tmp_path) == []  # never overwrites by default
    assert main(["init", str(tmp_path / "x")]) == 0


def test_rate_limit_is_an_error_not_no_access():
    assert GitHubError(403, "API rate limit exceeded").is_rate_limit
    assert not GitHubError(403, "Must have push access").is_rate_limit


@pytest.mark.parametrize("name", list(TABLES))
def test_every_table_round_trips_empty(name):
    from ghtraffic.tables import dump_csv, parse_csv

    spec = TABLES[name]
    assert parse_csv(spec, dump_csv(spec, [])) == []


def test_dashboard_schema_matches_tables():
    """The dashboard's TABLE_COLUMNS must equal the Python schema (SSOT)."""
    import re
    from pathlib import Path

    ts = (Path(__file__).parents[1] / "dashboard/src/schema.ts").read_text()
    m = re.search(r"export const TABLE_COLUMNS = (\{.*?\}) as const;", ts, re.S)
    assert m, "TABLE_COLUMNS constant not found in dashboard/src/schema.ts"
    assert json.loads(m.group(1)) == {k: list(v.columns) for k, v in TABLES.items()}


def test_policy_block_is_an_error_not_no_access(tmp_path):
    gh = FakeGitHub(_days("2026-10-27", 14), sso={"org/c"})
    r = _run(Files(tmp_path), gh, "2026-11-10T03:00:00")
    assert "org/c" not in r.no_access and "org/c" in r.errors


@pytest.mark.parametrize("failure", ["null", "502"])
def test_failed_star_backfill_never_sinks_the_run_and_is_retried(tmp_path, failure):
    store = Files(tmp_path)
    gh = FakeGitHub(_days("2026-10-27", 14), star_fail=failure)
    r = _run(store, gh, "2026-11-10T03:00:00")
    assert "me/a" in r.errors and r.repos_collected == 3  # traffic still written
    gh.star_fail = None
    _run(store, gh, "2026-11-11T03:00:00")
    stars = [s for s in read_table(store, TABLES["stars"]) if s["repo"] == "me/a"]
    assert [s["date"] for s in stars][:2] == ["2025-03-01", "2025-06-01"]
    gh.calls.clear()
    _run(store, gh, "2026-11-12T03:00:00")  # done once: not repeated


def test_worker_exception_is_recorded_per_repo(tmp_path):
    gh = FakeGitHub(_days("2026-10-27", 14))
    orig = gh.rest

    def rest(path):
        if path.startswith("/repos/org/c/"):
            raise ValueError("garbage body")
        return orig(path)

    gh.rest = rest
    r = _run(Files(tmp_path), gh, "2026-11-10T03:00:00")
    assert "ValueError" in r.errors["org/c"] and r.repos_collected == 2


def test_change_only_same_day_merges_fieldwise_and_stays_minimal():
    from ghtraffic.tables import merge_rows

    spec = TABLES["stars"]
    live = {"date": "2026-11-10", "repo": "a/b", "stars": 3, "forks": 1, "watchers": 2}
    backfill = {
        "date": "2026-11-10",
        "repo": "a/b",
        "stars": 3,
        "forks": "",
        "watchers": "",
    }
    assert merge_rows(spec, [], [backfill, live]) == [live]
    assert merge_rows(spec, [], [live, backfill]) == [live]  # empty never erases
    day2 = {**live, "date": "2026-11-11"}
    assert merge_rows(spec, [live], [day2]) == [live]  # unchanged: no row
    early = {**live, "date": "2026-11-01"}
    assert merge_rows(spec, [live], [early]) == [early]  # later equal row dropped


def test_unknown_setting_is_refused(tmp_path):
    (tmp_path / "ghtraffic.toml").write_text("[ghtraffic]\nsnapshot_every_day = 7\n")
    with pytest.raises(ValueError, match="snapshot_every_day"):
        load_settings(tmp_path / "ghtraffic.toml")


def test_graphql_partial_errors_are_raised(monkeypatch):
    from ghtraffic import github

    payload = {
        "data": {"x": 1},
        "errors": [{"type": "RATE_LIMITED", "message": "slow"}],
    }
    monkeypatch.setattr(github, "_request", lambda *a, **k: payload)
    with pytest.raises(GitHubError) as e:
        github.make_graphql("tok")("query", {})
    assert e.value.is_rate_limit


def test_guard_refuses_private_data_in_public_repo(tmp_path, monkeypatch):
    from ghtraffic import __main__ as cli
    from ghtraffic import github

    store = Files(tmp_path)
    _run(store, FakeGitHub(_days("2026-10-27", 14)), "2026-11-10T03:00:00")
    monkeypatch.setattr(github, "make_rest", lambda: lambda path: {"private": False})
    assert cli.main(["guard", "--data-dir", str(tmp_path), "--repo", "x/y"]) == 1
    monkeypatch.setattr(github, "make_rest", lambda: lambda path: {"private": True})
    assert cli.main(["guard", "--data-dir", str(tmp_path), "--repo", "x/y"]) == 0


def test_cli_exposes_every_setting():
    from dataclasses import fields

    from ghtraffic.__main__ import _parser
    from ghtraffic.config import Settings

    args = _parser().parse_args(
        ["collect", "--no-include-forks", "--snapshot-every-days", "3"]
    )
    assert args.include_forks is False and args.snapshot_every_days == 3
    assert all(hasattr(args, f.name) for f in fields(Settings))


def test_demo_is_a_complete_data_dir(tmp_path):
    from ghtraffic.demo import make_demo_data

    m = make_demo_data(Files(tmp_path), n_days=30)
    assert (tmp_path / "last_run.json").exists()
    assert all(m["tables"][t]["files"] for t in ("views", "clones", "stars", "repos"))


def test_change_only_on_any_entity():
    """A change-only table can track any entity, not only a repo."""
    from ghtraffic import TableSpec, merge_rows

    spec = TableSpec(
        "metrics",
        ("date", "platform", "package", "metric", "value"),
        key=("date", "platform", "package", "metric"),
        merge="change_only",
        entity=("platform", "package", "metric"),
        int_columns=("value",),
    )
    rows = [
        {"date": d, "platform": "pypi", "package": "p", "metric": m, "value": v}
        for d, m, v in [
            ("2026-01-01", "dependents", 3),
            ("2026-01-08", "dependents", 3),  # unchanged: dropped
            ("2026-01-08", "versions", 3),  # another entity, same value: kept
            ("2026-01-15", "dependents", 4),
        ]
    ]
    kept = merge_rows(spec, [], rows)
    assert [(r["date"], r["metric"]) for r in kept] == [
        ("2026-01-01", "dependents"),
        ("2026-01-15", "dependents"),
        ("2026-01-08", "versions"),
    ]
    assert merge_rows(spec, kept, rows) == kept
    with pytest.raises(ValueError):
        TableSpec("x", ("date", "a"), key=("date", "a"), merge="change_only", entity=())


def test_first_seen_keeps_the_oldest_day(tmp_path):
    store = Files(tmp_path)
    gh = FakeGitHub(_days("2026-10-27", 14))
    _run(store, gh, "2026-11-10T03:00:00")
    _run(store, gh, "2026-11-12T03:00:00")
    repos = {r["repo"]: r for r in read_table(store, TABLES["repos"])}
    assert {r["first_seen"] for r in repos.values()} == {"2026-11-10"}
    assert {r["last_seen"] for r in repos.values()} == {"2026-11-12"}


def test_first_seen_of_a_repo_recorded_before_the_column_comes_from_its_first_snapshot(
    tmp_path,
):
    store = Files(tmp_path)
    gh = FakeGitHub(_days("2026-10-27", 14))
    _run(store, gh, "2026-11-10T03:00:00")
    # make it look like an older data dir: no first_seen on any repo row
    rows = read_table(store, TABLES["repos"])
    for r in rows:
        r["first_seen"] = ""
    store["repos.csv"] = dump_csv(TABLES["repos"], rows)
    _run(store, gh, "2026-11-12T03:00:00")
    got = {r["repo"]: r["first_seen"] for r in read_table(store, TABLES["repos"])}
    assert got["me/a"] == "2026-11-10"
    assert got["me/b"] == "2026-11-12"  # never snapshotted (no access): today


# ---- star history from GitHub's star-history endpoint ----


def _weeks(*weeks):
    """Endpoint entries, newest first, from ``(sunday_iso, [7 daily counts])`` pairs."""
    from datetime import datetime, timezone

    out = [
        {
            "week": int(
                datetime.fromisoformat(d).replace(tzinfo=timezone.utc).timestamp()
            ),
            "total": sum(days),
            "days": days,
        }
        for d, days in weeks
    ]
    return sorted(out, key=lambda e: -e["week"])


def test_history_rows_are_cumulative_by_day_from_the_weekly_entries():
    from ghtraffic.traffic import star_history_from_weeks

    weeks = _weeks(
        ("2026-01-04", [1, 0, 0, 0, 0, 0, 2]), ("2025-12-28", [0, 0, 3, 0, 0, 0, 0])
    )
    got = star_history_from_weeks("me/a", weeks)
    assert [(r["date"], r["stars"]) for r in got] == [
        ("2025-12-30", 3),
        ("2026-01-04", 4),
        ("2026-01-10", 6),
    ]
    assert all(r["forks"] == "" and r["watchers"] == "" for r in got)
    assert star_history_from_weeks("me/a", []) == []


def test_star_weeks_walks_pages_until_a_short_one():
    from ghtraffic.traffic import star_weeks

    week = {"week": 0, "total": 0, "days": [0] * 7}
    pages = {1: [week] * 30, 2: [week] * 30, 3: [week] * 5}
    asked = []

    def rest(path):
        asked.append(path)
        return pages[int(path.split("&page=")[1])]

    assert len(list(star_weeks("me/a", rest=rest))) == 65
    assert [p.split("?")[1] for p in asked] == [
        f"per_page=30&page={n}" for n in (1, 2, 3)
    ]


def test_backfill_uses_the_history_endpoint_for_repos_without_push_access(tmp_path):
    store = Files(tmp_path)
    history = _weeks(
        ("2025-02-23", [0, 0, 0, 0, 0, 0, 1]), ("2025-05-25", [0, 0, 0, 0, 0, 0, 1])
    )
    gh = FakeGitHub(_days("2026-10-27", 14), history=history)
    gh.nodes["me"][1]["stargazerCount"] = 2  # me/b: READ permission, no push access
    _run(store, gh, "2026-11-10T03:00:00")
    stars = [s for s in read_table(store, TABLES["stars"]) if s["repo"] == "me/b"]
    assert [(s["date"], s["stars"]) for s in stars][:2] == [
        ("2025-03-01", 1),
        ("2025-05-31", 2),
    ]
    backfills = {b["repo"]: b["source"] for b in read_table(store, TABLES["backfills"])}
    assert backfills["me/a"] == backfills["me/b"] == "history"


def test_backfill_falls_back_to_stargazers_where_the_endpoint_is_unavailable(tmp_path):
    store = Files(tmp_path)
    gh = FakeGitHub(_days("2026-10-27", 14), history=None)  # 404
    _run(store, gh, "2026-11-10T03:00:00")
    sources = {b["repo"]: b["source"] for b in read_table(store, TABLES["backfills"])}
    assert sources["me/a"] == "stargazers"
    n = len(gh.calls)
    _run(store, gh, "2026-11-14T03:00:00")  # a known source is not redone
    assert not any("stargazers/history" in c for c in gh.calls[n:])


def test_legacy_backfills_without_a_source_are_redone_once_from_the_endpoint(tmp_path):
    store = Files(tmp_path)
    store["backfills.csv"] = "repo,kind,date\nme/a,stars,2026-11-01\n"
    history = _weeks(("2025-02-23", [0, 0, 0, 0, 0, 0, 1]))
    gh = FakeGitHub(_days("2026-10-27", 14), history=history)
    _run(store, gh, "2026-11-10T03:00:00")
    sources = {b["repo"]: b["source"] for b in read_table(store, TABLES["backfills"])}
    assert sources["me/a"] == "history"
    n = len(gh.calls)
    _run(store, gh, "2026-11-14T03:00:00")
    assert not any("stargazers/history" in c for c in gh.calls[n:])


def test_history_never_overwrites_a_live_measured_day(tmp_path):
    store = Files(tmp_path)
    store["stars.csv"] = "date,repo,stars,forks,watchers\n2026-11-03,me/a,9,1,1\n"
    history = _weeks(("2026-11-01", [1, 1, 1, 1, 1, 1, 1]))
    gh = FakeGitHub(_days("2026-10-27", 14), history=history)
    _run(store, gh, "2026-11-10T03:00:00")
    stars = {
        s["date"]: s["stars"]
        for s in read_table(store, TABLES["stars"])
        if s["repo"] == "me/a"
    }
    assert (
        stars["2026-11-03"] == 9 and "2026-11-01" in stars and "2026-11-04" not in stars
    )


def test_a_rate_limited_history_raises_instead_of_falling_back():
    from ghtraffic.traffic import star_history

    def rest(path):
        raise GitHubError(403, "API rate limit exceeded", path=path)

    with pytest.raises(GitHubError):
        star_history("me/a", graphql=lambda *a: pytest.fail("fell back"), rest=rest)


def test_a_custom_star_history_without_rest_still_works(tmp_path):
    store = Files(tmp_path)
    gh = FakeGitHub(_days("2026-10-27", 14))
    seen = []

    def mine(repo, *, graphql):
        seen.append(repo)
        return [
            {
                "date": "2025-01-01",
                "repo": repo,
                "stars": 1,
                "forks": "",
                "watchers": "",
            }
        ]

    collect(
        load_settings(owners=("me",)),
        store=store,
        rest=gh.rest,
        graphql=gh.graphql,
        star_history=mine,
        now=lambda: datetime(2026, 11, 10, 3, tzinfo=timezone.utc),
        log=lambda s: None,
    )
    assert "me/a" in seen
    assert {b["source"] for b in read_table(store, TABLES["backfills"])} == {"custom"}


def test_a_redo_replaces_old_lower_bound_rows_instead_of_merging(tmp_path):
    store = Files(tmp_path)
    store["stars.csv"] = (
        "date,repo,stars,forks,watchers\n"
        "2025-03-02,me/a,1,,\n2025-03-09,me/a,2,,\n2026-11-01,me/a,5,1,1\n"
    )
    store["backfills.csv"] = "repo,kind,date\nme/a,stars,2026-11-01\n"
    history = _weeks(("2025-02-23", [0, 0, 0, 0, 0, 0, 1]), ("2025-03-02", [0, 0, 0, 0, 0, 0, 1]))
    gh = FakeGitHub(_days("2026-10-27", 14), history=history)
    _run(store, gh, "2026-11-10T03:00:00")
    stars = [(s["date"], s["stars"]) for s in read_table(store, TABLES["stars"]) if s["repo"] == "me/a"]
    assert stars[:2] == [("2025-03-01", 1), ("2025-03-08", 2)]  # the old 03-02, 03-09 are gone
    assert ("2026-11-01", 5) in stars  # a live row stays


def test_an_error_past_the_last_page_ends_the_list():
    from ghtraffic.traffic import star_weeks

    week = {"week": 0, "total": 0, "days": [0] * 7}

    def rest(path):
        if "page=2" in path:
            raise GitHubError(422, "Validation Failed", path=path)
        return [week] * 30

    assert len(list(star_weeks("me/a", rest=rest))) == 30


def test_a_week_whose_days_do_not_add_up_keeps_its_stars():
    from ghtraffic.traffic import star_history_from_weeks

    got = star_history_from_weeks("a/b", [{"week": 1767484800, "total": 3, "days": [1]}])
    assert [(r["date"], r["stars"]) for r in got] == [("2026-01-04", 3)]


def test_an_empty_fallback_is_not_recorded_as_a_backfill(tmp_path):
    from ghtraffic.traffic import star_history

    def rest(path):
        raise GitHubError(404, "Not Found", path=path)

    def graphql(q, v):
        return {"repository": {"stargazers": {"pageInfo": {"hasNextPage": False}, "edges": []}}}

    with pytest.raises(GitHubError):
        star_history("me/a", graphql=graphql, rest=rest)


def test_dashboard_column_kinds_cover_every_column():
    import re
    from pathlib import Path

    ts = (Path(__file__).parents[1] / "dashboard/src/schema.ts").read_text()
    block = re.search(r"export const COLUMN_KINDS = \{(.*?)\} as const", ts, re.S).group(1)
    kinds = set(re.findall(r"^\s*(\w+):", block, re.M))
    assert {c for spec in TABLES.values() for c in spec.columns} <= kinds


def _collect_cli(monkeypatch, gh, *argv):
    module = sys.modules["ghtraffic.collect"]  # the attribute is the function
    monkeypatch.setattr(module, "make_rest", lambda: gh.rest)
    monkeypatch.setattr(module, "make_graphql", lambda: gh.graphql)
    return main(["collect", *argv])


def test_a_run_that_lists_nothing_because_owners_failed_exits_1(tmp_path, monkeypatch):
    gh = FakeGitHub(_days("2026-10-27", 14))
    data = ("--data-dir", str(tmp_path / "d"))
    assert _collect_cli(monkeypatch, gh, *data, "--owners", "ghost") == 1
    # one owner of two failed: only --fail-on-errors makes that a failure
    some = (*data, "--owners", "me", "--owners", "ghost")
    assert _collect_cli(monkeypatch, gh, *some) == 0
    assert _collect_cli(monkeypatch, gh, *some, "--fail-on-errors") == 1


def test_a_refused_token_exits_1(tmp_path, monkeypatch):
    class Refused(FakeGitHub):
        def rest(self, path):
            raise GitHubError(401, "Bad credentials", path=path)

    gh = Refused([])
    assert _collect_cli(monkeypatch, gh, "--data-dir", str(tmp_path)) == 1
    assert "@me" in json.loads((tmp_path / "last_run.json").read_text())["owner_errors"]


def test_owners_without_repos_are_not_a_failure(tmp_path, monkeypatch):
    gh = FakeGitHub([])
    gh.nodes["me"] = []
    argv = ("--data-dir", str(tmp_path), "--owners", "me")
    assert _collect_cli(monkeypatch, gh, *argv) == 0


def test_a_given_config_path_must_exist_and_the_default_may_be_missing(
    tmp_path, monkeypatch, capsys
):
    gh = FakeGitHub(_days("2026-10-27", 14))
    data = tmp_path / "d"
    missing = tmp_path / "typo.toml"
    argv = ("--data-dir", str(data))
    assert _collect_cli(monkeypatch, gh, *argv, "--config", "") == 2
    assert _collect_cli(monkeypatch, gh, *argv, "--config", str(missing)) == 2
    assert str(missing) in capsys.readouterr().err
    assert not gh.calls and not data.exists()
    assert _collect_cli(monkeypatch, gh, *argv) == 0


def test_a_run_that_finds_no_referrers_or_paths_clears_the_latest_window(tmp_path):
    class Quiet(FakeGitHub):
        quiet = ()

        def rest(self, path):
            if "/popular/" in path and "/".join(path.split("/")[2:4]) in self.quiet:
                return []
            return super().rest(path)

    def latest():
        return {r["repo"] for r in read_table(store, TABLES["popular_latest"])}

    store = Files(tmp_path)
    gh = Quiet(_days("2026-10-27", 14))
    r = _run(store, gh, "2026-11-10T03:00:00")
    everyone = {"me/a", "org/c", "org/fork"}
    assert latest() == everyone and r.no_popular == {}

    gh.quiet = {"me/a"}
    r = _run(store, gh, "2026-11-11T03:00:00")
    assert latest() == everyone - {"me/a"} and r.no_popular == {"me/a": "2026-11-11"}
    assert json.loads(store["last_run.json"])["no_popular"] == {"me/a": "2026-11-11"}

    gh.quiet = everyone
    gh.sso = {"org/c"}  # a repo that could not be read keeps what it had
    r = _run(store, gh, "2026-11-12T03:00:00")
    assert latest() == {"org/c"} and set(r.no_popular) == {"me/a", "org/fork"}
    # a run that cannot read a repo keeps what the last reading said, and its day
    gh.sso = everyone
    r = _run(store, gh, "2026-11-13T03:00:00")
    assert r.no_popular == {"me/a": "2026-11-12", "org/fork": "2026-11-12"}
    r = _run(store, gh, "2026-11-13T04:00:00", exclude=["org/*"])
    assert set(r.no_popular) == {"me/a"}  # a repo no longer listed is dropped
    gh.quiet = gh.sso = ()
    assert _run(store, gh, "2026-11-14T03:00:00").no_popular == {}
    assert latest() == everyone
    # the snapshots, taken on their own day, are history: they stay
    assert {x["repo"] for x in read_table(store, TABLES["referrers"])} == everyone


def test_guard_refuses_when_it_cannot_read_the_repo(tmp_path, monkeypatch, capsys):
    def refused(path):
        raise GitHubError(401, "Bad credentials", path=path)

    monkeypatch.setattr("ghtraffic.github.make_rest", lambda: refused)
    assert main(["guard", "--data-dir", str(tmp_path), "--repo", "me/data"]) == 1
    assert "HTTP 401" in capsys.readouterr().err
