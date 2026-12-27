import re
import unittest
from unittest import mock

import requests

import tap_github

REPO = "org/repo"
SHAS = ["{:040x}".format(i) for i in range(60)]


class Response:
    def __init__(self, status_code, body=None):
        self.status_code = status_code
        self._body = body

    def json(self):
        if self._body is None:
            raise ValueError("no json")
        return self._body


def commit_node(sha):
    number = int(sha, 16)
    return {
        "additions": number,
        "deletions": 1,
        "associatedPullRequests": {"nodes": [{"fullDatabaseId": str(5000000000 + number)}]},
    }


class FakeGraphql:
    def __init__(self, reply=None):
        self.reply = reply
        self.sizes = []

    def __call__(self, method, url, json, timeout):
        shas = re.findall(r'oid: "(\w+)"', json["query"])
        self.sizes.append(len(shas))
        response = self.reply(shas) if self.reply else None
        if isinstance(response, Exception):
            raise response
        return response or Response(
            200, {"data": {"repository": {f"c{i}": commit_node(s) for i, s in enumerate(shas)}}}
        )


class TestCommitLookups(unittest.TestCase):
    def lookup(self, reply=None, shas=SHAS):
        github = FakeGraphql(reply)
        with mock.patch.object(tap_github.session, "request", side_effect=github), mock.patch(
            "tap_github.get_request_timeout", return_value=300
        ), mock.patch("tap_github.refresh_token_if_expired"):
            lookups, batch_size = tap_github.get_commit_lookups(
                REPO, shas, tap_github.COMMIT_LOOKUP_BATCH_SIZE
            )
        return lookups, batch_size, github.sizes

    def test_commits_are_looked_up_in_batches(self):
        lookups, batch_size, sizes = self.lookup()

        self.assertEqual(sizes, [25, 25, 10])
        self.assertEqual(batch_size, 25)
        self.assertEqual(set(lookups), set(SHAS))
        self.assertEqual(
            lookups[SHAS[3]],
            {
                "stats": {"additions": 3, "deletions": 1, "total": 4},
                "pull_request_ids": [5000000003],
            },
        )

    def test_server_errors_shrink_the_batch_without_losing_commits(self):
        failures = [Response(502), requests.Timeout(), Response(200)]
        for failure in failures:
            with self.subTest(failure=failure):
                lookups, batch_size, sizes = self.lookup(
                    lambda shas: failure if len(shas) > 12 else None
                )

                self.assertEqual(set(lookups), set(SHAS))
                self.assertEqual(batch_size, 12)
                self.assertEqual(sizes, [25, 12, 12, 12, 12, 12])

    def test_smallest_batch_that_still_fails_is_left_for_rest(self):
        lookups, batch_size, _ = self.lookup(
            lambda shas: Response(502) if SHAS[0] in shas else None
        )

        self.assertEqual(set(SHAS) - set(lookups), set(SHAS[:5]))
        self.assertEqual(batch_size, tap_github.MIN_COMMIT_LOOKUP_BATCH_SIZE)

    def test_refused_queries_switch_the_repository_to_rest(self):
        refusals = [
            Response(401),
            Response(403),
            Response(404),
            Response(200, {"data": None, "errors": [{"type": "RATE_LIMITED", "message": "x"}]}),
            Response(200, {"errors": [{"message": "x", "extensions": {"code": "undefinedField"}}]}),
        ]
        for refusal in refusals:
            with self.subTest(refusal=refusal):
                lookups, batch_size, sizes = self.lookup(lambda shas: refusal)

                self.assertEqual((lookups, batch_size, sizes), ({}, 0, [25]))

    def test_partial_commits_are_left_for_rest(self):
        nodes = {
            "c0": None,
            "c1": {**commit_node(SHAS[1]), "associatedPullRequests": None},
            "c2": {**commit_node(SHAS[2]), "additions": None},
            "c3": commit_node(SHAS[3]),
        }
        lookups, _, _ = self.lookup(
            lambda shas: Response(200, {"data": {"repository": nodes}, "errors": [{"message": "x"}]}),
            SHAS[:4],
        )

        self.assertEqual(set(lookups), {SHAS[3]})

    def test_enterprise_server_url(self):
        self.assertEqual(tap_github.graphql_url(), "https://api.github.com/graphql")
        with mock.patch.object(tap_github, "api_base_url", "https://ghe.example/api/v3"):
            self.assertEqual(tap_github.graphql_url(), "https://ghe.example/api/graphql")


class TestCommitsUseLookups(unittest.TestCase):
    def test_rest_is_only_used_for_commits_the_lookup_missed(self):
        sources = []

        def get(source, url, headers={}, **kwargs):
            sources.append(source)
            response = mock.Mock(links={}, status_code=200)
            response.json.return_value = {
                "repo_info": {"default_branch": "main"},
                "commits": [{"sha": "found"}, {"sha": "missed"}],
                "commit_pulls": [{"id": 2}],
                "commit_details": {"stats": {"additions": 2, "deletions": 2, "total": 4}},
            }[source]
            return response

        found = {"stats": {"additions": 1, "deletions": 0, "total": 1}, "pull_request_ids": [1]}
        with mock.patch("tap_github.authed_get", side_effect=get), mock.patch(
            "tap_github.get_commit_lookups", return_value=({"found": found}, 25)
        ), mock.patch("tap_github.write_record") as write:
            tap_github.get_all_commits({}, REPO, {}, [], None)

        self.assertEqual(sources, ["repo_info", "commits", "commit_pulls", "commit_details"])
        records = [call.args[1] for call in write.call_args_list]
        self.assertEqual([r["pull_request_ids"] for r in records], [[1], [2]])
        self.assertEqual([r["stats"]["total"] for r in records], [1, 4])


if __name__ == "__main__":
    unittest.main()
