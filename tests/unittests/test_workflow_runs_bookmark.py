import unittest
from datetime import datetime, timedelta, timezone
from unittest import mock

import tap_github

REPO = "org/repo"
REPO_RUNS = "/repos/org/repo/actions/runs"
SCHEMAS = {"workflows": {"type": "object"}, "workflow_runs": {"type": "object"}}
MDATA = {"workflows": [], "workflow_runs": []}
BOOKMARK = datetime(2026, 9, 10, tzinfo=timezone.utc)


def workflow_runs_url(workflow_id):
    return f"/repos/org/repo/actions/workflows/{workflow_id}/runs"


def day(offset):
    return (BOOKMARK + timedelta(days=offset)).strftime("%Y-%m-%dT%H:%M:%SZ")


def run(run_id, created, updated=None):
    return {
        "id": run_id,
        "created_at": day(created),
        "updated_at": day(created if updated is None else updated),
        "url": f"{tap_github.api_base_url}{REPO_RUNS}/{run_id}",
    }


class MockResponse:
    def __init__(self, payload, next_url=None):
        self._payload = payload
        self.links = {"next": {"url": next_url}} if next_url else {}

    def json(self):
        return self._payload


class FakeGithub:
    def __init__(self, pages, workflow_ids=(1, 2, 3), total=None):
        self.pages = pages
        self.workflow_ids = workflow_ids
        self.total = total
        self.listed = []

    def __call__(self, source, url, headers={}, **kwargs):
        path, _, query = url.replace(tap_github.api_base_url, "").partition("?")
        if source == "workflows":
            return MockResponse({"workflows": [{"id": i} for i in self.workflow_ids]})
        if source == "workflow_run_details":
            return MockResponse({})
        page = int(query.partition("&page=")[2] or 1)
        self.listed.append((path, page))
        pages = self.pages.get(path, [[]])
        total = self.total
        if total is None:
            total = sum(len(runs) for runs in pages)
        next_url = f"{tap_github.api_base_url}{path}?per_page=100&page={page + 1}"
        return MockResponse(
            {"total_count": total, "workflow_runs": pages[page - 1]},
            next_url if page < len(pages) else None,
        )


def sync(github, bookmarked=True, schemas=SCHEMAS):
    state = {"bookmarks": {REPO: {"workflow_runs": {"since": day(0)}}}} if bookmarked else {}
    with mock.patch("tap_github.authed_get", side_effect=github), mock.patch(
        "tap_github.write_record"
    ) as write, mock.patch("tap_github.singer.Transformer") as transformer:
        transformer.return_value.__enter__.return_value.transform.side_effect = (
            lambda record, *args, **kwargs: record
        )
        state = tap_github.get_all_workflows(schemas, REPO, state, MDATA, None)
    written = [c.args[1]["id"] for c in write.call_args_list if c.args[0] == "workflow_runs"]
    return state, written


class TestWorkflowRuns(unittest.TestCase):
    def test_quiet_repo_needs_one_runs_request(self):
        github = FakeGithub({REPO_RUNS: [[run(1, -40)]]})
        state, written = sync(github)

        self.assertEqual(github.listed, [(REPO_RUNS, 1)])
        self.assertEqual(written, [])
        self.assertGreater(state["bookmarks"][REPO]["workflow_runs"]["since"], day(0))

    def test_run_finished_after_the_bookmark_is_kept_behind_older_updates(self):
        github = FakeGithub({REPO_RUNS: [[run(3, 1), run(2, -1), run(1, -2, 1)]]})

        self.assertEqual(sync(github)[1], [3, 1])

    def test_paging_continues_through_the_lookback_then_stops(self):
        github = FakeGithub(
            {REPO_RUNS: [[run(5, 1)], [run(4, -2)], [run(3, -2.5, 1), run(2, -4, 1)], [run(1, -5)]]}
        )

        self.assertEqual(sync(github)[1], [5, 3, 2])
        self.assertEqual(github.listed, [(REPO_RUNS, 1), (REPO_RUNS, 2), (REPO_RUNS, 3)])

    def test_run_repeated_across_pages_is_written_once(self):
        github = FakeGithub({REPO_RUNS: [[run(3, 2), run(2, 1)], [run(2, 1), run(1, 1)]]})

        self.assertEqual(sync(github)[1], [3, 2, 1])

    def test_everything_is_read_without_a_bookmark(self):
        github = FakeGithub({REPO_RUNS: [[run(2, 1)], [run(1, -400)]]})

        self.assertEqual(sync(github, bookmarked=False)[1], [2, 1])
        self.assertEqual(len(github.listed), 2)

    def test_truncated_list_falls_back_to_each_workflow(self):
        pages = {
            REPO_RUNS: [[run(4, 3), run(3, 2)]],
            workflow_runs_url(1): [[run(4, 3), run(2, 1)], [run(1, -9)], [run(0, -10)]],
            workflow_runs_url(2): [[run(3, 2)]],
        }
        github = FakeGithub(pages, total=tap_github.MAX_LISTED_WORKFLOW_RUNS)

        self.assertEqual(sync(github)[1], [4, 3, 2])
        self.assertEqual(
            github.listed,
            [
                (REPO_RUNS, 1),
                (workflow_runs_url(1), 1),
                (workflow_runs_url(1), 2),
                (workflow_runs_url(2), 1),
                (workflow_runs_url(3), 1),
            ],
        )

    def test_full_list_at_the_limit_still_falls_back(self):
        with mock.patch("tap_github.MAX_LISTED_WORKFLOW_RUNS", 2):
            github = FakeGithub(
                {REPO_RUNS: [[run(3, 3), run(2, 2)]], workflow_runs_url(2): [[run(1, 1)]]}
            )
            self.assertEqual(sync(github)[1], [3, 2, 1])

    def test_no_fallback_when_the_list_reaches_the_lookback(self):
        github = FakeGithub(
            {REPO_RUNS: [[run(2, 1), run(1, -9)]]}, total=tap_github.MAX_LISTED_WORKFLOW_RUNS
        )

        self.assertEqual(sync(github)[1], [2])
        self.assertEqual(github.listed, [(REPO_RUNS, 1)])

    def test_runs_are_not_requested_when_not_selected_or_without_workflows(self):
        for github, schemas in (
            (FakeGithub({}), {"workflows": {"type": "object"}}),
            (FakeGithub({}, workflow_ids=()), SCHEMAS),
        ):
            state, _ = sync(github, bookmarked=False, schemas=schemas)
            self.assertEqual(github.listed, [])
            self.assertEqual(state, {})


if __name__ == "__main__":
    unittest.main()
