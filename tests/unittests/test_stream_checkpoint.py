import copy
import unittest
from unittest import mock

import singer

import tap_github

REPOS = ["acme/a", "acme/b"]
STREAMS = ["commits", "pull_requests"]
CATALOG = {
    "streams": [
        {"tap_stream_id": stream, "schema": {}, "metadata": [], "key_properties": ["id"]}
        for stream in STREAMS
    ]
}
SINCE = "2024-06-01T00:00:00Z"


class Killed(Exception):
    pass


def run_sync(state, durations=None, kill_on=None):
    clock = [0]
    calls = []
    states = []

    def fake_sync(stream_id):
        def sync(schema, repo, state, mdata, start_date):
            if (stream_id, repo) == kill_on:
                raise Killed()
            since = tap_github.get_bookmark(state, repo, stream_id, "since", start_date)
            calls.append((stream_id, repo, since))
            clock[0] += (durations or {}).get((stream_id, repo), 0)
            singer.write_bookmark(state, repo, stream_id, {"since": SINCE})
            return state

        return sync

    config = {
        "access_token": "token",
        "is_jwt_token": False,
        "start_date": "2024-01-01T00:00:00Z",
        "repositories": [{"repository": repo} for repo in REPOS],
    }
    with mock.patch.dict(
        tap_github.SYNC_FUNCTIONS, {s: fake_sync(s) for s in STREAMS}, clear=True
    ), mock.patch.dict(tap_github.SUB_STREAMS, {}, clear=True), mock.patch.object(
        tap_github, "get_selected_streams", return_value=STREAMS
    ), mock.patch.object(tap_github, "validate_dependencies"), mock.patch.object(
        tap_github, "extract_repos_from_config", return_value=list(REPOS)
    ), mock.patch.object(tap_github.singer, "write_schema"), mock.patch.object(
        tap_github.singer, "write_state", side_effect=lambda s: states.append(copy.deepcopy(s))
    ), mock.patch.object(tap_github.time, "monotonic", side_effect=lambda: clock[0]):
        try:
            tap_github.do_sync(config, state, CATALOG)
        except Killed:
            pass
    return calls, states


class TestStreamCheckpoint(unittest.TestCase):
    def test_slow_stream_is_saved_before_the_next_stream(self):
        _, states = run_sync(
            {},
            durations={("commits", "acme/a"): tap_github.STREAM_CHECKPOINT_SECONDS},
            kill_on=("pull_requests", "acme/a"),
        )

        self.assertEqual(states[-1]["bookmarks"], {"acme/a": {"commits": {"since": SINCE}}})
        self.assertNotIn(tap_github.LAST_SYNCED_REPOSITORY_KEY, states[-1])

    def test_restart_uses_the_checkpointed_bookmark(self):
        _, states = run_sync(
            {},
            durations={("commits", "acme/a"): tap_github.STREAM_CHECKPOINT_SECONDS},
            kill_on=("pull_requests", "acme/a"),
        )
        calls, _ = run_sync(states[-1])

        self.assertEqual(calls[0], ("commits", "acme/a", SINCE))
        self.assertEqual(calls[1], ("pull_requests", "acme/a", "2024-01-01T00:00:00Z"))

    def test_fast_streams_only_emit_state_per_repository(self):
        _, fast_states = run_sync({})
        _, slow_states = run_sync(
            {}, durations={("commits", "acme/a"): tap_github.STREAM_CHECKPOINT_SECONDS}
        )

        self.assertEqual(len(fast_states), len(REPOS) + 2)
        self.assertEqual(len(slow_states), len(fast_states) + 1)


class TestDeploymentsPageSize(unittest.TestCase):
    def test_deployments_request_the_maximum_page_size(self):
        with mock.patch.object(
            tap_github, "authed_get_all_pages", return_value=[]
        ) as get_pages:
            tap_github.get_all_deployments({}, "acme/a", {}, [], None)

        self.assertTrue(get_pages.call_args[0][1].endswith("/repos/acme/a/deployments?per_page=100"))


if __name__ == "__main__":
    unittest.main()
