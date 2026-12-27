import unittest
from unittest import mock

import tap_github

REPO = "org/repo"
SINCE = "2026-06-01T00:00:00Z"
START_DATE = "2026-05-01T00:00:00Z"


class MockResponse:
    status_code = 200

    def __init__(self, payload, more=False):
        self._payload = payload
        self.links = {"next": {"url": "https://api.github.com/next"}} if more else {}

    def json(self):
        return self._payload


def release(id, created, published=None, updated=None):
    return {
        "id": id,
        "created_at": created,
        "published_at": published or created,
        "updated_at": updated or published or created,
    }


OLD = "2023-01-01T00:00:00Z"


class TestReleasesBookmark(unittest.TestCase):
    def sync(self, responses, bookmarked=True):
        state = {"bookmarks": {REPO: {"releases": {"since": SINCE}}}} if bookmarked else {}
        with mock.patch("tap_github.authed_get", side_effect=responses) as get, mock.patch(
            "tap_github.write_record"
        ) as write:
            state = tap_github.get_all_releases({}, REPO, state, [], START_DATE)
        since = tap_github.get_bookmark(state, REPO, "releases", "since", None)
        return [call.args[1]["id"] for call in write.call_args_list], get.call_count, since

    def test_first_sync_reads_every_release_before_the_start_date(self):
        ids, _, since = self.sync(
            [MockResponse([release(2, "2026-05-20T00:00:00Z")], more=True), MockResponse([release(1, OLD)])],
            bookmarked=False,
        )

        self.assertEqual(ids, [2, 1])
        self.assertGreater(since, SINCE)

    def test_only_new_published_or_edited_releases_are_written(self):
        ids, _, since = self.sync(
            [
                MockResponse(
                    [
                        release("unchanged", "2026-05-01T00:00:00Z"),
                        release("new", "2026-06-02T00:00:00Z"),
                        release("draft published late", "2026-04-01T00:00:00Z", "2026-06-03T00:00:00Z"),
                        release("edited", OLD, OLD, "2026-06-04T00:00:00Z"),
                    ]
                )
            ]
        )

        self.assertEqual(ids, ["new", "draft published late", "edited"])
        self.assertGreater(since, SINCE)

    def test_stops_after_a_page_past_the_edit_window(self):
        ids, calls, _ = self.sync(
            [
                MockResponse([release(3, "2026-06-02T00:00:00Z")], more=True),
                MockResponse([release(2, OLD)], more=True),
                AssertionError("read too far"),
            ]
        )

        self.assertEqual((ids, calls), ([3], 2))

    def test_keeps_reading_inside_the_edit_window(self):
        ids, calls, _ = self.sync(
            [
                MockResponse([release(3, "2026-03-01T00:00:00Z")], more=True),
                MockResponse([release(2, OLD, OLD, "2026-06-02T00:00:00Z")]),
            ]
        )

        self.assertEqual((ids, calls), ([2], 2))

    def test_releases_without_updated_at_are_always_written(self):
        item = release(1, "2026-05-01T00:00:00Z")
        del item["updated_at"]

        self.assertEqual(self.sync([MockResponse([item])])[0], [1])

    def test_every_page_is_read_when_any_release_lacks_updated_at(self):
        unknown = release(2, OLD)
        del unknown["updated_at"]
        ids, calls, _ = self.sync(
            [
                MockResponse([release(3, OLD), unknown], more=True),
                MockResponse([{**unknown, "id": 1}]),
            ]
        )

        self.assertEqual((ids, calls), ([2, 1], 2))

    def test_exhausted_502_keeps_the_bookmark(self):
        ids, _, since = self.sync(
            [
                MockResponse([release(1, "2026-06-02T00:00:00Z")], more=True),
                tap_github.BadGatewayError("502"),
            ]
        )

        self.assertEqual((ids, since), ([1], SINCE))


if __name__ == "__main__":
    unittest.main()
