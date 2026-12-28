import unittest
from datetime import datetime, timedelta, timezone
from unittest import mock

import tap_github

REPO = "org/repo"
UNFINISHED = tap_github.UNFINISHED_WORKFLOW_RUNS_KEY
REPO_RUNS = "/repos/org/repo/actions/runs"
SCHEMAS = {"workflows": {"type": "object"}, "workflow_runs": {"type": "object"}}
MDATA = {"workflows": [], "workflow_runs": []}
BOOKMARK = datetime(2026, 9, 10, tzinfo=timezone.utc)


def workflow_runs_url(workflow_id):
    return f"/repos/org/repo/actions/workflows/{workflow_id}/runs"


def day(offset):
    return (BOOKMARK + timedelta(days=offset)).strftime("%Y-%m-%dT%H:%M:%SZ")


def run(run_id, created, updated=None, status="completed"):
    return {
        "status": status,
        "id": run_id,
        "created_at": day(created),
        "updated_at": day(created if updated is None else updated),
        "url": f"{tap_github.api_base_url}{REPO_RUNS}/{run_id}",
    }


class MockResponse:
    def __init__(self, payload, next_url=None, status_code=200):
        self._payload = payload
        self.status_code = status_code
        self.links = {"next": {"url": next_url}} if next_url else {}

    def json(self):
        return self._payload


class FakeGithub:
    def __init__(self, pages, workflow_ids=(1, 2, 3), total=None, by_id=None):
        self.pages = pages
        self.by_id = by_id or {}
        self.workflow_ids = workflow_ids
        self.total = total
        self.listed = []

    def __call__(self, source, url, headers={}, **kwargs):
        path, _, query = url.replace(tap_github.api_base_url, "").partition("?")
        if source == "workflows":
            return MockResponse({"workflows": [{"id": i} for i in self.workflow_ids]})
        if source == "workflow_run_details":
            return MockResponse({})
        run_id = path.rpartition("/")[2]
        if run_id.isdigit():
            self.listed.append((path, 1))
            found = self.by_id.get(int(run_id))
            if isinstance(found, Exception):
                raise found
            if isinstance(found, int):
                return MockResponse({}, status_code=found)
            return MockResponse(found)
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


def sync(github, bookmarked=True, schemas=SCHEMAS, unfinished=()):
    state = {"bookmarks": {REPO: {"workflow_runs": {"since": day(0)}}}} if bookmarked else {}
    if unfinished:
        state["bookmarks"][REPO][UNFINISHED] = {"ids": list(unfinished)}
    with mock.patch("tap_github.authed_get", side_effect=github), mock.patch(
        "tap_github.write_record"
    ) as write, mock.patch("tap_github.singer.Transformer") as transformer, mock.patch(
        "tap_github.singer.utils.now", return_value=BOOKMARK + timedelta(days=5)
    ):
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

    def saved_ids(self, state):
        return state["bookmarks"][REPO].get(UNFINISHED, {}).get("ids")

    def test_unfinished_runs_are_remembered_until_too_old(self):
        github = FakeGithub(
            {
                REPO_RUNS: [
                    [
                        run(4, 1),
                        run(3, 1, status="waiting"),
                        run(2, -2, status="in_progress"),
                        run(1, -31, status="queued"),
                    ]
                ]
            }
        )

        self.assertEqual(self.saved_ids(sync(github)[0]), [2, 3])

    def test_run_finishing_after_the_lookback_is_loaded_by_id(self):
        github = FakeGithub(
            {REPO_RUNS: [[run(9, 1), run(8, -4)], [run(1, -9, 1)]]}, by_id={1: run(1, -9, 1)}
        )
        state, written = sync(github, unfinished=[1])

        self.assertEqual(written, [9, 1])
        self.assertEqual(github.listed, [(REPO_RUNS, 1), (f"{REPO_RUNS}/1", 1)])
        self.assertIsNone(self.saved_ids(state))

    def test_listed_unfinished_run_is_not_loaded_again(self):
        github = FakeGithub({REPO_RUNS: [[run(1, -2, 1)]]})
        state, written = sync(github, unfinished=[1])

        self.assertEqual(written, [1])
        self.assertEqual(github.listed, [(REPO_RUNS, 1)])
        self.assertIsNone(self.saved_ids(state))

    def test_run_still_waiting_is_kept_without_writing_it_again(self):
        waiting = run(1, -9, status="waiting")
        state, written = sync(FakeGithub({}, by_id={1: waiting}), unfinished=[1])

        self.assertEqual(written, [])
        self.assertEqual(self.saved_ids(state), [1])

    def test_run_that_finished_before_the_bookmark_is_written_after_a_failed_check(self):
        for github in (
            FakeGithub({}, by_id={1: run(1, -9, -1)}),
            FakeGithub({REPO_RUNS: [[run(1, -9, -1)]]}),
        ):
            state, written = sync(github, unfinished=[1])

            self.assertEqual(written, [1])
            self.assertIsNone(self.saved_ids(state))

    def test_deleted_runs_are_dropped_and_failed_checks_are_kept(self):
        by_id = {1: 404, 2: 403, 3: tap_github.BadGatewayError("502")}
        state, written = sync(FakeGithub({}, by_id=by_id), unfinished=[1, 2, 3])

        self.assertEqual(written, [])
        self.assertEqual(self.saved_ids(state), [2, 3])
        self.assertGreater(state["bookmarks"][REPO]["workflow_runs"]["since"], day(0))


if __name__ == "__main__":
    unittest.main()
