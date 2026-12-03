import unittest
from unittest import mock

import tap_github

REPOS = ["acme/a", "acme/b", "acme/c"]
CATALOG = {
    "streams": [
        {"tap_stream_id": "teams", "schema": {}, "metadata": [], "key_properties": ["id"]},
        {"tap_stream_id": "commits", "schema": {}, "metadata": [], "key_properties": ["sha"]},
    ]
}


def run_sync(state, resume=True):
    calls = []
    states = []

    def fake_sync(stream_id):
        def sync(schema, repo, state, mdata, start_date):
            calls.append((stream_id, repo))
            return state

        return sync

    config = {
        "access_token": "token",
        "is_jwt_token": False,
        "start_date": "2024-01-01T00:00:00Z",
        "repositories": [{"repository": repo} for repo in REPOS],
    }
    if resume:
        config["resume_from_last_repository"] = True

    with mock.patch.dict(
        tap_github.SYNC_FUNCTIONS,
        {"teams": fake_sync("teams"), "commits": fake_sync("commits")},
        clear=True,
    ), mock.patch.object(
        tap_github, "get_selected_streams", return_value=["teams", "commits"]
    ), mock.patch.object(tap_github, "validate_dependencies"), mock.patch.object(
        tap_github, "extract_repos_from_config", return_value=list(REPOS)
    ), mock.patch.object(tap_github.singer, "write_schema"), mock.patch.object(
        tap_github.singer, "write_state", side_effect=lambda s: states.append(dict(s))
    ):
        final_state = tap_github.do_sync(config, state, CATALOG)
    return calls, states, final_state


def bookmarked_state(**extra):
    return {"bookmarks": {"acme/a": {"commits": {"since": "2024-06-01T00:00:00Z"}}}, **extra}


class TestResumeFromLastRepository(unittest.TestCase):
    def test_fresh_run_syncs_every_repository_and_run_once_streams(self):
        calls, _, final_state = run_sync({})

        self.assertEqual(
            calls,
            [("teams", "acme/a"), ("commits", "acme/a"), ("commits", "acme/b"), ("commits", "acme/c")],
        )
        self.assertNotIn(tap_github.LAST_SYNCED_REPOSITORY_KEY, final_state)

    def test_resume_skips_finished_repositories_and_run_once_streams(self):
        calls, _, _ = run_sync(bookmarked_state(last_synced_repository="acme/a"))

        self.assertEqual(calls, [("commits", "acme/b"), ("commits", "acme/c")])

    def test_each_finished_repository_is_recorded_then_cleared(self):
        _, states, final_state = run_sync({})

        recorded = [s.get(tap_github.LAST_SYNCED_REPOSITORY_KEY) for s in states]
        self.assertIn("acme/a", recorded)
        self.assertIn("acme/b", recorded)
        self.assertIsNone(recorded[-1])
        self.assertNotIn(tap_github.LAST_SYNCED_REPOSITORY_KEY, final_state)

    def test_without_the_flag_a_run_starts_from_the_first_repository(self):
        calls, _, final_state = run_sync(
            bookmarked_state(last_synced_repository="acme/a"), resume=False
        )

        self.assertEqual(calls[0], ("teams", "acme/a"))
        self.assertEqual(len(calls), 4)
        self.assertNotIn(tap_github.LAST_SYNCED_REPOSITORY_KEY, final_state)

    def test_unknown_last_repository_starts_from_the_first_repository(self):
        calls, _, _ = run_sync(bookmarked_state(last_synced_repository="acme/gone"))

        self.assertEqual(calls[0], ("teams", "acme/a"))
        self.assertEqual(len(calls), 4)

    def test_resume_after_the_last_repository_syncs_nothing(self):
        calls, _, final_state = run_sync(bookmarked_state(last_synced_repository="acme/c"))

        self.assertEqual(calls, [])
        self.assertNotIn(tap_github.LAST_SYNCED_REPOSITORY_KEY, final_state)


if __name__ == "__main__":
    unittest.main()
