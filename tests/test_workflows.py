"""Exercise the SDK-decorated entry points with synthetic installs and no instance I/O."""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, call

import pytest

REPO = "https://git.example.test/acme/catalog"


def install(name, **fields):
    return {
        "id": name,
        "slug": f"app-{name}",
        "git_connected": True,
        "git_repo_url": REPO,
        "git_ref": "main",
        **fields,
    }


def response(body, status=200):
    return SimpleNamespace(status_code=status, json=lambda: body)


@pytest.fixture
def controller(monkeypatch):
    from functions import gitops

    monkeypatch.setattr(gitops, "api", SimpleNamespace(get=AsyncMock(), post=AsyncMock()))
    monkeypatch.setattr(gitops, "tables", SimpleNamespace(insert=AsyncMock()))
    monkeypatch.setattr(gitops, "POLICY", {"catalog": "auto", "preview": "auto"})
    return gitops


def assert_events(controller, result, trigger, *, ref=None, commit=None):
    inserts = controller.tables.insert.await_args_list
    for entry, insert in zip(result["results"], inserts, strict=True):
        table, row = insert.args
        assert table == "gitops-events"
        assert (row["trigger"], row["ref"], row["commit"]) == (trigger, ref, commit)
        for field in ("install_id", "slug", "action", "reason", "outcome", "job_id", "detail"):
            assert row[field] == entry.get(field)


def test_push_queues_only_opted_in_matches_and_records_skips(controller):
    installs = [install("catalog"), install("manual"), install("preview", git_ref="dev")]
    controller.api.get.return_value = response({"solutions": installs})
    controller.api.post.return_value = response({"job_id": "job-1", "reused": True}, 202)
    payload = {"repository": {"clone_url": REPO}, "ref": "refs/heads/main", "after": "a" * 40}

    result = asyncio.run(controller.gitops_github_push(payload=payload))

    controller.api.get.assert_awaited_once_with("/api/solutions")
    controller.api.post.assert_awaited_once_with("/api/solutions/catalog/sync")
    assert (result["matched_installs"], result["synced"]) == (2, 1)
    queued, skipped = result["results"]
    assert (queued["install_id"], queued["action"], queued["outcome"]) == ("catalog", "sync", "queued")
    assert queued["job_id"] == "job-1" and queued["reused"] is True
    assert (skipped["install_id"], skipped["action"], skipped["outcome"]) == ("manual", "skip", "skipped")
    assert_events(controller, result, "github_push", ref="branch:main", commit=payload["after"])


def test_reconcile_records_failure_and_counts_only_queued_jobs(controller):
    installs = [
        install("catalog", update_available_version="2.0"),
        install("manual"),
        install("preview", git_ref="dev", update_available_version="1.1"),
    ]
    controller.api.get.return_value = response(installs)
    controller.api.post.side_effect = [
        response({"detail": "sync blocked"}, 409),
        response({"job_id": "job-2"}),
    ]

    result = asyncio.run(controller.gitops_reconcile())

    assert controller.api.post.await_args_list == [
        call("/api/solutions/catalog/sync"),
        call("/api/solutions/preview/sync"),
    ]
    assert (result["behind"], result["synced"]) == (2, 1)
    failed, queued = result["results"]
    assert (failed["install_id"], failed["outcome"]) == ("catalog", "failed")
    assert (failed["http_status"], failed["detail"]) == (409, "sync blocked")
    assert (queued["install_id"], queued["outcome"], queued["job_id"]) == ("preview", "queued", "job-2")
    assert_events(controller, result, "reconcile")


def test_invalid_push_stops_before_any_instance_io(controller):
    with pytest.raises(controller.UserError, match="Not a usable GitHub push event"):
        asyncio.run(controller.gitops_github_push(payload={}))

    controller.api.get.assert_not_called()
    controller.api.post.assert_not_called()
    controller.tables.insert.assert_not_called()


def test_status_only_reads_even_when_an_auto_install_is_behind(controller):
    controller.api.get.return_value = response([install("catalog", update_available_version="2.0")])

    result = asyncio.run(controller.gitops_status())

    controller.api.get.assert_awaited_once_with("/api/solutions")
    assert (result["auto"], result["behind"]) == (1, 1)
    controller.api.post.assert_not_called()
    controller.tables.insert.assert_not_called()
