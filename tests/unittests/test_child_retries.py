import copy
import unittest
from datetime import datetime, timedelta, timezone
from unittest import mock

import tap_github

REPO = "org/repo"
START_DATE = "2026-01-01T00:00:00Z"
UPDATED = "2026-03-01T00:00:00Z"
PR_STREAMS = [
    "pull_requests",
    "reviews",
    "review_comments",
    "pr_commits",
    "pull_request_files",
    "pull_request_details",
]
PR_SCHEMAS = {stream: {"type": "object"} for stream in PR_STREAMS}
PR_MDATA = {stream: [] for stream in PR_STREAMS}
RUN_SCHEMAS = {s: {"type": "object"} for s in ("workflows", "workflow_runs", "workflow_run_jobs")}
RUN_MDATA = {s: [] for s in RUN_SCHEMAS}


class MockResponse:
    def __init__(self, payload, status_code=200):
        self._payload = payload
        self.status_code = status_code
        self.links = {}

    def json(self):
        return copy.deepcopy(self._payload)


class FakeGithub:
    def __init__(self, failing=(), list_prs=True, list_runs=True):
        self.failing = failing
        self.list_prs = list_prs
        self.list_runs = list_runs
        self.urls = []

    def __call__(self, source, url, headers={}, **kwargs):
        path = url.replace(tap_github.api_base_url, "").split("?")[0]
        self.urls.append(path)
        if any(path.endswith(suffix) for suffix in self.failing):
            raise tap_github.BadGatewayError("502")
        pr = {
            "id": 70,
            "number": 7,
            "state": "closed",
            "updated_at": UPDATED,
            "url": tap_github.api_base_url + "/repos/org/repo/pulls/7",
        }
        return MockResponse(
            {
                "/repos/org/repo/pulls": [pr] if self.list_prs else [],
                "/repos/org/repo/pulls/7": pr,
                "/repos/org/repo/pulls/7/reviews": [{"id": 1}],
                "/repos/org/repo/pulls/7/comments": [{"id": 2}],
                "/repos/org/repo/pulls/7/commits": [{"sha": "aaa"}, {"sha": "bbb"}],
                "/repos/org/repo/commits/aaa": {"files": [], "stats": {}},
                "/repos/org/repo/commits/bbb": {"files": [], "stats": {}},
                "/repos/org/repo/pulls/7/files": [{"sha": "f"}],
                "/repos/org/repo/actions/workflows": {"workflows": [{"id": 1}]},
                "/repos/org/repo/actions/runs": {
                    "workflow_runs": [
                        {"id": 9, "created_at": UPDATED, "updated_at": UPDATED, "url": "u"}
                    ]
                    if self.list_runs
                    else []
                },
                "/repos/org/repo/actions/runs/9/jobs": {"jobs": [{"id": 90}]},
            }.get(path, {})
        )


def sync(func, schemas, mdata, state, github):
    with mock.patch("tap_github.authed_get", side_effect=github), mock.patch(
        "tap_github.write_record"
    ) as write:
        state = func(schemas, REPO, state, mdata, START_DATE)
    return state, [call.args[0] for call in write.call_args_list]


def sync_prs(state, github):
    return sync(tap_github.get_all_pull_requests, PR_SCHEMAS, PR_MDATA, state, github)


def sync_runs(state, github):
    return sync(tap_github.get_all_workflows, RUN_SCHEMAS, RUN_MDATA, state, github)


def retries(state, key):
    return tap_github.get_child_retries(state, REPO, key)


class TestPullRequestRetries(unittest.TestCase):
    KEY = tap_github.PULL_REQUESTS_RETRY_KEY

    def test_each_failed_child_is_recorded_and_the_rest_still_load(self):
        cases = {
            "/pulls/7/reviews": "reviews",
            "/pulls/7/comments": "review_comments",
            "/pulls/7/commits": "pr_commits",
            "/pulls/7/files": "pull_request_files",
            "/pulls/7": "pull_request_details",
        }
        for path, failed in cases.items():
            with self.subTest(failed=failed):
                state, written = sync_prs({}, FakeGithub(failing=[path]))

                self.assertEqual(set(written), set(PR_STREAMS) - {failed})
                self.assertEqual(
                    retries(state, self.KEY), {"7": {"id": 70, "streams": {failed: 1}}}
                )
                self.assertIn("since", state["bookmarks"][REPO]["pull_requests"])

    def test_one_failed_commit_does_not_drop_the_others(self):
        state, written = sync_prs({}, FakeGithub(failing=["/commits/aaa"]))

        self.assertEqual(written.count("pr_commits"), 1)
        self.assertEqual(
            retries(state, self.KEY), {"7": {"id": 70, "streams": {"pr_commits": 1}}}
        )

    def test_next_run_reloads_only_the_failed_stream_and_clears_the_retry(self):
        state, _ = sync_prs({}, FakeGithub(failing=["/pulls/7/reviews"]))
        state, written = sync_prs(state, FakeGithub(list_prs=False))

        self.assertEqual(written, ["reviews"])
        self.assertNotIn(self.KEY, state["bookmarks"][REPO])

    def test_repeated_failure_stops_after_the_limit(self):
        state, _ = sync_prs({}, FakeGithub(failing=["/pulls/7/reviews"]))
        github = FakeGithub(failing=["/pulls/7/reviews"], list_prs=False)
        for _ in range(tap_github.MAX_CHILD_RETRY_RUNS - 1):
            state, _ = sync_prs(state, github)
        self.assertEqual(
            retries(state, self.KEY)["7"]["streams"], {"reviews": tap_github.MAX_CHILD_RETRY_RUNS}
        )

        state, _ = sync_prs(state, github)
        self.assertEqual(retries(state, self.KEY), {})

    def pending(self, failures=1):
        return {
            "bookmarks": {
                REPO: {self.KEY: {"7": {"id": 70, "streams": {"reviews": failures}}}}
            }
        }

    def test_deleted_pull_request_is_dropped_from_retries(self):
        with mock.patch(
            "tap_github.authed_get",
            side_effect=lambda source, url, headers={}, **kwargs: MockResponse({}, 404),
        ):
            state = tap_github.get_all_pull_requests(
                PR_SCHEMAS, REPO, self.pending(), PR_MDATA, START_DATE
            )

        self.assertEqual(retries(state, self.KEY), {})

    def test_retry_does_not_need_the_pull_request_details(self):
        github = FakeGithub(list_prs=False)
        _, written = sync_prs(self.pending(), github)

        self.assertEqual(written, ["reviews"])
        self.assertNotIn("/repos/org/repo/pulls/7", github.urls)

    def test_retry_and_scan_in_one_run_count_once(self):
        state, _ = sync_prs(self.pending(), FakeGithub(failing=["/pulls/7/reviews"]))

        self.assertEqual(retries(state, self.KEY)["7"]["streams"], {"reviews": 2})

    def test_scan_failure_after_a_successful_retry_is_recorded(self):
        github = FakeGithub()
        reviews = []

        def get(source, url, headers={}, **kwargs):
            if source == "reviews":
                reviews.append(url)
                if len(reviews) > 1:
                    raise tap_github.BadGatewayError("502")
            return github(source, url, headers, **kwargs)

        state, _ = sync_prs(self.pending(failures=4), get)

        self.assertGreater(len(reviews), 1)
        self.assertEqual(retries(state, self.KEY)["7"]["streams"], {"reviews": 1})

    def test_scan_does_not_restart_an_exhausted_retry(self):
        state, _ = sync_prs(
            self.pending(tap_github.MAX_CHILD_RETRY_RUNS), FakeGithub(failing=["/pulls/7/reviews"])
        )

        self.assertEqual(retries(state, self.KEY), {})

    def test_deselected_stream_keeps_its_retry(self):
        schemas = {k: v for k, v in PR_SCHEMAS.items() if k != "reviews"}
        for list_prs in (True, False):
            with self.subTest(list_prs=list_prs):
                state, _ = sync(
                    tap_github.get_all_pull_requests,
                    schemas,
                    PR_MDATA,
                    self.pending(),
                    FakeGithub(list_prs=list_prs),
                )
                self.assertEqual(retries(state, self.KEY)["7"]["streams"], {"reviews": 1})


class TestPullRequestChildPages(unittest.TestCase):
    def test_every_page_of_each_child_is_read(self):
        cases = {
            "reviews": lambda s: tap_github.get_reviews_for_pr(7, s, REPO, {}, []),
            "review_comments": lambda s: tap_github.get_review_comments_for_pr(7, s, REPO, {}, []),
            "pr_commits": lambda s: tap_github.get_commits_for_pr(7, 70, s, REPO, {}, []),
            "pull_request_files": lambda s: tap_github.get_pull_request_files(7, 70, s, REPO, {}, []),
        }

        def get(source, url, headers={}, **kwargs):
            if source == "commit_details":
                return MockResponse({"files": [], "stats": {}})
            if "page=2" in url:
                return MockResponse([{"id": 2, "sha": "b"}])
            self.assertIn("per_page=100", url)
            page = MockResponse([{"id": 1, "sha": "a"}])
            page.links = {"next": {"url": url + "&page=2"}}
            return page

        for stream, read in cases.items():
            with self.subTest(stream=stream), mock.patch("tap_github.authed_get", side_effect=get):
                self.assertEqual(len(list(read({"type": "object"}))), 2)


class TestWorkflowRunJobRetries(unittest.TestCase):
    KEY = tap_github.WORKFLOW_RUN_JOBS_RETRY_KEY

    def test_failed_jobs_are_recorded_then_reloaded(self):
        state, written = sync_runs({}, FakeGithub(failing=["/runs/9/jobs"]))

        self.assertEqual(written, ["workflows", "workflow_runs"])
        self.assertEqual(
            retries(state, self.KEY), {"9": {"id": 9, "streams": {"workflow_run_jobs": 1}}}
        )
        self.assertIn("since", state["bookmarks"][REPO]["workflow_runs"])

        state["bookmarks"][REPO]["workflow_runs"] = {"since": START_DATE}
        state, _ = sync_runs(state, FakeGithub(failing=["/runs/9/jobs"]))
        self.assertEqual(retries(state, self.KEY)["9"]["streams"], {"workflow_run_jobs": 2})

        state, written = sync_runs(state, FakeGithub(list_runs=False))

        self.assertEqual(written, ["workflow_run_jobs", "workflows"])
        self.assertNotIn(self.KEY, state["bookmarks"][REPO])


    def test_scan_failure_after_a_successful_retry_is_recorded(self):
        github = FakeGithub()
        jobs = []

        def get(source, url, headers={}, **kwargs):
            if source == "workflow_run_jobs":
                jobs.append(url)
                if len(jobs) > 1:
                    raise tap_github.BadGatewayError("502")
            return github(source, url, headers, **kwargs)

        pending = {"9": {"id": 9, "streams": {"workflow_run_jobs": 4}}}
        state, _ = sync_runs({"bookmarks": {REPO: {self.KEY: pending}}}, get)

        self.assertGreater(len(jobs), 1)
        self.assertEqual(retries(state, self.KEY)["9"]["streams"], {"workflow_run_jobs": 1})


class TestBookmarkIsTheStreamStart(unittest.TestCase):
    def test_bookmark_is_taken_before_the_first_page(self):
        begin = datetime(2026, 5, 1, tzinfo=timezone.utc)
        cases = [
            ("pull_requests", tap_github.get_all_pull_requests, {"pull_requests": {}}, {"pull_requests": []}),
            ("commits", tap_github.get_all_commits, {}, []),
            ("issues", tap_github.get_all_issues, {}, []),
            ("comments", tap_github.get_all_comments, {}, []),
        ]
        for stream, func, schema, mdata in cases:
            with self.subTest(stream=stream):
                clock = [begin]

                def get(source, url, headers={}, **kwargs):
                    clock[0] += timedelta(hours=1)
                    if source == stream:
                        return MockResponse([{"id": 1, "number": 1, "sha": "a", "updated_at": UPDATED}])
                    return MockResponse({})

                with mock.patch("tap_github.singer.utils.now", side_effect=lambda: clock[0]), mock.patch(
                    "tap_github.authed_get", side_effect=get
                ), mock.patch("tap_github.get_commit_lookups", return_value=({}, 0)), mock.patch(
                    "tap_github.write_record"
                ) as write:
                    state = func(schema, REPO, {}, mdata, START_DATE)

                self.assertEqual(write.call_count, 1)
                self.assertEqual(
                    state["bookmarks"][REPO][stream]["since"],
                    tap_github.singer.utils.strftime(begin),
                )


class HttpResponse(MockResponse):
    text = "Server Error"
    headers = {}
    content = b"{}"


@mock.patch("time.sleep")
@mock.patch("tap_github.get_request_timeout", return_value=300)
@mock.patch("tap_github.refresh_token_if_expired")
class TestSmallerPages(unittest.TestCase):
    URL = "https://api.github.com/x/jobs?sort=updated&per_page=100"

    def test_page_offset_is_preserved(self, *_):
        self.assertIn("per_page=25", tap_github.smaller_page_url(self.URL))
        self.assertNotIn("&page=", tap_github.smaller_page_url(self.URL))
        self.assertTrue(tap_github.smaller_page_url(self.URL + "&page=3").endswith("per_page=25&page=9"))
        self.assertIsNone(tap_github.smaller_page_url("https://api.github.com/x?per_page=25"))
        self.assertIsNone(tap_github.smaller_page_url("https://api.github.com/x"))

    def fetch(self, small_status, **kwargs):
        urls = []

        def request(self_, method, url, headers, timeout):
            urls.append(url)
            return HttpResponse({}, 502 if "per_page=100" in url else small_status)

        with mock.patch("requests.Session.request", autospec=True, side_effect=request):
            try:
                pages = list(
                    tap_github.authed_get_all_pages(
                        "workflow_run_jobs", self.URL, raise_on_server_error=True, **kwargs
                    )
                )
            except tap_github.BadGatewayError:
                pages = None
        return pages, urls

    def test_large_page_shrinks_after_three_502s(self, *_):
        pages, urls = self.fetch(200, shrink_on_bad_gateway=True)

        self.assertEqual(len(pages), 1)
        self.assertEqual(["per_page=100" in url for url in urls], [True] * 3 + [False])

    def test_small_page_gets_the_full_retries_then_raises(self, *_):
        pages, urls = self.fetch(502, shrink_on_bad_gateway=True)

        self.assertIsNone(pages)
        self.assertEqual(len(urls), 3 + 10)

    def test_other_streams_keep_ten_tries(self, *_):
        pages, urls = self.fetch(200)

        self.assertIsNone(pages)
        self.assertEqual(len(urls), 10)


if __name__ == "__main__":
    unittest.main()
