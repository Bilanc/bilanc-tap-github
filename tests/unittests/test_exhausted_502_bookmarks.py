import copy
import unittest
from unittest import mock

import tap_github

REPO = "org/repo"
START_DATE = "2026-01-01T00:00:00Z"
OLD = "2026-02-01T00:00:00Z"
UPDATED = "2026-03-01T00:00:00Z"
NEXT = {"next": {"url": "https://api.github.com/page2"}}


class MockResponse:
    status_code = 200

    def __init__(self, payload, links=None):
        self._payload = payload
        self.links = links or {}

    def json(self):
        return copy.deepcopy(self._payload)


def bad_gateway():
    return tap_github.BadGatewayError("502 Bad Gateway")


def old_state(*streams):
    return {"bookmarks": {REPO: {stream: {"since": OLD} for stream in streams}}}


@mock.patch("tap_github.write_record")
@mock.patch("tap_github.authed_get")
class TestExhausted502KeepsBookmark(unittest.TestCase):
    CASES = [
        ("pull_requests", tap_github.get_all_pull_requests, {"pull_requests": {}}, {"pull_requests": []}),
        ("issues", tap_github.get_all_issues, {}, []),
        ("comments", tap_github.get_all_comments, {}, []),
    ]

    def page(self, links=None):
        return MockResponse(
            [{"id": 1, "number": 1, "state": "open", "updated_at": UPDATED}], links
        )

    def test_partial_sync_keeps_the_previous_bookmark(self, mocked_get, mocked_write):
        for stream, sync, schema, mdata in self.CASES:
            with self.subTest(stream=stream):
                mocked_write.reset_mock()
                mocked_get.side_effect = [self.page(NEXT), bad_gateway()]
                state = sync(schema, REPO, old_state(stream), mdata, START_DATE)

                self.assertEqual(mocked_write.call_count, 1)
                self.assertEqual(state, old_state(stream))

    def test_partial_first_sync_leaves_no_bookmark(self, mocked_get, mocked_write):
        for stream, sync, schema, mdata in self.CASES:
            with self.subTest(stream=stream):
                mocked_get.side_effect = [self.page(NEXT), bad_gateway()]
                state = sync(schema, REPO, {}, mdata, START_DATE)

                self.assertEqual(
                    tap_github.get_bookmark(state, REPO, stream, "since", START_DATE), START_DATE
                )

    def test_complete_sync_advances_the_bookmark(self, mocked_get, mocked_write):
        for stream, sync, schema, mdata in self.CASES:
            with self.subTest(stream=stream):
                mocked_get.side_effect = [self.page()]
                state = sync(schema, REPO, old_state(stream), mdata, START_DATE)

                self.assertGreater(state["bookmarks"][REPO][stream]["since"], UPDATED)

    def test_other_server_errors_still_propagate(self, mocked_get, mocked_write):
        for stream, sync, schema, mdata in self.CASES:
            with self.subTest(stream=stream):
                mocked_get.side_effect = tap_github.RetriableServerError("500")
                with self.assertRaises(tap_github.RetriableServerError):
                    sync(schema, REPO, {}, mdata, START_DATE)


@mock.patch("tap_github.write_record")
@mock.patch("tap_github.authed_get")
class TestWorkflowRunsExhausted502(unittest.TestCase):
    SCHEMAS = {"workflows": {"type": "object"}, "workflow_runs": {"type": "object"}}
    MDATA = {"workflows": [], "workflow_runs": []}

    def test_failed_workflow_keeps_bookmark_and_others_still_sync(self, mocked_get, mocked_write):
        def get(source, url, headers={}, **kwargs):
            if source == "workflows":
                return MockResponse({"workflows": [{"id": 1}, {"id": 2}]})
            if source == "workflow_run_details":
                return MockResponse({})
            if "/workflows/1/" in url:
                raise bad_gateway()
            return MockResponse({"workflow_runs": [{"id": 20, "updated_at": UPDATED, "url": "u"}]})

        mocked_get.side_effect = get
        state = tap_github.get_all_workflows(
            self.SCHEMAS, REPO, old_state("workflow_runs"), self.MDATA, START_DATE
        )

        written = [call.args[0] for call in mocked_write.call_args_list]
        self.assertEqual(written, ["workflows", "workflow_runs", "workflows"])
        self.assertEqual(state, old_state("workflow_runs"))

    def test_failed_workflow_list_keeps_bookmark(self, mocked_get, mocked_write):
        mocked_get.side_effect = [
            MockResponse({"workflows": [{"id": 1}]}, NEXT),
            MockResponse({"workflow_runs": []}),
            bad_gateway(),
        ]
        state = tap_github.get_all_workflows(
            self.SCHEMAS, REPO, old_state("workflow_runs"), self.MDATA, START_DATE
        )

        self.assertEqual(state, old_state("workflow_runs"))


if __name__ == "__main__":
    unittest.main()
