import os
import base64
import binascii
import urllib.parse
import json
import collections
import functools
import itertools
import time
import requests
import backoff
import singer
import jwt
import math
import argparse
from typing import Any, Dict, Iterable, List, Optional, Tuple
from datetime import datetime, timedelta
from email.utils import parsedate_to_datetime
import pytz
from singer import bookmarks, metrics, metadata
from simplejson import JSONDecodeError

from tap_github.nango import (
    NANGO_EXPIRY_MARGIN,
    parse_nango_expires_at,
    refresh_nango_token,
)


def add_insert_timestamp(record):
    """Add current timestamp to record as inserted_at field"""
    record["inserted_at"] = singer.utils.strftime(singer.utils.now())
    return record


def strip_null_chars(value):
    """Recursively remove NUL characters from strings in a record.

    Postgres cannot store \\u0000 in text or jsonb columns, and GitHub can return
    them inside diff patches (e.g. commit/PR file contents), which fails the
    target's whole COPY batch with UntranslatableCharacter.
    """
    if isinstance(value, str):
        return value.replace("\x00", "") if "\x00" in value else value
    if isinstance(value, dict):
        return {key: strip_null_chars(val) for key, val in value.items()}
    if isinstance(value, list):
        return [strip_null_chars(item) for item in value]
    return value


def write_record(stream_name, record, **kwargs):
    """singer.write_record with NUL characters stripped from the record."""
    singer.write_record(stream_name, strip_null_chars(record), **kwargs)


session = requests.Session()
logger = singer.get_logger()

# Cache of commit stats fetched during pr_commits processing, keyed by (repo_path, sha)
_commit_stats_cache: Dict[Tuple[str, str], Optional[dict]] = {}

# set default timeout of 300 seconds
REQUEST_TIMEOUT = 300
MAX_THROTTLE_ATTEMPTS = 5
LARGE_PAGE_SIZE = 100
SMALL_PAGE_SIZE = 25
LARGE_PAGE_BAD_GATEWAY_TRIES = 3
MAX_CHILD_RETRY_RUNS = 10
COMMIT_LOOKUP_BATCH_SIZE = 25
MIN_COMMIT_LOOKUP_BATCH_SIZE = 5
MAX_LISTED_WORKFLOW_RUNS = 40000
WORKFLOW_RUNS_LOOKBACK = timedelta(days=3)
MAX_WORKFLOW_RUN_AGE = timedelta(days=35)
WORKFLOW_RUNS_HEADERS = {"Accept": "application/vnd.github.v3.json"}
PULL_REQUESTS_RETRY_KEY = "pull_requests_retry"
WORKFLOW_RUN_JOBS_RETRY_KEY = "workflow_run_jobs_retry"
UNFINISHED_WORKFLOW_RUNS_KEY = "workflow_runs_unfinished"

REQUIRED_CONFIG_KEYS = ["start_date"]

# Base URL for the GitHub REST API. Defaults to GitHub cloud; for self-hosted
# GitHub Enterprise Server the API lives at `{base_url}/api/v3`. Overridden in
# main() and read by every request builder below.
api_base_url = "https://api.github.com"

KEY_PROPERTIES = {
    "commits": ["sha"],
    "comments": ["id"],
    "issues": ["id"],
    "assignees": ["id"],
    "collaborators": ["id"],
    "pull_requests": ["id"],
    "pull_request_details": ["id"],
    "pull_request_files": ["id"],
    "stargazers": ["user_id"],
    "releases": ["id"],
    "reviews": ["id"],
    "review_comments": ["id"],
    "pr_commits": ["id"],
    "events": ["id"],
    "issue_events": ["id"],
    "issue_labels": ["id"],
    "issue_milestones": ["id"],
    "commit_comments": ["id"],
    "organizations": ["id"],
    "organization_members": ["id"],
    "organization_outside_collaborators": ["id"],
    "projects": ["id"],
    "project_columns": ["id"],
    "project_cards": ["id"],
    "repos": ["id"],
    "teams": ["id"],
    "team_members": ["id", "team_slug"],
    "team_memberships": ["url"],
    "deployments": ["id"],
    "workflows": ["id"],
    "workflow_runs": ["id"],
    "workflow_run_jobs": ["id"],
    "artifacts": ["id"],
    # Copilot metrics are day-based and emitted per-user per-day.
    # Prevent organization and enterprise collisions by namespacing the scope.
    "copilot_user_metrics_1_day": ["copilot_scope", "day", "user_id"],
}

VISITED_ORGS_IDS = set()
COPILOT_USER_METRICS_STREAM = "copilot_user_metrics_1_day"
# GitHub only serves Copilot daily reports for days within the last year.
COPILOT_REPORT_MAX_AGE_DAYS = 364
# Error message GitHub returns when `day` is outside that window.
COPILOT_INVALID_DAY_MESSAGE = "invalid day parameter"


class GithubException(Exception):
    pass


class BadCredentialsException(GithubException):
    pass


class AuthException(GithubException):
    pass


class NotFoundException(GithubException):
    pass


class BadRequestException(GithubException):
    pass


class InternalServerError(GithubException):
    pass


class UnprocessableError(GithubException):
    pass


class NotModifiedError(GithubException):
    pass


class MovedPermanentlyError(GithubException):
    pass


class ConflictError(GithubException):
    pass


class APIRateLimitExceededError(GithubException):
    pass


class RetriableServerError(GithubException):
    pass


class SecondaryRateLimitError(RetriableServerError):
    pass


class BadGatewayError(RetriableServerError):
    pass


ERROR_CODE_EXCEPTION_MAPPING = {
    301: {
        "raise_exception": MovedPermanentlyError,
        "message": "The resource you are looking for is moved to another URL.",
    },
    304: {
        "raise_exception": NotModifiedError,
        "message": "The requested resource has not been modified since the last time you accessed it.",
    },
    400: {
        "raise_exception": BadRequestException,
        "message": "The request is missing or has a bad parameter.",
    },
    401: {
        "raise_exception": BadCredentialsException,
        "message": "Invalid authorization credentials.",
    },
    403: {
        "raise_exception": AuthException,
        "message": "User doesn't have permission to access the resource.",
    },
    404: {
        "raise_exception": NotFoundException,
        "message": "The resource you have specified cannot be found. Alternatively the access_token is not valid for the resource",
    },
    409: {
        "raise_exception": ConflictError,
        "message": "The request could not be completed due to a conflict with the current state of the server.",
    },
    422: {
        "raise_exception": UnprocessableError,
        "message": "The request was not able to process right now.",
    },
    500: {
        "raise_exception": InternalServerError,
        "message": "An error has occurred at Github's end.",
    },
    502: {"raise_exception": RetriableServerError, "message": "Server Error"},
}


def translate_state(state, catalog, repositories):
    """
    This tap used to only support a single repository, in which case the
    state took the shape of:
    {
      "bookmarks": {
        "commits": {
          "since": "2018-11-14T13:21:20.700360Z"
        }
      }
    }
    The tap now supports multiple repos, so this function should be called
    at the beginning of each run to ensure the state is translate to the
    new format:
    {
      "bookmarks": {
        "singer-io/tap-adwords": {
          "commits": {
            "since": "2018-11-14T13:21:20.700360Z"
          }
        }
        "singer-io/tap-salesforce": {
          "commits": {
            "since": "2018-11-14T13:21:20.700360Z"
          }
        }
      }
    }
    """
    nested_dict = lambda: collections.defaultdict(nested_dict)
    new_state = nested_dict()

    for stream in catalog["streams"]:
        stream_name = stream["tap_stream_id"]
        for repo in repositories:
            if bookmarks.get_bookmark(state, repo, stream_name):
                return state
            if bookmarks.get_bookmark(state, stream_name, "since"):
                new_state["bookmarks"][repo][stream_name]["since"] = (
                    bookmarks.get_bookmark(state, stream_name, "since")
                )

    return new_state


def get_bookmark(state, repo, stream_name, bookmark_key, start_date):
    repo_stream_dict = bookmarks.get_bookmark(state, repo, stream_name)
    if repo_stream_dict:
        return repo_stream_dict.get(bookmark_key)
    if start_date:
        return start_date
    return None


GITHUB_TIMEOUT_MESSAGE = "The request is taking too long to process"
GITHUB_TOO_MANY_FILES_MESSAGE = "too many files changed"
GITHUB_DIFF_TOO_SLOW_MESSAGE = "diff is taking too long to generate"


def is_diff_not_available(details):
    """True when a 422 body says GitHub could not produce the PR's diff."""
    if not isinstance(details, dict):
        return False
    errors = details.get("errors")
    if not isinstance(errors, list):
        return False
    return any(
        isinstance(error, dict)
        and error.get("field") == "diff"
        and error.get("code") == "not_available"
        for error in errors
    )


def raise_for_error(resp, source, remaining):
    error_code = resp.status_code
    try:
        response_json = resp.json()
    except JSONDecodeError:
        response_json = {}

    if (
        error_code == 409
        and response_json
        and response_json.get("message") == "Git Repository is empty."
    ):
        logger.info(response_json.get("message"))
        return None

    if error_code == 404:
        details = ERROR_CODE_EXCEPTION_MAPPING.get(error_code).get("message")
        if source == "teams":
            details += " or it is a personal account repository"

        # For Copilot metrics 404 responses, use GitHub's message if present
        # (otherwise fall back to the default mapped 404 message).
        if source == COPILOT_USER_METRICS_STREAM:
            custom_message = (
                response_json.get("message") if isinstance(response_json, dict) else None
            )
            if custom_message:
                details = custom_message
        message = "HTTP-error-code: 404, {}. Please refer '{}' for more details.".format(
            details, response_json.get("documentation_url")
        )
        # The workflow run timing/usage endpoint 404s routinely on GHES (usage
        # data isn't always available), and it's called once per run, so logging
        # at info floods the logs. Keep it at debug; other 404s stay at info.
        if source == "workflow_run_details":
            logger.debug(message)
        else:
            logger.info(message)
        # don't raise a NotFoundException
        return None

    if error_code == 422:
        details = response_json if response_json else resp.text
        logger.warning(
            "HTTP-error-code: 422 on %s. Response: %s", source, details
        )
        # The single-commit endpoint can return 422 on commits with very large
        # diffs (notably on GitHub Enterprise) when paginating the files array.
        # Treat it as non-fatal for commit_details so the sync keeps going
        # instead of crashing on one oversized commit.
        if source == "commit_details":
            return None
        # Get-a-pull-request computes the PR's diff stats and refuses with
        # "too many files changed" on oversized PRs. The list record for that PR
        # is already written, so drop only its pull_request_details row.
        if (
            source == "pull_request_details"
            and GITHUB_TOO_MANY_FILES_MESSAGE in str(details)
        ):
            return None
        # List-pull-request-files refuses on PRs whose diff GitHub cannot
        # compute ("this diff is taking too long to generate", "there was a
        # problem generating this diff", ...), all flagged diff/not_available.
        # Drop only that PR's pull_request_files rows instead of failing the
        # whole sync.
        if source == "pull_request_files" and (
            GITHUB_DIFF_TOO_SLOW_MESSAGE in str(details)
            or is_diff_not_available(details)
        ):
            return None
        # GitHub also answers 422 when the query itself times out server-side
        # (e.g. list-commits with `since` on a repo whose default branch has no
        # recent commits, so the whole history is scanned). That is transient,
        # so hand it to authed_get's backoff like a 5xx instead of failing.
        if GITHUB_TIMEOUT_MESSAGE in str(details):
            raise RetriableServerError(
                "HTTP-error-code: {}, {}".format(error_code, details)
            )

    if error_code == 403:
        if remaining == 0:
            raise APIRateLimitExceededError(
                "API rate limit exceeded. Please wait and try again later."
            )
        # don't raise a AuthException for 403 errors that are not rate limit related
        return None

    if error_code == 502:
        raise BadGatewayError(resp.text)

    if 500 <= error_code < 600:
        raise RetriableServerError(resp.text)

    message = "HTTP-error-code: {}, {}".format(
        error_code,
        (
            ERROR_CODE_EXCEPTION_MAPPING.get(error_code, {}).get(
                "message", "Unknown Error"
            )
            if response_json == {}
            else response_json
        ),
    )

    exc = ERROR_CODE_EXCEPTION_MAPPING.get(error_code, {}).get(
        "raise_exception", GithubException
    )
    raise exc(message) from None


def calculate_seconds(epoch):
    current = time.time()
    if epoch < current:
        return 1
    return math.ceil(epoch - current)


def get_reset_time_and_remaining_calls(
    response, message="Reset time will be reached in {} seconds. Remaining {} calls"
):
    try:
        reset_time = int(response.headers["X-RateLimit-Reset"])
        remaining = int(response.headers["X-RateLimit-Remaining"])
        seconds_to_sleep = calculate_seconds(reset_time)
        logger.info(message.format(seconds_to_sleep, remaining))
    except:
        # Rate-limit headers are absent on some responses (notably GHES 404s).
        # This is expected and handled by returning None; log at debug to avoid
        # noisy, misleading tracebacks.
        logger.debug("Rate-limit headers unavailable: %s", response.headers)
        return None, None
    return reset_time, remaining


def rate_throttling(response):
    reset_time, remaining = get_reset_time_and_remaining_calls(response)
    if remaining == 0:
        seconds_to_sleep = calculate_seconds(reset_time)
        logger.info(
            "API rate limit was consumed. Tap will retry the data collection after %s seconds.",
            seconds_to_sleep,
        )
        time.sleep(seconds_to_sleep)


def get_throttle_delay(response, attempt):
    delay = min(60 * 2 ** attempt, 600)
    retry_after = response.headers.get("Retry-After")
    if retry_after is not None:
        try:
            retry_after_seconds = float(retry_after)
        except (ValueError, TypeError):
            try:
                retry_at = parsedate_to_datetime(retry_after)
                if retry_at.tzinfo is None:
                    retry_at = retry_at.replace(tzinfo=pytz.UTC)
                retry_after_seconds = retry_at.timestamp() - time.time()
            except (ValueError, TypeError, OverflowError):
                retry_after_seconds = 0
        if math.isfinite(retry_after_seconds):
            delay = max(delay, math.ceil(retry_after_seconds))
    if response.headers.get("X-RateLimit-Remaining") == "0":
        try:
            reset_time = int(response.headers["X-RateLimit-Reset"])
            delay = max(delay, calculate_seconds(reset_time))
        except (KeyError, ValueError, TypeError):
            pass
    return delay


access_token_expires_at = None
refresh_token_expires_at = None
config_path = None
organization = None
enterprise_slug = None
is_nango_token = False
nango_provider_config_key = "github-app-oauth"
nango_token_type = "app"
# GitHub App installation-token refresh context. Installation tokens expire
# after ~1h, so we hold the credentials needed to re-mint one mid-sync.
is_app_token = False
app_config = None
app_installation_id = None


def refresh_token_if_expired():
    global access_token_expires_at
    stale_access_token = (
        access_token_expires_at
        and access_token_expires_at < datetime.now(pytz.UTC).isoformat()
    )
    stale_refresh_token = (
        refresh_token_expires_at
        and refresh_token_expires_at < datetime.now(pytz.UTC).isoformat()
    )

    if stale_access_token or stale_refresh_token:
        if is_app_token:
            # GitHub App installation tokens cannot be "refreshed"; they are
            # re-minted from the app's private key for the same installation.
            logger.info("GitHub App installation token is stale, re-minting...")
            token, expires_at = get_installation_token(app_config, app_installation_id)
            access_token_expires_at = _installation_token_expiry(expires_at)
            session.headers["authorization"] = "token " + token
            logger.info(
                "Re-minted installation token, expires at %s", access_token_expires_at
            )
            return

        # Pull config
        with open(config_path, "r") as f:
            config = json.load(f)

        if is_nango_token:
            logger.info("Nango access token is stale, refreshing...")
            config, access_token_expires_at = refresh_nango_token(
                config, nango_provider_config_key, nango_token_type
            )
            # set to 20 minutes before actual expiry to avoid Nango frontend edge case, refreshing token automatically within 15 minutes of expiring
            access_token_expires_at = (
                parse_nango_expires_at(access_token_expires_at)
                - NANGO_EXPIRY_MARGIN
            ).strftime("%Y-%m-%dT%H:%M:%SZ")
            logger.info(
                f"Refreshed Nango access token, expires at {access_token_expires_at}"
            )
            session.headers["Authorization"] = "Bearer " + config["access_token"]
        else:
            refresh_oauth_token(config)


def has_json_body(resp):
    try:
        resp.json()
    except ValueError:
        return False
    return True


# pylint: disable=dangerous-default-value
# during 'Timeout' error there is also possibility of 'ConnectionError',
# hence added backoff for 'ConnectionError' too.
def authed_get(source, url, headers={}, max_bad_gateways=10):
    return backoff.on_exception(
        backoff.expo,
        (
            requests.Timeout,
            requests.ConnectionError,
            requests.exceptions.ChunkedEncodingError,
            ConnectionRefusedError,
            ConnectionResetError,
            APIRateLimitExceededError,
            RetriableServerError,
            InternalServerError,
        ),
        max_tries=10,
        factor=2,
        giveup=GiveUpOnBadGateway(max_bad_gateways),
    )(authed_get_once)(source, url, headers)


class GiveUpOnBadGateway:
    def __init__(self, max_tries):
        self.max_tries = max_tries
        self.failures = 0

    def __call__(self, error):
        if isinstance(error, BadGatewayError):
            self.failures += 1
        return self.failures >= self.max_tries


def authed_get_once(source, url, headers):
    with metrics.http_request_timer(source) as timer:
        for attempt in range(MAX_THROTTLE_ATTEMPTS):
            refresh_token_if_expired()
            logger.info("Making request to %s", url)
            resp = session.request(
                method="get", url=url, headers=headers, timeout=get_request_timeout()
            )
            logger.info("Request received status code %s", resp.status_code)
            if resp.status_code != 429 or attempt == MAX_THROTTLE_ATTEMPTS - 1:
                break
            delay = get_throttle_delay(resp, attempt)
            logger.warning(
                "HTTP 429 on %s; retry %s/%s in %s seconds (Retry-After present: %s)",
                source,
                attempt + 1,
                MAX_THROTTLE_ATTEMPTS - 1,
                delay,
                "Retry-After" in resp.headers,
            )
            time.sleep(delay)
        if resp.status_code != 200:
            # Copilot stream handles 204 (no report) and 400 (rejected day) itself
            if source == COPILOT_USER_METRICS_STREAM and resp.status_code in (204, 400):
                timer.tags[metrics.Tag.http_status_code] = resp.status_code
                return resp
            reset_time, remaining = get_reset_time_and_remaining_calls(
                resp,
                message=f"[Request Status {resp.status_code}] Reset time was going to be reached in"
                + " {} seconds.  Remaining {} calls",
            )
            # wait for limit to reset
            if resp.status_code == 403:
                rate_throttling(resp)
            # Copilot stream handles 502 itself (stops instead of retrying)
            if resp.status_code == 502 and source == COPILOT_USER_METRICS_STREAM:
                timer.tags[metrics.Tag.http_status_code] = resp.status_code
                return resp
            # retry
            raise_for_error(resp, source, remaining)
        elif source != COPILOT_USER_METRICS_STREAM and not has_json_body(resp):
            # GitHub's slow path (e.g. list-commits with `since` scanning a whole
            # history) sometimes answers 200 with an empty body instead of the
            # 422 timeout. Treat it like a 5xx so backoff retries it and the
            # callers that skip a repo on RetriableServerError keep working.
            # The Copilot stream parses its own metadata body and skips on failure.
            raise RetriableServerError(
                "HTTP 200 with non-JSON body ({} bytes) from {}".format(
                    len(resp.content or b""), url
                )
            )
        timer.tags[metrics.Tag.http_status_code] = resp.status_code
        if resp.status_code in [404, 409] and source != COPILOT_USER_METRICS_STREAM:
            # return an empty response body since we're not raising a NotFoundException
            resp._content = b"{}"  # pylint: disable=protected-access
        return resp


def smaller_page_url(url):
    parts = urllib.parse.urlsplit(url)
    query = dict(urllib.parse.parse_qsl(parts.query, keep_blank_values=True))
    if query.get("per_page") != str(LARGE_PAGE_SIZE):
        return None
    query["per_page"] = str(SMALL_PAGE_SIZE)
    if "page" in query and "after" not in query:
        query["page"] = str((int(query["page"]) - 1) * (LARGE_PAGE_SIZE // SMALL_PAGE_SIZE) + 1)
    return urllib.parse.urlunsplit(parts._replace(query=urllib.parse.urlencode(query)))


def authed_get_all_pages(
    source, url, headers={}, raise_on_server_error=False, shrink_on_bad_gateway=False
):
    while True:
        smaller_url = smaller_page_url(url) if shrink_on_bad_gateway else None
        try:
            if smaller_url:
                r = authed_get(
                    source, url, headers, max_bad_gateways=LARGE_PAGE_BAD_GATEWAY_TRIES
                )
            else:
                r = authed_get(source, url, headers)
        except BadGatewayError as e:
            if smaller_url:
                logger.warning(
                    "Retrying %s with %s records per page after repeated 502s",
                    source,
                    SMALL_PAGE_SIZE,
                )
                url = smaller_url
                continue
            if raise_on_server_error:
                # Let the caller decide (e.g. skip the repo without bookmarking)
                # instead of silently treating a truncated page set as complete.
                raise
            logger.warning("Stopping stream %s after exhausting retries on 502: %s", source, e)
            return
        except UnprocessableError as e:
            # GitHub/GHES cap offset pagination at 10,000 results and return 422
            # once that boundary is crossed. Treat hitting the cap as the end of
            # the stream (we keep every page collected up to that point) instead
            # of failing the whole sync.
            if "first 10000 results" in str(e):
                logger.warning(
                    "Stopping stream %s at GitHub's 10,000-result pagination cap: %s",
                    source,
                    e,
                )
                return
            raise
        yield r
        if "next" in r.links:
            url = r.links["next"]["url"]
        else:
            break


def keep_bookmarks_on_bad_gateway(*stream_ids):
    def decorator(sync_func):
        @functools.wraps(sync_func)
        def wrapper(schemas, repo_path, state, mdata, start_date):
            previous = {
                stream_id: bookmarks.get_bookmark(state, repo_path, stream_id)
                for stream_id in stream_ids
            }
            try:
                return sync_func(schemas, repo_path, state, mdata, start_date)
            except BadGatewayError as e:
                logger.warning(
                    "Stopping %s for %s after exhausting retries on 502, keeping its previous bookmark: %s",
                    stream_ids[0],
                    repo_path,
                    e,
                )
                for stream_id, bookmark in previous.items():
                    if bookmark is not None:
                        singer.write_bookmark(state, repo_path, stream_id, bookmark)
                    else:
                        bookmarks.clear_bookmark(state, repo_path, stream_id)
                return state

        return wrapper

    return decorator


def get_child_retries(state, repo_path, key):
    return dict(bookmarks.get_bookmark(state, repo_path, key) or {})


def record_child_result(
    state, repo_path, key, parent_key, parent_id, stream_id, complete, already_counted=()
):
    parent_key = str(parent_key)
    retries = get_child_retries(state, repo_path, key)
    streams = dict(retries.pop(parent_key, {}).get("streams", {}))
    if complete:
        streams.pop(stream_id, None)
    elif (parent_key, stream_id) not in already_counted:
        failures = streams.pop(stream_id, 0) + 1
        if failures > MAX_CHILD_RETRY_RUNS:
            logger.error(
                "Giving up on %s for %s in %s after %s retries",
                stream_id,
                parent_key,
                repo_path,
                MAX_CHILD_RETRY_RUNS,
            )
        else:
            streams[stream_id] = failures
    if streams:
        retries[parent_key] = {"id": parent_id, "streams": streams}
    if retries:
        singer.write_bookmark(state, repo_path, key, retries)
    elif bookmarks.get_bookmark(state, repo_path, key) is not None:
        bookmarks.clear_bookmark(state, repo_path, key)


def get_abs_path(path):
    return os.path.join(os.path.dirname(os.path.realpath(__file__)), path)


def generate_pr_commit_schema(commit_schema):
    pr_commit_schema = commit_schema.copy()
    pr_commit_schema["properties"]["pr_number"] = {"type": ["null", "integer"]}
    pr_commit_schema["properties"]["pr_id"] = {"type": ["null", "string"]}
    pr_commit_schema["properties"]["id"] = {"type": ["null", "string"]}
    pr_commit_schema["properties"]["inserted_at"] = {"type": ["string"], "format": "date-time"}
    pr_commit_schema["properties"]["files"] = {
        "type": ["array", "null"],
        "items": {
            "type": "object",
            "properties": {
                "sha": {"type": ["string", "null"]},
                "filename": {"type": ["string", "null"]},
                "status": {"type": ["string", "null"]},
                "additions": {"type": ["integer", "null"]},
                "deletions": {"type": ["integer", "null"]},
                "changes": {"type": ["integer", "null"]},
                "blob_url": {"type": ["string", "null"], "format": "uri"},
                "raw_url": {"type": ["string", "null"], "format": "uri"},
                "contents_url": {"type": ["string", "null"], "format": "uri"},
                "patch": {"type": ["string", "null"]},
            },
        },
    }
    pr_commit_schema["properties"]["stats"] = {
        "type": ["object", "null"],
        "properties": {
            "additions": {"type": ["integer", "null"]},
            "deletions": {"type": ["integer", "null"]},
            "total": {"type": ["integer", "null"]},
        },
    }

    return pr_commit_schema


def load_schemas():
    schemas = {}

    for filename in os.listdir(get_abs_path("schemas")):
        path = get_abs_path("schemas") + "/" + filename
        file_raw = filename.replace(".json", "")
        with open(path, encoding="utf-8") as file:
            schemas[file_raw] = json.load(file)

    schemas["pr_commits"] = generate_pr_commit_schema(schemas["commits"])
    return schemas


class DependencyException(Exception):
    pass


def validate_dependencies(selected_stream_ids):
    errs = []
    msg_tmpl = (
        "Unable to extract '{0}' data, "
        "to receive '{0}' data, you also need to select '{1}'."
    )

    for main_stream, sub_streams in SUB_STREAMS.items():
        if main_stream not in selected_stream_ids:
            for sub_stream in sub_streams:
                if sub_stream in selected_stream_ids:
                    errs.append(msg_tmpl.format(sub_stream, main_stream))

    if errs:
        raise DependencyException(" ".join(errs))


def write_metadata(mdata, values, breadcrumb):
    mdata.append({"metadata": values, "breadcrumb": breadcrumb})


def populate_metadata(schema_name, schema):
    mdata = metadata.new()
    # mdata = metadata.write(mdata, (), 'forced-replication-method', KEY_PROPERTIES[schema_name])
    mdata = metadata.write(
        mdata, (), "table-key-properties", KEY_PROPERTIES[schema_name]
    )

    for field_name in schema["properties"].keys():
        if field_name in KEY_PROPERTIES[schema_name]:
            mdata = metadata.write(
                mdata, ("properties", field_name), "inclusion", "automatic"
            )
        else:
            mdata = metadata.write(
                mdata, ("properties", field_name), "inclusion", "available"
            )

    return mdata


def get_catalog():
    raw_schemas = load_schemas()
    streams = []

    for schema_name, schema in raw_schemas.items():

        # get metadata for each field
        mdata = populate_metadata(schema_name, schema)

        # create and add catalog entry
        catalog_entry = {
            "stream": schema_name,
            "tap_stream_id": schema_name,
            "schema": schema,
            "metadata": metadata.to_list(mdata),
            "key_properties": KEY_PROPERTIES[schema_name],
        }
        streams.append(catalog_entry)

    return {"streams": streams}


def get_all_repos(organizations: list) -> list:
    """
    Retrieves all repositories for the provided organizations and
        verifies basic access for them.

    Docs: https://docs.github.com/en/rest/reference/repos#list-organization-repositories
    """
    repos = []

    for org_path in organizations:
        org = org_path.split("/")[0]
        for response in authed_get_all_pages(
            "get_all_repos",
            api_base_url + "/orgs/{}/repos?sort=created&direction=desc".format(
                org
            ),
        ):
            org_repos = response.json()

            for repo in org_repos:
                repo_full_name = repo.get("full_name")

                logger.info("Verifying access of repository: %s", repo_full_name)
                verify_repo_access(
                    api_base_url + "/repos/{}/commits".format(repo_full_name),
                    repo,
                )

                repos.append(repo_full_name)

    return repos


def extract_repos_from_config(config: dict) -> list:
    """
    Extracts all repositories from the config and calls get_all_repos()
        for organizations using the wildcard 'org/*' format.
    """
    repo_paths = []

    if not config.get("repository") and not config.get("repositories"):
        raise ValueError("Config does not contain 'repository' or 'repositories' keys.")

    # Check for the old format
    if "repository" in config and isinstance(config["repository"], str):
        repo_paths = list(filter(None, config["repository"].split(" ")))

    # Check for the new format
    elif "repositories" in config and isinstance(config["repositories"], list):
        for repo_obj in config["repositories"]:
            if not isinstance(repo_obj, dict) or "repository" not in repo_obj:
                raise ValueError(
                    "Invalid repository object in new config. Each item must be a dict with a 'repository' key."
                )
            repo_paths.append(repo_obj["repository"])

    orgs_with_all_repos = list(filter(lambda x: x.split("/")[1] == "*", repo_paths))

    if orgs_with_all_repos:
        # remove any wildcard "org/*" occurrences from `repo_paths`
        repo_paths = list(set(repo_paths).difference(set(orgs_with_all_repos)))

        # get all repositores for an org in the config
        all_repos = get_all_repos(orgs_with_all_repos)

        # update repo_paths
        repo_paths.extend(all_repos)

    return repo_paths


def verify_repo_access(url_for_repo, repo):
    try:
        authed_get("verifying repository access", url_for_repo)
    except NotFoundException:
        # throwing user-friendly error message as it checks token access
        message = "HTTP-error-code: 404, Error: Please check the repository name '{}' or you do not have sufficient permissions to access this repository.".format(
            repo
        )
        raise NotFoundException(message) from None


def verify_access_for_repo(config):

    access_token = config["access_token"]
    if config["is_jwt_token"]:
        session.headers.update(
            {"authorization": "token " + access_token, "per_page": "1", "page": "1"}
        )
    else:
        session.headers.update(
            {"Authorization": "Bearer " + access_token, "per_page": "1", "page": "1"}
        )

    repositories = extract_repos_from_config(config)

    for repo in repositories:
        logger.info("Verifying access of repository: %s", repo)

        url_for_repo = api_base_url + "/repos/{}/pulls".format(repo)

        # Verifying for Repo access
        verify_repo_access(url_for_repo, repo)


def do_discover(config):
    # Enterprise Copilot jobs are not repository-scoped. Org Copilot metrics reuse
    # the regular GitHub/VCS pathway and therefore should still include repository
    # config in the connector payload.
    has_repo_config = bool(config.get("repository")) or any(
        isinstance(repo_obj, dict) and bool(repo_obj.get("repository"))
        for repo_obj in (config.get("repositories") or []) # check against {repositories: [{repository: "org/repo"}]}
    )
    if has_repo_config:
        verify_access_for_repo(config)
    catalog = get_catalog()
    # dump catalog
    print(json.dumps(catalog, indent=2))


def get_copilot_user_metrics_1_day(schema, _repo_path, _state, mdata, _start_date):
    copilot_bookmark_key = enterprise_slug or organization
    if not copilot_bookmark_key:
        logger.info(
            "Skipping Copilot metrics sync: neither enterprise_slug nor organization configured."
        )
        return _state

    copilot_headers = {
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
    }

    # Determine start day:
    # - Prefer a per-scope Singer bookmark (last processed day + 1).
    # - Otherwise fall back to configured start_date (RFC3339, as used elsewhere).
    bookmark = bookmarks.get_bookmark(
        _state, copilot_bookmark_key, COPILOT_USER_METRICS_STREAM
    )
    last_day_value = bookmark.get("last_day") if bookmark else None

    if last_day_value:
        # Copilot bookmark is a day string (YYYY-MM-DD).
        start_day_value = datetime.strptime(last_day_value, "%Y-%m-%d") + timedelta(days=1)
    else:
        start_day_value = singer.utils.strptime_to_utc(_start_date)

    # GitHub's Copilot reports are requested per-day.
    start_day = start_day_value.date()
    # Days older than GitHub's window are rejected with HTTP 400, so a stale
    # start_date (e.g. on a full sync with no bookmark) must not be used as-is.
    earliest_day = datetime.utcnow().date() - timedelta(days=COPILOT_REPORT_MAX_AGE_DAYS)
    if start_day < earliest_day:
        logger.info(
            "Copilot metrics start day %s is older than GitHub's %s-day window; starting from %s.",
            start_day,
            COPILOT_REPORT_MAX_AGE_DAYS,
            earliest_day,
        )
        start_day = earliest_day
    # GitHub can treat "today" as invalid/not-yet-available for Copilot reports.
    # Fetch through yesterday to avoid hard-failing the job.
    end_day = datetime.utcnow().date() - timedelta(days=1)
    if start_day > end_day:
        logger.info("Copilot metrics sync is up to date through %s.", end_day)
        return _state

    # Walk day-by-day and emit records for each available report day.
    latest_day_value = None
    current_day = start_day

    while current_day <= end_day:
        report_day = current_day.strftime("%Y-%m-%d")
        # Step 1: fetch report metadata; it contains one or more download links.
        if enterprise_slug:
            url = (
                f"{api_base_url}/enterprises/{enterprise_slug}/copilot/metrics/"
                f"reports/users-1-day?day={report_day}"
            )
        elif organization:
            url = (
                f"{api_base_url}/orgs/{organization}/copilot/metrics/"
                f"reports/users-1-day?day={report_day}"
            )
        response = authed_get(COPILOT_USER_METRICS_STREAM, url, copilot_headers)
        extraction_time = singer.utils.now()

        if response.status_code != 200:
            if response.status_code == 502:
                logger.warning(
                    "Copilot report metadata request for %s returned 502; stopping stream.",
                    report_day,
                )
                return _state
            if response.status_code == 403:
                message = None
                try:
                    message = response.json().get("message")
                except Exception:
                    message = None
                logger.info(
                    "Skipping Copilot metrics for %s '%s' after GitHub HTTP 403 on %s. (%s)",
                    "enterprise" if enterprise_slug else "organization",
                    enterprise_slug or organization,
                    report_day,
                    message or "no details",
                )
                break

            if response.status_code == 400:
                message = None
                try:
                    message = response.json().get("message")
                except Exception:
                    message = None
                if message and COPILOT_INVALID_DAY_MESSAGE in message.lower():
                    # GitHub rejected this specific day (outside its window);
                    # move on so later, available days are still collected.
                    logger.info(
                        "GitHub rejected Copilot report day %s (%s); skipping day.",
                        report_day,
                        message,
                    )
                    current_day += timedelta(days=1)
                    continue
                logger.warning(
                    "Copilot report metadata request for %s failed with HTTP 400 (%s); "
                    "skipping Copilot metrics for this run.",
                    report_day,
                    message or "no details",
                )
                break

            if response.status_code == 204:
                logger.info(
                    "Copilot report returned HTTP 204 (no content) for %s; skipping.",
                    report_day,
                )
                current_day += timedelta(days=1)
                continue

            # 404 is expected when a report isn't available yet; skip forward.
            if response.status_code == 404:
                message = None
                try:
                    message = response.json().get("message")
                except Exception:
                    message = None
                logger.info(
                    "Copilot report not available for %s; skipping. (%s)",
                    report_day,
                    message or "no details",
                )
                current_day += timedelta(days=1)
                continue

            logger.info(
                "Copilot report metadata request for %s failed with HTTP %s; stopping.",
                report_day,
                response.status_code,
            )
            break

        # Step 2: parse metadata JSON and extract NDJSON download links.
        try:
            report_metadata = response.json()
            raw_links = report_metadata.get("download_links") or []
        except Exception:
            logger.warning(
                "Unable to parse Copilot report metadata response; skipping Copilot metrics."
            )
            break

        download_links = [link for link in raw_links if isinstance(link, str) and link]
        if not download_links:
            logger.info(
                "Copilot report metadata returned no download links for %s; skipping Copilot metrics.",
                report_day,
            )
            break

        # Step 3: download each NDJSON file, parse line-by-line, and write records.
        for download_url in download_links:
            response = requests.get(download_url, timeout=get_request_timeout())
            response.raise_for_status()
            for raw_line in response.iter_lines(decode_unicode=True):
                if not raw_line:
                    continue
                stripped = raw_line.strip()
                if not stripped:
                    continue
                try:
                    report_record = json.loads(stripped)
                except JSONDecodeError:
                    logger.warning("Skipping invalid Copilot report line.")
                    continue
                if not isinstance(report_record, dict):
                    continue


                record = {
                    "copilot_scope": (
                        f"enterprise:{enterprise_slug}"
                        if enterprise_slug
                        else f"organization:{organization}"
                    ),
                    # enterprise_slug and enterprise_id are enterprise-specific and should remain null
                    # for organization-scoped Copilot runs.
                    "enterprise_slug": enterprise_slug,
                    "day": report_record.get("day"),
                    "enterprise_id": report_record.get("enterprise_id"),
                    "user_login": report_record.get("user_login"),
                    "user_id": report_record.get("user_id"),
                    "user_initiated_interaction_count": report_record.get(
                        "user_initiated_interaction_count"
                    ),
                    "code_generation_activity_count": report_record.get(
                        "code_generation_activity_count"
                    ),
                    "code_acceptance_activity_count": report_record.get(
                        "code_acceptance_activity_count"
                    ),
                    "loc_suggested_to_add_sum": report_record.get("loc_suggested_to_add_sum"),
                    "loc_suggested_to_delete_sum": report_record.get("loc_suggested_to_delete_sum"),
                    "loc_added_sum": report_record.get("loc_added_sum"),
                    "loc_deleted_sum": report_record.get("loc_deleted_sum"),
                    "ai_credits_used": report_record.get("ai_credits_used"),
                    "used_agent": report_record.get("used_agent"),
                    "used_chat": report_record.get("used_chat"),
                    "used_cli": report_record.get("used_cli"),
                    "totals_by_ide": report_record.get("totals_by_ide"),
                    "totals_by_feature": report_record.get("totals_by_feature"),
                    "totals_by_language_feature": report_record.get("totals_by_language_feature"),
                    "totals_by_language_model": report_record.get("totals_by_language_model"),
                    "totals_by_model_feature": report_record.get("totals_by_model_feature"),
                    "totals_by_cli": report_record.get("totals_by_cli"),
                }
                add_insert_timestamp(record)

                with singer.Transformer() as transformer:
                    rec = transformer.transform(
                        record, schema, metadata=metadata.to_map(mdata)
                    )
                write_record(
                    COPILOT_USER_METRICS_STREAM,
                    rec,
                    time_extracted=extraction_time,
                )

        # Only advance the bookmark once we've successfully processed the day.
        latest_day_value = current_day
        current_day += timedelta(days=1)

    if latest_day_value:
        # The GitHub Copilot report endpoint is day-based. To attempt to support hourly
        # re-sync within the current day, we only advance the bookmark through
        # yesterday, even if today's report was successfully fetched.
        bookmark_day_value = min(latest_day_value, end_day - timedelta(days=1))
        # Persist a per-scope bookmark so future runs resume efficiently.
        singer.write_bookmark(
            _state,
            copilot_bookmark_key,
            COPILOT_USER_METRICS_STREAM,
            {"last_day": bookmark_day_value.strftime("%Y-%m-%d")},
        )

    return _state

def get_all_teams(schemas, repo_path, state, mdata, _start_date):
    org = repo_path.split("/")[0] if repo_path else organization
    if not org:
        return state
    with metrics.record_counter("teams") as counter:
        for response in authed_get_all_pages(
            "teams",
            api_base_url + "/orgs/{}/teams?sort=created_at&direction=desc".format(
                org
            ),
        ):
            teams = response.json()
            if not isinstance(teams, list):
                logger.warning("Expected list of teams but got %s, skipping", type(teams).__name__)
                continue
            extraction_time = singer.utils.now()

            for r in teams:
                team_slug = r.get("slug")
                r["_sdc_repository"] = repo_path

                # transform and write release record
                with singer.Transformer() as transformer:
                    rec = transformer.transform(
                        r, schemas["teams"], metadata=metadata.to_map(mdata["teams"])
                    )
                add_insert_timestamp(rec)
                write_record("teams", rec, time_extracted=extraction_time)
                counter.increment()

                if schemas.get("team_members"):
                    for team_members_rec in get_all_team_members(
                        team_slug,
                        schemas["team_members"],
                        repo_path,
                        state,
                        mdata["team_members"],
                    ):
                        write_record(
                            "team_members",
                            team_members_rec,
                            time_extracted=extraction_time,
                        )

                if schemas.get("team_memberships"):
                    for team_memberships_rec in get_all_team_memberships(
                        team_slug,
                        schemas["team_memberships"],
                        repo_path,
                        state,
                        mdata["team_memberships"],
                    ):
                        write_record(
                            "team_memberships",
                            team_memberships_rec,
                            time_extracted=extraction_time,
                        )

    return state


def get_all_organizations(schemas, repo_path, state, mdata, _start_date):
    if not organization:
        return state
    with metrics.record_counter("organizations") as counter:
        response = authed_get(
            "organizations", f"{api_base_url}/orgs/{organization}"
        )
        r = response.json()
        extraction_time = singer.utils.now()

        # transform and write release record
        with singer.Transformer() as transformer:
            rec = transformer.transform(
                r,
                schemas["organizations"],
                metadata=metadata.to_map(mdata["organizations"]),
            )
        add_insert_timestamp(rec)
        write_record("organizations", rec, time_extracted=extraction_time)
        counter.increment()
        if schemas.get("organization_members"):
            for team_members_rec in get_all_organization_members(
                rec,
                schemas["organization_members"],
                repo_path,
                state,
                mdata["organization_members"],
            ):
                write_record(
                    "organization_members",
                    team_members_rec,
                    time_extracted=extraction_time,
                )

        if schemas.get("organization_outside_collaborators"):
            for org_outside_collab_rec in get_all_organization_outside_collaborators(
                rec,
                schemas["organization_outside_collaborators"],
                repo_path,
                state,
                mdata["organization_outside_collaborators"],
            ):
                write_record(
                    "organization_outside_collaborators",
                    org_outside_collab_rec,
                    time_extracted=extraction_time,
                )
    return state

def get_all_organization_outside_collaborators(org, schemas, repo_path, state, mdata):
    with metrics.record_counter("organization_outside_collaborators") as counter:
        for response in authed_get_all_pages(
            "organization_outside_collaborators",
            api_base_url + "/orgs/{}/outside_collaborators?sort=created_at&direction=desc&per_page=100".format(
                org["id"]
            ),
        ):
            organization_outside_collaborators = response.json()
            if not isinstance(organization_outside_collaborators, list):
                logger.warning("Expected list of organization_outside_collaborators but got %s, skipping", type(organization_outside_collaborators).__name__)
                continue
            for r in organization_outside_collaborators:
                r["org_id"] = org["id"]
                r["org_name"] = org.get("login", "")
                user_rec = authed_get("organization_members_users", r["url"])
                user_json = user_rec.json()
                r["name"] = user_json.get("name")
                r["email"] = user_json.get("email")
                # transform and write release record
                with singer.Transformer() as transformer:
                    rec = transformer.transform(
                        r, schemas, metadata=metadata.to_map(mdata)
                    )
                add_insert_timestamp(rec)
                counter.increment()
                yield rec
    return state


def get_all_organization_members(org, schemas, repo_path, state, mdata):
    with metrics.record_counter("organization_members") as counter:
        for response in authed_get_all_pages(
            "organization_members",
            api_base_url + "/orgs/{}/members?sort=created_at&direction=desc&per_page=100".format(
                org["id"]
            ),
        ):
            organization_members = response.json()
            if not isinstance(organization_members, list):
                logger.warning("Expected list of organization_members but got %s, skipping", type(organization_members).__name__)
                continue
            for r in organization_members:
                r["org_id"] = org["id"]
                r["org_name"] = org.get("login", "")
                user_rec = authed_get("organization_members_users", r["url"])
                user_json = user_rec.json()
                r["name"] = user_json.get("name")
                r["email"] = user_json.get("email")
                # transform and write release record
                with singer.Transformer() as transformer:
                    rec = transformer.transform(
                        r, schemas, metadata=metadata.to_map(mdata)
                    )
                add_insert_timestamp(rec)
                counter.increment()
                yield rec
    return state


def get_all_team_members(team_slug, schemas, repo_path, state, mdata):
    org = repo_path.split("/")[0] if repo_path else organization
    with metrics.record_counter("team_members") as counter:
        for response in authed_get_all_pages(
            "team_members",
            api_base_url + "/orgs/{}/teams/{}/members?sort=created_at&direction=desc".format(
                org, team_slug
            ),
        ):
            team_members = response.json()
            if not isinstance(team_members, list):
                logger.warning("Expected list of team_members but got %s, skipping", type(team_members).__name__)
                continue
            for r in team_members:
                r["_sdc_repository"] = repo_path
                r["team_slug"] = team_slug

                # transform and write release record
                with singer.Transformer() as transformer:
                    rec = transformer.transform(
                        r, schemas, metadata=metadata.to_map(mdata)
                    )
                add_insert_timestamp(rec)
                counter.increment()

                yield rec

    return state


def get_all_team_memberships(team_slug, schemas, repo_path, state, mdata):
    org = repo_path.split("/")[0] if repo_path else organization
    for response in authed_get_all_pages(
        "team_members",
        api_base_url + "/orgs/{}/teams/{}/members?sort=created_at&direction=desc".format(
            org, team_slug
        ),
    ):
        team_members = response.json()
        if not isinstance(team_members, list):
            logger.warning("Expected list of team_members but got %s, skipping", type(team_members).__name__)
            continue
        with metrics.record_counter("team_memberships") as counter:
            for r in team_members:
                username = r["login"]
                for res in authed_get_all_pages(
                    "memberships",
                    api_base_url + "/orgs/{}/teams/{}/memberships/{}".format(
                        org, team_slug, username
                    ),
                ):
                    team_membership = res.json()
                    team_membership["_sdc_repository"] = repo_path
                    with singer.Transformer() as transformer:
                        rec = transformer.transform(
                            team_membership, schemas, metadata=metadata.to_map(mdata)
                        )
                    counter.increment()
                    yield rec
    return state


def get_all_issue_events(schemas, repo_path, state, mdata, start_date):
    bookmark_value = get_bookmark(state, repo_path, "issue_events", "since", start_date)
    if bookmark_value:
        bookmark_time = singer.utils.strptime_to_utc(bookmark_value)
    else:
        bookmark_time = 0

    with metrics.record_counter("issue_events") as counter:
        for response in authed_get_all_pages(
            "issue_events",
            api_base_url + "/repos/{}/issues/events?sort=created_at&direction=desc".format(
                repo_path
            ),
        ):
            events = response.json()
            if not isinstance(events, list):
                logger.warning("Expected list of issue_events but got %s, skipping", type(events).__name__)
                continue
            extraction_time = singer.utils.now()
            for event in events:
                event["_sdc_repository"] = repo_path
                # skip records that haven't been updated since the last run
                # the GitHub API doesn't currently allow a ?since param for pulls
                # once we find the first piece of old data we can return, thanks to
                # the sorting
                updated_at = (
                    event.get("created_at")
                    if event.get("updated_at") is None
                    else event.get("updated_at")
                )
                if (
                    bookmark_time
                    and singer.utils.strptime_to_utc(updated_at) < bookmark_time
                ):
                    return state

                # transform and write release record
                with singer.Transformer() as transformer:
                    rec = transformer.transform(
                        event, schemas, metadata=metadata.to_map(mdata)
                    )
                add_insert_timestamp(rec)
                write_record("issue_events", rec, time_extracted=extraction_time)
                singer.write_bookmark(
                    state,
                    repo_path,
                    "issue_events",
                    {"since": singer.utils.strftime(extraction_time)},
                )
                counter.increment()

    return state


def get_all_events(schemas, repo_path, state, mdata, start_date):
    # Incremental sync off `created_at`
    # https://developer.github.com/v3/issues/events/#list-events-for-a-repository
    # 'https://api.github.com/repos/{}/issues/events?sort=created_at&direction=desc'.format(repo_path)

    bookmark_value = get_bookmark(state, repo_path, "events", "since", start_date)
    if bookmark_value:
        bookmark_time = singer.utils.strptime_to_utc(bookmark_value)
    else:
        bookmark_time = 0

    with metrics.record_counter("events") as counter:
        for response in authed_get_all_pages(
            "events",
            api_base_url + "/repos/{}/events?sort=created_at&direction=desc".format(
                repo_path
            ),
        ):
            events = response.json()
            if not isinstance(events, list):
                logger.warning("Expected list of events but got %s, skipping", type(events).__name__)
                continue
            extraction_time = singer.utils.now()
            for r in events:
                r["_sdc_repository"] = repo_path

                # skip records that haven't been updated since the last run
                # the GitHub API doesn't currently allow a ?since param for pulls
                # once we find the first piece of old data we can return, thanks to
                # the sorting
                updated_at = (
                    r.get("created_at")
                    if r.get("updated_at") is None
                    else r.get("updated_at")
                )
                if (
                    bookmark_time
                    and singer.utils.strptime_to_utc(updated_at) < bookmark_time
                ):
                    return state

                # transform and write release record
                with singer.Transformer() as transformer:
                    rec = transformer.transform(
                        r, schemas, metadata=metadata.to_map(mdata)
                    )
                add_insert_timestamp(rec)
                write_record("events", rec, time_extracted=extraction_time)
                singer.write_bookmark(
                    state,
                    repo_path,
                    "events",
                    {"since": singer.utils.strftime(extraction_time)},
                )
                counter.increment()

    return state


def get_all_issue_milestones(schemas, repo_path, state, mdata, start_date):
    # Incremental sync off `due on` ??? confirm.
    # https://developer.github.com/v3/issues/milestones/#list-milestones-for-a-repository
    # 'https://api.github.com/repos/{}/milestones?sort=created_at&direction=desc'.format(repo_path)
    bookmark_value = get_bookmark(
        state, repo_path, "issue_milestones", "since", start_date
    )
    if bookmark_value:
        bookmark_time = singer.utils.strptime_to_utc(bookmark_value)
    else:
        bookmark_time = 0

    with metrics.record_counter("issue_milestones") as counter:
        for response in authed_get_all_pages(
            "milestones",
            api_base_url + "/repos/{}/milestones?direction=desc".format(
                repo_path
            ),
        ):
            milestones = response.json()
            if not isinstance(milestones, list):
                logger.warning("Expected list of issue_milestones but got %s, skipping", type(milestones).__name__)
                continue
            extraction_time = singer.utils.now()
            for r in milestones:
                r["_sdc_repository"] = repo_path

                # skip records that haven't been updated since the last run
                # the GitHub API doesn't currently allow a ?since param for pulls
                # once we find the first piece of old data we can return, thanks to
                # the sorting
                if (
                    bookmark_time
                    and r.get("due_on")
                    and singer.utils.strptime_to_utc(r.get("due_on")) < bookmark_time
                ):
                    continue

                # transform and write release record
                with singer.Transformer() as transformer:
                    rec = transformer.transform(
                        r, schemas, metadata=metadata.to_map(mdata)
                    )
                write_record(
                    "issue_milestones", rec, time_extracted=extraction_time
                )
                singer.write_bookmark(
                    state,
                    repo_path,
                    "issue_milestones",
                    {"since": singer.utils.strftime(extraction_time)},
                )
                counter.increment()

    return state


def get_all_issue_labels(schemas, repo_path, state, mdata, _start_date):
    # https://developer.github.com/v3/issues/labels/
    # not sure if incremental key
    # 'https://api.github.com/repos/{}/labels?sort=created_at&direction=desc'.format(repo_path)

    with metrics.record_counter("issue_labels") as counter:
        for response in authed_get_all_pages(
            "issue_labels", api_base_url + "/repos/{}/labels".format(repo_path)
        ):
            issue_labels = response.json()
            if not isinstance(issue_labels, list):
                logger.warning("Expected list of issue_labels but got %s, skipping", type(issue_labels).__name__)
                continue
            extraction_time = singer.utils.now()
            for r in issue_labels:
                r["_sdc_repository"] = repo_path

                # transform and write release record
                with singer.Transformer() as transformer:
                    rec = transformer.transform(
                        r, schemas, metadata=metadata.to_map(mdata)
                    )
                write_record("issue_labels", rec, time_extracted=extraction_time)
                counter.increment()

    return state


def get_all_commit_comments(schemas, repo_path, state, mdata, start_date):
    # https://developer.github.com/v3/repos/comments/
    # updated_at? incremental
    # 'https://api.github.com/repos/{}/comments?sort=created_at&direction=desc'.format(repo_path)
    bookmark_value = get_bookmark(
        state, repo_path, "commit_comments", "since", start_date
    )
    if bookmark_value:
        bookmark_time = singer.utils.strptime_to_utc(bookmark_value)
    else:
        bookmark_time = 0

    with metrics.record_counter("commit_comments") as counter:
        for response in authed_get_all_pages(
            "commit_comments",
            api_base_url + "/repos/{}/comments?sort=created_at&direction=desc".format(
                repo_path
            ),
        ):
            commit_comments = response.json()
            if not isinstance(commit_comments, list):
                logger.warning("Expected list of commit_comments but got %s, skipping", type(commit_comments).__name__)
                continue
            extraction_time = singer.utils.now()
            for r in commit_comments:
                r["_sdc_repository"] = repo_path

                # skip records that haven't been updated since the last run
                # the GitHub API doesn't currently allow a ?since param for pulls
                # once we find the first piece of old data we can return, thanks to
                # the sorting
                if (
                    bookmark_time
                    and singer.utils.strptime_to_utc(r.get("updated_at"))
                    < bookmark_time
                ):
                    return state

                # transform and write release record
                with singer.Transformer() as transformer:
                    rec = transformer.transform(
                        r, schemas, metadata=metadata.to_map(mdata)
                    )
                write_record(
                    "commit_comments", rec, time_extracted=extraction_time
                )
                singer.write_bookmark(
                    state,
                    repo_path,
                    "commit_comments",
                    {"since": singer.utils.strftime(extraction_time)},
                )
                counter.increment()

    return state


def get_all_projects(schemas, repo_path, state, mdata, start_date):
    bookmark_value = get_bookmark(state, repo_path, "projects", "since", start_date)
    if bookmark_value:
        bookmark_time = singer.utils.strptime_to_utc(bookmark_value)
    else:
        bookmark_time = 0

    with metrics.record_counter("projects") as counter:
        # pylint: disable=too-many-nested-blocks
        for response in authed_get_all_pages(
            "projects",
            api_base_url + "/repos/{}/projects?sort=created_at&direction=desc".format(
                repo_path
            ),
            {"Accept": "application/vnd.github.inertia-preview+json"},
        ):
            projects = response.json()
            if not isinstance(projects, list):
                logger.warning("Expected list of projects but got %s, skipping", type(projects).__name__)
                continue
            extraction_time = singer.utils.now()
            for r in projects:
                r["_sdc_repository"] = repo_path

                # skip records that haven't been updated since the last run
                # the GitHub API doesn't currently allow a ?since param for pulls
                # once we find the first piece of old data we can return, thanks to
                # the sorting
                if (
                    bookmark_time
                    and singer.utils.strptime_to_utc(r.get("updated_at"))
                    < bookmark_time
                ):
                    return state

                # transform and write release record
                with singer.Transformer() as transformer:
                    rec = transformer.transform(
                        r,
                        schemas["projects"],
                        metadata=metadata.to_map(mdata["projects"]),
                    )
                write_record("projects", rec, time_extracted=extraction_time)
                singer.write_bookmark(
                    state,
                    repo_path,
                    "projects",
                    {"since": singer.utils.strftime(extraction_time)},
                )
                counter.increment()

                project_id = r.get("id")

                # sync project_columns if that schema is present (only there if selected)
                if schemas.get("project_columns"):
                    for project_column_rec in get_all_project_columns(
                        project_id,
                        schemas["project_columns"],
                        repo_path,
                        state,
                        mdata["project_columns"],
                        start_date,
                    ):
                        write_record(
                            "project_columns",
                            project_column_rec,
                            time_extracted=extraction_time,
                        )
                        singer.write_bookmark(
                            state,
                            repo_path,
                            "project_columns",
                            {"since": singer.utils.strftime(extraction_time)},
                        )

                        # sync project_cards if that schema is present (only there if selected)
                        if schemas.get("project_cards"):
                            column_id = project_column_rec["id"]
                            for project_card_rec in get_all_project_cards(
                                column_id,
                                schemas["project_cards"],
                                repo_path,
                                state,
                                mdata["project_cards"],
                                start_date,
                            ):
                                write_record(
                                    "project_cards",
                                    project_card_rec,
                                    time_extracted=extraction_time,
                                )
                                singer.write_bookmark(
                                    state,
                                    repo_path,
                                    "project_cards",
                                    {"since": singer.utils.strftime(extraction_time)},
                                )
    return state


def get_all_project_cards(column_id, schemas, repo_path, state, mdata, start_date):
    bookmark_value = get_bookmark(
        state, repo_path, "project_cards", "since", start_date
    )
    if bookmark_value:
        bookmark_time = singer.utils.strptime_to_utc(bookmark_value)
    else:
        bookmark_time = 0

    with metrics.record_counter("project_cards") as counter:
        for response in authed_get_all_pages(
            "project_cards",
            api_base_url + "/projects/columns/{}/cards?sort=created_at&direction=desc".format(
                column_id
            ),
        ):
            project_cards = response.json()
            if not isinstance(project_cards, list):
                logger.warning("Expected list of project_cards but got %s, skipping", type(project_cards).__name__)
                continue
            for r in project_cards:
                r["_sdc_repository"] = repo_path

                # skip records that haven't been updated since the last run
                # the GitHub API doesn't currently allow a ?since param for pulls
                # once we find the first piece of old data we can return, thanks to
                # the sorting
                if (
                    bookmark_time
                    and singer.utils.strptime_to_utc(r.get("updated_at"))
                    < bookmark_time
                ):
                    return state

                # transform and write release record
                with singer.Transformer() as transformer:
                    rec = transformer.transform(
                        r, schemas, metadata=metadata.to_map(mdata)
                    )
                counter.increment()
                yield rec

    return state


def get_all_project_columns(project_id, schemas, repo_path, state, mdata, start_date):
    bookmark_value = get_bookmark(
        state, repo_path, "project_columns", "since", start_date
    )
    if bookmark_value:
        bookmark_time = singer.utils.strptime_to_utc(bookmark_value)
    else:
        bookmark_time = 0

    with metrics.record_counter("project_columns") as counter:
        for response in authed_get_all_pages(
            "project_columns",
            api_base_url + "/projects/{}/columns?sort=created_at&direction=desc".format(
                project_id
            ),
        ):
            project_columns = response.json()
            if not isinstance(project_columns, list):
                logger.warning("Expected list of project_columns but got %s, skipping", type(project_columns).__name__)
                continue
            for r in project_columns:
                r["_sdc_repository"] = repo_path

                # skip records that haven't been updated since the last run
                # the GitHub API doesn't currently allow a ?since param for pulls
                # once we find the first piece of old data we can return, thanks to
                # the sorting
                if (
                    bookmark_time
                    and singer.utils.strptime_to_utc(r.get("updated_at"))
                    < bookmark_time
                ):
                    return state

                # transform and write release record
                with singer.Transformer() as transformer:
                    rec = transformer.transform(
                        r, schemas, metadata=metadata.to_map(mdata)
                    )
                counter.increment()
                yield rec

    return state


RELEASES_OVERLAP = timedelta(days=1)
RELEASES_EDIT_WINDOW = timedelta(days=180)


def release_changed_at(release):
    return max(
        singer.utils.strptime_to_utc(release[field])
        for field in ("created_at", "published_at", "updated_at")
        if release.get(field)
    )


@keep_bookmarks_on_bad_gateway("releases")
def get_all_releases(schemas, repo_path, state, mdata, _start_date):
    bookmark = get_bookmark(state, repo_path, "releases", "since", None)
    changed_since = (
        singer.utils.strptime_to_utc(bookmark) - RELEASES_OVERLAP if bookmark else None
    )
    sync_start_time = singer.utils.now()

    with metrics.record_counter("releases") as counter:
        for response in authed_get_all_pages(
            "releases",
            api_base_url + "/repos/{}/releases?per_page=100".format(repo_path),
            raise_on_server_error=True,
        ):
            releases = response.json()
            if not isinstance(releases, list):
                logger.warning("Expected list of releases but got %s, skipping", type(releases).__name__)
                return state
            extraction_time = singer.utils.now()
            for r in releases:
                if changed_since and r.get("updated_at") and release_changed_at(r) < changed_since:
                    continue
                r["_sdc_repository"] = repo_path

                # transform and write release record
                with singer.Transformer() as transformer:
                    rec = transformer.transform(
                        r, schemas, metadata=metadata.to_map(mdata)
                    )
                add_insert_timestamp(rec)
                write_record("releases", rec, time_extracted=extraction_time)
                counter.increment()

            if changed_since and releases and all(
                r.get("updated_at")
                and release_changed_at(r) < changed_since - RELEASES_EDIT_WINDOW
                for r in releases
            ):
                break

    singer.write_bookmark(
        state, repo_path, "releases", {"since": singer.utils.strftime(sync_start_time)}
    )
    return state


@keep_bookmarks_on_bad_gateway("pull_requests")
def get_all_pull_requests(schemas, repo_path, state, mdata, start_date):
    """
    https://developer.github.com/v3/pulls/#list-pull-requests
    """

    bookmark_value = get_bookmark(
        state, repo_path, "pull_requests", "since", start_date
    )
    if bookmark_value:
        bookmark_time = singer.utils.strptime_to_utc(bookmark_value)
    else:
        bookmark_time = 0
    sync_start_time = singer.utils.now()

    already_counted = set()
    for pr_num, retry in get_child_retries(state, repo_path, PULL_REQUESTS_RETRY_KEY).items():
        stream_ids = [stream_id for stream_id in retry["streams"] if schemas.get(stream_id)]
        failed = sync_pull_request_children(
            pr_num, retry["id"], stream_ids, schemas, repo_path, state, mdata, sync_start_time
        )
        already_counted.update((pr_num, stream_id) for stream_id in failed)

    with metrics.record_counter("pull_requests") as counter:
        for response in authed_get_all_pages(
            "pull_requests",
            api_base_url + "/repos/{}/pulls?state=all&sort=updated&direction=desc&per_page=100".format(
                repo_path
            ),
            raise_on_server_error=True,
        ):
            pull_requests = response.json()
            if not isinstance(pull_requests, list):
                logger.warning("Expected list of pull_requests but got %s, skipping", type(pull_requests).__name__)
                continue
            extraction_time = singer.utils.now()
            for pr in pull_requests:

                # skip records that haven't been updated since the last run
                # the GitHub API doesn't currently allow a ?since param for pulls
                # once we find the first piece of old data we can return, thanks to
                # the sorting
                if (
                    bookmark_time
                    and singer.utils.strptime_to_utc(pr.get("updated_at"))
                    < bookmark_time
                ):
                    return state

                sync_pull_request(
                    pr, schemas, repo_path, state, mdata, extraction_time, already_counted
                )
                singer.write_bookmark(
                    state,
                    repo_path,
                    "pull_requests",
                    {"since": singer.utils.strftime(sync_start_time)},
                )
                counter.increment()

    return state


def sync_pull_request(pr, schemas, repo_path, state, mdata, extraction_time, already_counted=()):
    pr["_sdc_repository"] = repo_path

    try:
        with singer.Transformer() as transformer:
            rec = transformer.transform(
                pr,
                schemas["pull_requests"],
                metadata=metadata.to_map(mdata["pull_requests"]),
            )
    except:
        logger.exception(f"Failed to transform record [{pr}]")
        raise

    add_insert_timestamp(rec)
    write_record("pull_requests", rec, time_extracted=extraction_time)

    stream_ids = [
        stream_id
        for stream_id in SUB_STREAMS["pull_requests"]
        if schemas.get(stream_id)
        and (stream_id != "pull_request_files" or pr.get("state") == "closed")
    ]
    sync_pull_request_children(
        pr.get("number"), pr.get("id"), stream_ids, schemas, repo_path, state, mdata, extraction_time, already_counted
    )


def sync_pull_request_children(
    pr_num, pr_id, stream_ids, schemas, repo_path, state, mdata, extraction_time, already_counted=()
):
    failed = []
    for stream_id in stream_ids:
        complete = True
        try:
            with metrics.record_counter(stream_id) as counter:
                for child in get_pull_request_child_records(
                    stream_id, pr_num, pr_id, schemas[stream_id], repo_path, state, mdata[stream_id]
                ):
                    write_record(stream_id, child, time_extracted=extraction_time)
                    counter.increment()
        except BadGatewayError as e:
            complete = False
            failed.append(stream_id)
            logger.warning(
                "Will retry %s for PR %s in %s on the next run after repeated 502s: %s",
                stream_id,
                pr_num,
                repo_path,
                e,
            )
        record_child_result(
            state, repo_path, PULL_REQUESTS_RETRY_KEY, pr_num, pr_id, stream_id, complete, already_counted
        )
    return failed


def get_pull_request_child_records(stream_id, pr_num, pr_id, schema, repo_path, state, mdata):
    if stream_id == "reviews":
        return get_reviews_for_pr(pr_num, schema, repo_path, state, mdata)
    if stream_id == "review_comments":
        return get_review_comments_for_pr(pr_num, schema, repo_path, state, mdata)
    if stream_id == "pr_commits":
        return get_commits_for_pr(pr_num, pr_id, schema, repo_path, state, mdata)
    if stream_id == "pull_request_files":
        return get_pull_request_files(pr_num, pr_id, schema, repo_path, state, mdata)

    url = api_base_url + "/repos/{}/pulls/{}".format(repo_path, pr_num)
    detail = get_pull_request_details({"url": url}, schema, repo_path, state, mdata)
    if detail:
        return [detail]
    logger.warning(
        "Pull request details not found or failed to process for PR %s in %s", pr_num, repo_path
    )
    return []


def get_pull_request_details(pull_request, schemas, repo_path, state, mdata):
    pr_response = authed_get("pull_request_details", pull_request["url"])
    if pr_response.status_code != 200:
        return None
    pr = pr_response.json()
    pr["_sdc_repository"] = repo_path
    add_insert_timestamp(pr)
    # transform and write release record
    with singer.Transformer() as transformer:
        rec = transformer.transform(pr, schemas, metadata=metadata.to_map(mdata))
    return rec


def get_reviews_for_pr(pr_number, schema, repo_path, state, mdata):
    for response in authed_get_all_pages(
        "reviews",
        api_base_url + "/repos/{}/pulls/{}/reviews?per_page=100".format(repo_path, pr_number),
        raise_on_server_error=True,
        shrink_on_bad_gateway=True,
    ):
        reviews = response.json()
        if not isinstance(reviews, list):
            logger.warning("Expected list of reviews but got %s, skipping", type(reviews).__name__)
            continue
        for review in reviews:
            review["_sdc_repository"] = repo_path
            add_insert_timestamp(review)
            with singer.Transformer() as transformer:
                rec = transformer.transform(
                    review, schema, metadata=metadata.to_map(mdata)
                )
            yield rec

    return state


def get_review_comments_for_pr(pr_number, schema, repo_path, state, mdata):
    for response in authed_get_all_pages(
        "comments",
        api_base_url + "/repos/{}/pulls/{}/comments?per_page=100".format(
            repo_path, pr_number
        ),
        raise_on_server_error=True,
        shrink_on_bad_gateway=True,
    ):
        review_comments = response.json()
        if not isinstance(review_comments, list):
            logger.warning("Expected list of review_comments but got %s, skipping", type(review_comments).__name__)
            continue
        for comment in review_comments:
            comment["_sdc_repository"] = repo_path
            add_insert_timestamp(comment)
            with singer.Transformer() as transformer:
                rec = transformer.transform(
                    comment, schema, metadata=metadata.to_map(mdata)
                )
            yield rec

    return state


def get_commits_for_pr(pr_number, pr_id, schema, repo_path, state, mdata):
    bad_gateway = None
    for response in authed_get_all_pages(
        "pr_commits",
        api_base_url + "/repos/{}/pulls/{}/commits?per_page=100".format(
            repo_path, pr_number
        ),
        raise_on_server_error=True,
        shrink_on_bad_gateway=True,
    ):

        commit_data = response.json()
        if not isinstance(commit_data, list):
            logger.warning("Expected list of pr_commits but got %s, skipping", type(commit_data).__name__)
            continue
        for commit in commit_data:
            commit["_sdc_repository"] = repo_path
            commit["pr_number"] = pr_number
            commit["pr_id"] = pr_id
            sha: str = commit["sha"]
            commit["id"] = "{}-{}".format(pr_id, sha)
            add_insert_timestamp(commit)
            # Only the first page is needed (files + stats). Following the
            # `next` link paginates a large commit's files array, which
            # GitHub Enterprise rejects with 422 on deep pages.
            try:
                response = authed_get(
                    "commit_details",
                    api_base_url + "/repos/{}/commits/{}".format(repo_path, sha),
                )
            except BadGatewayError as e:
                bad_gateway = e
                continue
            commit_details = response.json()
            commit["files"] = commit_details.get("files")
            commit["stats"] = commit_details.get("stats")
            _commit_stats_cache[(repo_path, sha)] = commit["stats"]
            with singer.Transformer() as transformer:
                rec = transformer.transform(
                    commit, schema, metadata=metadata.to_map(mdata)
                )
            yield rec

    if bad_gateway:
        raise bad_gateway

    return state


def get_pull_request_files(pr_number, pr_id, schema, repo_path, state, mdata):
    logger.info("Starting to process files for PR %s", pr_number)
    for response in authed_get_all_pages(
        "pull_request_files",
        api_base_url + "/repos/{}/pulls/{}/files?per_page=100".format(repo_path, pr_number),
        raise_on_server_error=True,
        shrink_on_bad_gateway=True,
    ):
        file_data = response.json()
        if not isinstance(file_data, list):
            logger.warning("Expected list of pull_request_files but got %s, skipping", type(file_data).__name__)
            continue
        # Github has a limit of 3000 files per PR, after which empty arrays are returned
        # Break early in that case
        if not file_data:
            return state
        logger.info("Processing %s files for PR %s", len(file_data), pr_number)
        for file in file_data:
            file["_sdc_repository"] = repo_path
            file["pr_number"] = pr_number
            file["pr_id"] = pr_id
            file["id"] = "{}-{}".format(pr_id, file["sha"])
            add_insert_timestamp(file)
            with singer.Transformer() as transformer:
                rec = transformer.transform(
                    file, schema, metadata=metadata.to_map(mdata)
                )
            yield rec

    return state


def get_all_assignees(schema, repo_path, state, mdata, _start_date):
    """
    https://developer.github.com/v3/issues/assignees/#list-assignees
    """
    with metrics.record_counter("assignees") as counter:
        for response in authed_get_all_pages(
            "assignees", api_base_url + "/repos/{}/assignees".format(repo_path)
        ):
            assignees = response.json()
            if not isinstance(assignees, list):
                logger.warning("Expected list of assignees but got %s, skipping", type(assignees).__name__)
                continue
            extraction_time = singer.utils.now()
            for assignee in assignees:
                assignee["_sdc_repository"] = repo_path
                with singer.Transformer() as transformer:
                    rec = transformer.transform(
                        assignee, schema, metadata=metadata.to_map(mdata)
                    )
                add_insert_timestamp(rec)
                write_record("assignees", rec, time_extracted=extraction_time)
                counter.increment()

    return state


def get_all_collaborators(schema, repo_path, state, mdata, _start_date):
    """
    https://developer.github.com/v3/repos/collaborators/#list-collaborators
    """
    with metrics.record_counter("collaborators") as counter:
        try:
            responses = authed_get_all_pages(
                "collaborators",
                api_base_url + "/repos/{}/collaborators".format(repo_path),
            )
        except NotFoundException as error:
            logger.info(
                "Unable to retreive collaborators stream, check access_token is valid for %s. See full error message: %s",
                repo_path,
                error,
            )
        else:
            for response in responses:
                collaborators = response.json()
                if not isinstance(collaborators, list):
                    logger.warning("Expected list of collaborators but got %s, skipping", type(collaborators).__name__)
                    continue
                extraction_time = singer.utils.now()
                for collaborator in collaborators:
                    collaborator["_sdc_repository"] = repo_path
                    with singer.Transformer() as transformer:
                        rec = transformer.transform(
                            collaborator, schema, metadata=metadata.to_map(mdata)
                        )
                    add_insert_timestamp(rec)
                    write_record(
                        "collaborators", rec, time_extracted=extraction_time
                    )
                    counter.increment()

    return state


def get_default_branch(repo_path):
    response = authed_get("repo_info", api_base_url + "/repos/{}".format(repo_path))
    repo_info = response.json()
    return repo_info.get("default_branch") or "main"


def get_commit_pull_request_ids(repo_path, sha):
    try:
        response = authed_get(
            "commit_pulls",
            api_base_url + "/repos/{}/commits/{}/pulls".format(repo_path, sha),
            headers={"Accept": "application/vnd.github.groot-preview+json"},
        )
        pulls = response.json()
        if isinstance(pulls, list):
            return [pr.get("id") for pr in pulls if pr.get("id") is not None]
    except Exception as e:
        logger.warning("Could not look up pull requests of commit %s in %s: %s", sha, repo_path, e)
    return []


def graphql_url():
    if api_base_url.endswith("/api/v3"):
        return api_base_url[: -len("/v3")] + "/graphql"
    return api_base_url + "/graphql"


def is_secondary_rate_limit(response):
    if "secondary rate limit" in response.text.lower():
        return True
    if response.headers.get("X-RateLimit-Remaining") == "0":
        return False
    return response.status_code == 429 or (
        response.status_code == 403 and "Retry-After" in response.headers
    )


def post_graphql(source, payload):
    for attempt in range(MAX_THROTTLE_ATTEMPTS):
        refresh_token_if_expired()
        with metrics.http_request_timer(source) as timer:
            resp = session.request(
                method="post", url=graphql_url(), json=payload, timeout=get_request_timeout()
            )
            timer.tags[metrics.Tag.http_status_code] = resp.status_code
        if not is_secondary_rate_limit(resp):
            return resp
        if attempt < MAX_THROTTLE_ATTEMPTS - 1:
            delay = get_throttle_delay(resp, attempt)
            logger.warning(
                "Secondary rate limit on %s; retry %s/%s in %s seconds",
                source,
                attempt + 1,
                MAX_THROTTLE_ATTEMPTS - 1,
                delay,
            )
            time.sleep(delay)
    raise SecondaryRateLimitError("Secondary rate limit persisted on {}".format(source))


def query_commit_lookups(repo_path, shas):
    owner, name = repo_path.split("/", 1)
    commits = " ".join(
        "c{}: object(oid: {}) {{ ...lookup }}".format(index, json.dumps(sha))
        for index, sha in enumerate(shas)
    )
    query = """
        query($owner: String!, $name: String!) {
          repository(owner: $owner, name: $name) { %s }
        }
        fragment lookup on Commit {
          additions
          deletions
          associatedPullRequests(first: 100) { nodes { fullDatabaseId } }
        }
    """ % commits
    resp = post_graphql(
        "commit_lookups", {"query": query, "variables": {"owner": owner, "name": name}}
    )
    if resp.status_code >= 500:
        raise RetriableServerError("HTTP {} from GraphQL".format(resp.status_code))
    if resp.status_code != 200:
        raise GithubException("HTTP {} from GraphQL".format(resp.status_code))
    try:
        body = resp.json()
    except ValueError as e:
        raise RetriableServerError("Non-JSON body from GraphQL") from e

    repository = (body.get("data") or {}).get("repository")
    if repository is None:
        errors = body.get("errors") or []
        message = "GraphQL returned no repository: {}".format(errors)
        if any(error.get("type") for error in errors) or "extensions" in str(errors):
            raise GithubException(message)
        raise RetriableServerError(message)

    lookups = {}
    for index, sha in enumerate(shas):
        commit = repository.get("c{}".format(index)) or {}
        pull_requests = (commit.get("associatedPullRequests") or {}).get("nodes")
        additions, deletions = commit.get("additions"), commit.get("deletions")
        if pull_requests is None or None in (additions, deletions):
            continue
        pull_request_ids = [(pr or {}).get("fullDatabaseId") for pr in pull_requests]
        if None in pull_request_ids:
            continue
        lookups[sha] = {
            "stats": {
                "additions": additions,
                "deletions": deletions,
                "total": additions + deletions,
            },
            "pull_request_ids": [int(pr_id) for pr_id in pull_request_ids],
        }
    return lookups


def get_commit_lookups(repo_path, shas, batch_size):
    lookups = {}
    index = 0
    while batch_size and index < len(shas):
        batch = shas[index : index + batch_size]
        try:
            lookups.update(query_commit_lookups(repo_path, batch))
        except SecondaryRateLimitError:
            raise
        except (RetriableServerError, requests.RequestException) as e:
            logger.warning(
                "GraphQL lookup of %s commits failed for %s: %s", len(batch), repo_path, e
            )
            if batch_size > MIN_COMMIT_LOOKUP_BATCH_SIZE:
                batch_size = max(batch_size // 2, MIN_COMMIT_LOOKUP_BATCH_SIZE)
                continue
        except GithubException as e:
            logger.warning("Using REST for commit lookups in %s: %s", repo_path, e)
            batch_size = 0
        index += len(batch)
    return lookups, batch_size


def get_all_commits(schema, repo_path, state, mdata, start_date):
    """
    https://developer.github.com/v3/repos/commits/#list-commits-on-a-repository
    """
    bookmark = get_bookmark(state, repo_path, "commits", "since", start_date)
    sync_start_time = singer.utils.now()
    if bookmark:
        query_string = "&since={}".format(bookmark)
    else:
        query_string = ""

    default_branch = get_default_branch(repo_path)
    previous_bookmark = bookmarks.get_bookmark(state, repo_path, "commits")
    batch_size = COMMIT_LOOKUP_BATCH_SIZE

    try:
        with metrics.record_counter("commits") as counter:
            for response in authed_get_all_pages(
                "commits",
                api_base_url + "/repos/{}/commits?sha={}&per_page=100{}".format(
                    repo_path, urllib.parse.quote(default_branch, safe=""), query_string
                ),
                raise_on_server_error=True,
            ):
                commits = response.json()
                if not isinstance(commits, list):
                    logger.warning("Expected list of commits but got %s, skipping", type(commits).__name__)
                    continue
                extraction_time = singer.utils.now()
                lookups, batch_size = get_commit_lookups(
                    repo_path, [commit["sha"] for commit in commits], batch_size
                )
                for commit in commits:
                    commit["_sdc_repository"] = repo_path
                    sha = commit.get("sha")
                    lookup = lookups.get(sha)
                    if lookup:
                        commit["pull_request_ids"] = lookup["pull_request_ids"]
                    else:
                        commit["pull_request_ids"] = get_commit_pull_request_ids(
                            repo_path, sha
                        )
                    if lookup:
                        commit["stats"] = lookup["stats"]
                    elif (repo_path, sha) in _commit_stats_cache:
                        commit["stats"] = _commit_stats_cache[(repo_path, sha)]
                    else:
                        for detail_response in authed_get_all_pages(
                            "commit_details",
                            api_base_url + "/repos/{}/commits/{}".format(repo_path, sha),
                        ):
                            detail = detail_response.json()
                            commit["stats"] = detail.get("stats")
                            _commit_stats_cache[(repo_path, sha)] = commit["stats"]
                            break
                    with singer.Transformer() as transformer:
                        rec = transformer.transform(
                            commit, schema, metadata=metadata.to_map(mdata)
                        )
                    add_insert_timestamp(rec)
                    write_record("commits", rec, time_extracted=extraction_time)
                    singer.write_bookmark(
                        state,
                        repo_path,
                        "commits",
                        {"since": singer.utils.strftime(sync_start_time)},
                    )
                    counter.increment()
    except RetriableServerError as e:
        # One repo's commits endpoint timing out / 5xx-ing for the whole retry
        # window should not throw away a multi-hour sync of every other stream.
        # Skip the repo and put its bookmark back where this run found it: the
        # per-record bookmark above is the sync's start time, so keeping it after
        # a mid-pagination failure would hide the pages we never fetched.
        logger.warning(
            "Skipping commits for %s after exhausting retries on GitHub server error: %s",
            repo_path,
            e,
        )
        if previous_bookmark is not None:
            singer.write_bookmark(state, repo_path, "commits", previous_bookmark)
        else:
            bookmarks.clear_bookmark(state, repo_path, "commits")

    return state


@keep_bookmarks_on_bad_gateway("issues")
def get_all_issues(schema, repo_path, state, mdata, start_date):
    """
    https://developer.github.com/v3/issues/#list-issues-for-a-repository
    """

    bookmark = get_bookmark(state, repo_path, "issues", "since", start_date)
    sync_start_time = singer.utils.now()
    if bookmark:
        query_string = "&since={}".format(bookmark)
    else:
        query_string = ""

    with metrics.record_counter("issues") as counter:
        for response in authed_get_all_pages(
            "issues",
            api_base_url + "/repos/{}/issues?state=all&sort=updated&direction=desc{}&per_page=100".format(
                repo_path, query_string
            ),
            raise_on_server_error=True,
        ):
            issues = response.json()
            if not isinstance(issues, list):
                logger.warning("Expected list of issues but got %s, skipping", type(issues).__name__)
                continue
            extraction_time = singer.utils.now()
            for issue in issues:
                issue["_sdc_repository"] = repo_path
                with singer.Transformer() as transformer:
                    rec = transformer.transform(
                        issue, schema, metadata=metadata.to_map(mdata)
                    )
                add_insert_timestamp(rec)
                write_record("issues", rec, time_extracted=extraction_time)
                singer.write_bookmark(
                    state,
                    repo_path,
                    "issues",
                    {"since": singer.utils.strftime(sync_start_time)},
                )
                counter.increment()
    return state


@keep_bookmarks_on_bad_gateway("comments")
def get_all_comments(schema, repo_path, state, mdata, start_date):
    """
    https://developer.github.com/v3/issues/comments/#list-comments-in-a-repository
    """

    bookmark = get_bookmark(state, repo_path, "comments", "since", start_date)
    sync_start_time = singer.utils.now()
    if bookmark:
        query_string = "&since={}".format(bookmark)
    else:
        query_string = ""

    with metrics.record_counter("comments") as counter:
        for response in authed_get_all_pages(
            "comments",
            api_base_url + "/repos/{}/issues/comments?sort=updated&direction=desc{}".format(
                repo_path, query_string
            ),
            raise_on_server_error=True,
        ):
            comments = response.json()
            if not isinstance(comments, list):
                logger.warning("Expected list of comments but got %s, skipping", type(comments).__name__)
                continue
            extraction_time = singer.utils.now()
            for comment in comments:
                comment["_sdc_repository"] = repo_path
                with singer.Transformer() as transformer:
                    rec = transformer.transform(
                        comment, schema, metadata=metadata.to_map(mdata)
                    )
                add_insert_timestamp(rec)
                write_record("comments", rec, time_extracted=extraction_time)
                singer.write_bookmark(
                    state,
                    repo_path,
                    "comments",
                    {"since": singer.utils.strftime(sync_start_time)},
                )
                counter.increment()
    return state


def get_all_stargazers(schema, repo_path, state, mdata, _start_date):
    """
    https://developer.github.com/v3/activity/starring/#list-stargazers
    """

    stargazers_headers = {"Accept": "application/vnd.github.v3.star+json"}

    with metrics.record_counter("stargazers") as counter:
        for response in authed_get_all_pages(
            "stargazers",
            api_base_url + "/repos/{}/stargazers".format(repo_path),
            stargazers_headers,
        ):
            stargazers = response.json()
            if not isinstance(stargazers, list):
                logger.warning("Expected list of stargazers but got %s, skipping", type(stargazers).__name__)
                continue
            extraction_time = singer.utils.now()
            for stargazer in stargazers:
                user_id = stargazer["user"]["id"]
                stargazer["_sdc_repository"] = repo_path
                with singer.Transformer() as transformer:
                    rec = transformer.transform(
                        stargazer, schema, metadata=metadata.to_map(mdata)
                    )
                rec["user_id"] = user_id
                add_insert_timestamp(rec)
                write_record("stargazers", rec, time_extracted=extraction_time)
                counter.increment()

    return state


def get_all_deployments(schema, repo_path, state, mdata, _start_date):
    """
    https://docs.github.com/en/rest/deployments/deployments?apiVersion=2022-11-28#list-deployments
    """

    deployments_headers = {"Accept": "application/vnd.github.v3.star+json"}

    with metrics.record_counter("deployments") as counter:
        for response in authed_get_all_pages(
            "deployments",
            api_base_url + "/repos/{}/deployments?per_page=100".format(repo_path),
            deployments_headers,
        ):
            deployments = response.json()
            if not isinstance(deployments, list):
                logger.warning("Expected list of deployments but got %s, skipping", type(deployments).__name__)
                continue
            extraction_time = singer.utils.now()
            for deployment in deployments:
                deployment["_sdc_repository"] = repo_path
                with singer.Transformer() as transformer:
                    rec = transformer.transform(
                        deployment, schema, metadata=metadata.to_map(mdata)
                    )
                add_insert_timestamp(rec)
                write_record("deployments", rec, time_extracted=extraction_time)
                counter.increment()

    return state


@keep_bookmarks_on_bad_gateway("workflow_runs")
def get_all_workflows(schemas, repo_path, state, mdata, start_date):
    """
    https://developer.github.com/v3/actions/workflows/#list-workflows
    """

    workflows_headers = {"Accept": "application/vnd.github.v3.json"}

    runs_bookmark_time = get_workflow_runs_bookmark_time(state, repo_path, start_date)
    runs_sync_started = singer.utils.now()
    workflow_ids = []

    already_counted = set()

    if schemas.get("workflow_run_jobs"):
        for run_id in get_child_retries(state, repo_path, WORKFLOW_RUN_JOBS_RETRY_KEY):
            if not sync_jobs_for_workflow_run(run_id, schemas, repo_path, state, mdata):
                already_counted.add((run_id, "workflow_run_jobs"))

    with metrics.record_counter("workflows") as counter:
        for response in authed_get_all_pages(
            "workflows",
            api_base_url + "/repos/{}/actions/workflows?sort=updated&direction=desc&per_page=100".format(repo_path),
            workflows_headers,
            raise_on_server_error=True,
        ):
            if not response:
                return state
            
            workflows = response.json()
            extraction_time = singer.utils.now()
            for workflow in workflows.get("workflows", []):
                workflow_ids.append(workflow["id"])
                workflow["_sdc_repository"] = repo_path
                with singer.Transformer() as transformer:
                    rec = transformer.transform(
                        workflow, schemas["workflows"], metadata=metadata.to_map(mdata["workflows"])
                    )
                add_insert_timestamp(rec)
                write_record("workflows", rec, time_extracted=extraction_time)
                counter.increment()

    if workflow_ids and schemas.get("workflow_runs"):
        unfinished = get_unfinished_run_ids(state, repo_path)
        for workflow_run in get_workflow_runs(
            workflow_ids,
            schemas,
            repo_path,
            state,
            mdata,
            runs_bookmark_time,
            already_counted,
            unfinished,
        ):
            write_record("workflow_runs", workflow_run, time_extracted=singer.utils.now())
        write_unfinished_run_ids(state, repo_path, unfinished)
        # Bookmark the moment this repo's sync STARTED, not finished: a run that
        # completed while we were paging is re-fetched next time (dedup'd on id)
        # rather than lost in the gap.
        singer.write_bookmark(
            state,
            repo_path,
            "workflow_runs",
            {"since": singer.utils.strftime(runs_sync_started)},
        )

    return state


def get_workflow_runs_bookmark_time(state, repo_path, start_date):
    """The repo-wide workflow_runs cutoff as a datetime, or 0 when unbounded."""
    bookmark_value = get_bookmark(
        state, repo_path, "workflow_runs", "since", start_date
    )
    if bookmark_value:
        return singer.utils.strptime_to_utc(bookmark_value)
    return 0


def get_workflow_runs(
    workflow_ids, schemas, repo_path, state, mdata, bookmark_time, already_counted, unfinished
):
    seen_run_ids = set()
    with metrics.record_counter("workflow_runs") as counter:
        for run in itertools.chain(
            list_workflow_runs(workflow_ids, repo_path, bookmark_time),
            load_unfinished_runs(repo_path, unfinished, seen_run_ids),
        ):
            if run["id"] in seen_run_ids:
                continue
            seen_run_ids.add(run["id"])
            just_finished = False
            if is_unfinished(run):
                unfinished.add(run["id"])
            elif run["id"] in unfinished:
                unfinished.discard(run["id"])
                just_finished = True
            if (
                bookmark_time
                and not just_finished
                and singer.utils.strptime_to_utc(run["updated_at"]) < bookmark_time
            ):
                continue
            yield build_workflow_run(run, schemas, repo_path, state, mdata, already_counted)
            counter.increment()


def get_unfinished_run_ids(state, repo_path):
    bookmark = bookmarks.get_bookmark(state, repo_path, UNFINISHED_WORKFLOW_RUNS_KEY) or {}
    return set(bookmark.get("ids", []))


def write_unfinished_run_ids(state, repo_path, run_ids):
    if run_ids:
        singer.write_bookmark(
            state, repo_path, UNFINISHED_WORKFLOW_RUNS_KEY, {"ids": sorted(run_ids)}
        )
    elif bookmarks.get_bookmark(state, repo_path, UNFINISHED_WORKFLOW_RUNS_KEY) is not None:
        bookmarks.clear_bookmark(state, repo_path, UNFINISHED_WORKFLOW_RUNS_KEY)


def is_unfinished(run):
    return (
        run.get("status", "completed") != "completed"
        and singer.utils.strptime_to_utc(run["created_at"])
        > singer.utils.now() - MAX_WORKFLOW_RUN_AGE
    )


def load_unfinished_runs(repo_path, unfinished, seen_run_ids):
    for run_id in sorted(unfinished - seen_run_ids):
        try:
            response = authed_get(
                "workflow_runs",
                api_base_url + "/repos/{}/actions/runs/{}".format(repo_path, run_id),
                WORKFLOW_RUNS_HEADERS,
            )
        except BadGatewayError as e:
            logger.warning(
                "Will check workflow run %s in %s again on the next run after repeated 502s: %s",
                run_id,
                repo_path,
                e,
            )
            continue
        if response.status_code == 200:
            yield response.json()
        elif response.status_code == 404:
            unfinished.discard(run_id)


def list_workflow_runs(workflow_ids, repo_path, bookmark_time):
    listed = 0
    total = 0
    for page in get_workflow_run_pages("/repos/{}/actions/runs".format(repo_path)):
        runs = page.get("workflow_runs", [])
        yield from runs
        listed += len(runs)
        total = page.get("total_count", 0)
        if is_before_lookback(runs, bookmark_time):
            return

    if listed >= total and total < MAX_LISTED_WORKFLOW_RUNS:
        return

    logger.info(
        "GitHub listed %s of %s workflow runs for %s, reading them per workflow",
        listed,
        total,
        repo_path,
    )
    for workflow_id in workflow_ids:
        for page in get_workflow_run_pages(
            "/repos/{}/actions/workflows/{}/runs".format(repo_path, workflow_id)
        ):
            runs = page.get("workflow_runs", [])
            yield from runs
            if is_before_lookback(runs, bookmark_time):
                break


def is_before_lookback(runs, bookmark_time):
    return bool(
        bookmark_time
        and runs
        and singer.utils.strptime_to_utc(runs[-1]["created_at"])
        < bookmark_time - WORKFLOW_RUNS_LOOKBACK
    )


def get_workflow_run_pages(path):
    for response in authed_get_all_pages(
        "workflow_runs",
        api_base_url + path + "?per_page=100",
        WORKFLOW_RUNS_HEADERS,
        raise_on_server_error=True,
        shrink_on_bad_gateway=True,
    ):
        yield response.json()


def build_workflow_run(run, schemas, repo_path, state, mdata, already_counted):
    if schemas.get("workflow_run_jobs"):
        sync_jobs_for_workflow_run(run["id"], schemas, repo_path, state, mdata, already_counted)
    run["_sdc_repository"] = repo_path
    actor = run.get("actor") or {}
    run["actor_id"] = actor.get("id")
    run["actor_login"] = actor.get("login")
    run["actor_type"] = actor.get("type")
    run["pull_request_ids"] = [pr["id"] for pr in (run.get("pull_requests") or []) if pr.get("id")]
    head_commit = run.get("head_commit") or {}
    run["head_commit_id"] = head_commit.get("id")
    run["head_commit_message"] = head_commit.get("message")
    run["head_commit_timestamp"] = head_commit.get("timestamp")
    timing = authed_get("workflow_run_details", f"{run['url']}/timing", WORKFLOW_RUNS_HEADERS)
    timing_json = timing.json()
    run["run_duration_ms"] = timing_json.get("run_duration_ms")
    billable = timing_json.get("billable") or {}
    run["ubuntu_run_duration_ms"] = (billable.get("UBUNTU") or {}).get("total_ms")
    run["windows_run_duration_ms"] = (billable.get("WINDOWS") or {}).get("total_ms")
    run["macos_run_duration_ms"] = (billable.get("MACOS") or {}).get("total_ms")
    add_insert_timestamp(run)
    with singer.Transformer() as transformer:
        return transformer.transform(
            run, schemas["workflow_runs"], metadata=metadata.to_map(mdata["workflow_runs"])
        )


def sync_jobs_for_workflow_run(run_id, schemas, repo_path, state, mdata, already_counted=()):
    complete = True
    try:
        for job in get_jobs_for_workflow_run(
            run_id, schemas["workflow_run_jobs"], repo_path, state, mdata["workflow_run_jobs"]
        ):
            write_record("workflow_run_jobs", job, time_extracted=singer.utils.now())
    except BadGatewayError as e:
        complete = False
        logger.warning(
            "Will retry workflow_run_jobs for run %s in %s on the next run after repeated 502s: %s",
            run_id,
            repo_path,
            e,
        )
    record_child_result(
        state,
        repo_path,
        WORKFLOW_RUN_JOBS_RETRY_KEY,
        run_id,
        run_id,
        "workflow_run_jobs",
        complete,
        already_counted,
    )
    return complete


def get_jobs_for_workflow_run(run_id, schema, repo_path, state, mdata):
    with metrics.record_counter("workflow_run_jobs") as counter:
        for response in authed_get_all_pages(
            "workflow_run_jobs",
            api_base_url + "/repos/{}/actions/runs/{}/jobs?sort=updated&direction=desc&per_page=100".format(
                repo_path, run_id
            ),
            raise_on_server_error=True,
            shrink_on_bad_gateway=True,
        ):
            jobs = response.json()
            for job in jobs.get("jobs", []):
                job["_sdc_repository"] = repo_path
                job_actor = job.get("actor") or {}
                job["actor_id"] = job_actor.get("id")
                job["actor_login"] = job_actor.get("login")
                job["actor_type"] = job_actor.get("type")
                add_insert_timestamp(job)
                with singer.Transformer() as transformer:
                    rec = transformer.transform(
                        job, schema, metadata=metadata.to_map(mdata)
                    )
                yield rec

                counter.increment()

        return state
    
def get_all_artifacts(schema, repo_path, state, mdata, start_date):
    """
    https://docs.github.com/en/rest/actions/artifacts?apiVersion=2022-11-28#list-artifacts-for-a-repository
    """

    artifacts_headers = {"Accept": "application/vnd.github.v3+json"}

    bookmark_value = get_bookmark(
        state, repo_path, "artifacts", "since", start_date
    )
    if bookmark_value:
        bookmark_time = singer.utils.strptime_to_utc(bookmark_value)
    else:
        bookmark_time = 0

    # Bookmark from when the sync started rather than when it finished, so
    # anything updated while we were paging is picked up on the next run.
    sync_start_time = singer.utils.now()

    try:
        with metrics.record_counter("artifacts") as counter:
            for response in authed_get_all_pages(
                "artifacts",
                api_base_url + "/repos/{}/actions/artifacts?per_page=100".format(repo_path),
                artifacts_headers,
                raise_on_server_error=True,
            ):
                artifacts = response.json()
                extraction_time = singer.utils.now()
                for artifact in artifacts.get("artifacts", []):
                    if (bookmark_time and singer.utils.strptime_to_utc(artifact.get("updated_at")) < bookmark_time):
                        continue

                    artifact["_sdc_repository"] = repo_path
                    artifact["workflow_run_id"] = artifact.get("workflow_run", {}).get("id")
                    with singer.Transformer() as transformer:
                        rec = transformer.transform(
                            artifact, schema, metadata=metadata.to_map(mdata)
                        )
                    add_insert_timestamp(rec)
                    write_record("artifacts", rec, time_extracted=extraction_time)
                    counter.increment()
    except RetriableServerError as e:
        # GitHub can return 5xx (incl. 502) for a single repo's artifacts
        # endpoint for days on end. Artifacts are a non-critical stream, so skip
        # this repo and leave its bookmark alone (so it's retried next run)
        # instead of failing the whole sync and losing every other stream's
        # progress, or bookmarking a truncated page set as complete.
        logger.warning(
            "Skipping artifacts for %s after exhausting retries on GitHub server error: %s",
            repo_path,
            e,
        )
        return state

    singer.write_bookmark(
        state,
        repo_path,
        "artifacts",
        {"since": singer.utils.strftime(sync_start_time)},
    )
    return state


def get_selected_streams(catalog):
    """
    Gets selected streams.  Checks schema's 'selected'
    first -- and then checks metadata, looking for an empty
    breadcrumb and mdata with a 'selected' entry
    """
    selected_streams = []
    for stream in catalog["streams"]:
        stream_metadata = stream["metadata"]
        if stream["schema"].get("selected", False):
            selected_streams.append(stream["tap_stream_id"])
        else:
            for entry in stream_metadata:
                # stream metadata will have empty breadcrumb
                if not entry["breadcrumb"] and entry["metadata"].get("selected", None):
                    selected_streams.append(stream["tap_stream_id"])

    return selected_streams


def get_stream_from_catalog(stream_id, catalog):
    for stream in catalog["streams"]:
        if stream["tap_stream_id"] == stream_id:
            return stream
    return None


# return the 'timeout'
def get_request_timeout():
    args = singer.utils.parse_args([])
    # get the value of request timeout from config
    config_request_timeout = args.config.get("request_timeout")

    # only return the timeout value if it is passed in the config and the value is not 0, "0" or ""
    if config_request_timeout and float(config_request_timeout):
        # return the timeout from config
        return float(config_request_timeout)

    # return default timeout
    return REQUEST_TIMEOUT

def _normalize_private_key(private_key):
    """Return a PEM private key, decoding it first if it was base64-encoded.

    A PEM key is multi-line, which is awkward to pass through env vars or JSON
    config, so it is commonly base64-encoded into a single line. A real PEM
    always contains the `-----BEGIN` header, so if that marker is absent we
    assume the value is base64 and decode it.
    """
    if isinstance(private_key, bytes):
        private_key = private_key.decode("utf-8")
    private_key = private_key.strip()

    if "-----BEGIN" in private_key:
        return private_key

    try:
        decoded = base64.b64decode(private_key, validate=True).decode("utf-8")
    except (binascii.Error, ValueError, UnicodeDecodeError) as exc:
        raise ValueError(
            "private_key is neither a PEM key (missing '-----BEGIN' header) "
            "nor valid base64-encoded PEM"
        ) from exc

    if "-----BEGIN" not in decoded:
        raise ValueError(
            "base64-decoded private_key does not contain a PEM '-----BEGIN' header"
        )
    return decoded


def get_app_jwt(config):
    """Mint a short-lived JWT signed with the GitHub App's private key.

    This authenticates *as the app itself* (not an installation) and is what
    GitHub requires to list installations and to mint installation access
    tokens. Requires only `app_id` and `private_key` in the config.
    """
    private_key = _normalize_private_key(config["private_key"])
    # GitHub expects `iss` to be the numeric App ID as a string/int; coerce so a
    # quoted or padded env value still signs a valid token.
    app_id = str(config["app_id"]).strip()

    now = int(datetime.now().timestamp())

    payload = {"iat": now - 60, "exp": now + (10 * 60), "iss": app_id}

    return jwt.encode(payload, private_key, algorithm="RS256")


def get_installation_token(config, installation_id):
    """Exchange the app JWT for an installation access token.

    Installation tokens are scoped to a single installation (one org/account)
    and expire after ~1 hour, so they are minted right before they are used.

    Returns a `(token, expires_at)` tuple where `expires_at` is GitHub's raw
    ISO-8601 expiry string (e.g. "2024-01-01T12:00:00Z").
    """
    jwt_token = get_app_jwt(config)

    url = f"{api_base_url}/app/installations/{installation_id}/access_tokens"

    header = {
        "Accept": "application/vnd.github+json",
        "Authorization": f"Bearer {jwt_token}",
    }

    response = requests.post(url, headers=header, timeout=get_request_timeout())
    response.raise_for_status()
    body = response.json()
    return body["token"], body.get("expires_at")


def _installation_token_expiry(expires_at):
    """Convert GitHub's `expires_at` into a margin-adjusted, comparable ISO ts.

    Returns a tz-aware ISO string matching `datetime.now(pytz.UTC).isoformat()`
    so the string comparison in `refresh_token_if_expired` is reliable, backed
    off 5 minutes so a token is never used right up to the moment it lapses.
    Returns None when GitHub omits `expires_at` (then no refresh is attempted).
    """
    if not expires_at:
        return None
    expiry = datetime.strptime(expires_at, "%Y-%m-%dT%H:%M:%SZ").replace(
        tzinfo=pytz.UTC
    )
    return (expiry - timedelta(minutes=5)).isoformat()


def _arm_app_token_refresh(config, installation_id):
    """Mint an installation token and arm `refresh_token_if_expired` to re-mint.

    Stores the credentials/expiry needed to transparently re-mint the token
    when it goes stale mid-sync, and returns the freshly minted token string.
    """
    global is_app_token, app_config, app_installation_id, access_token_expires_at
    token, expires_at = get_installation_token(config, installation_id)
    is_app_token = True
    app_config = config
    app_installation_id = installation_id
    access_token_expires_at = _installation_token_expiry(expires_at)
    return token


def get_jwt_token(config):
    # Mint an installation token for the single installation_id in the config.
    token, _ = get_installation_token(config, config["installation_id"])
    return token


def list_app_installations(config):
    """List every installation of the GitHub App (paginated).

    Authenticates with the app JWT and returns a list of
    {"id": <installation_id>, "account": <login>} dicts.

    Docs: https://docs.github.com/en/rest/apps/apps#list-installations-for-the-authenticated-app
    """
    jwt_token = get_app_jwt(config)
    headers = {
        "Accept": "application/vnd.github+json",
        "Authorization": f"Bearer {jwt_token}",
    }

    installations = []
    url = f"{api_base_url}/app/installations?per_page=100"
    while url:
        resp = requests.get(url, headers=headers, timeout=get_request_timeout())
        resp.raise_for_status()
        page = resp.json()
        if not isinstance(page, list):
            logger.warning("Expected list of app installations but got %s, skipping", type(page).__name__)
            page = []
        for inst in page:
            account = inst.get("account") or {}
            installations.append(
                {
                    "id": inst["id"],
                    "account": account.get("login"),
                    "account_type": account.get("type"),
                }
            )
        url = resp.links.get("next", {}).get("url")

    return installations


def list_installation_repos(token):
    """List every repository an installation can access (paginated).

    Uses the installation access token (not the app JWT) and returns a list of
    `owner/name` full names.

    Docs: https://docs.github.com/en/rest/apps/installations#list-repositories-accessible-to-the-app-installation
    """
    headers = {
        "Accept": "application/vnd.github+json",
        "Authorization": "token " + token,
    }

    repos = []
    url = f"{api_base_url}/installation/repositories?per_page=100"
    while url:
        resp = requests.get(url, headers=headers, timeout=get_request_timeout())
        resp.raise_for_status()
        data = resp.json()
        for repo in data.get("repositories", []):
            repos.append(repo["full_name"])
        url = resp.links.get("next", {}).get("url")

    return repos


def refresh_oauth_token(config):
    """
    Refreshes the OAuth access token using the refresh token
    and updates the config file with the new tokens.

    Args:
        config (dict): The current configuration with refresh_token

    Returns:
        dict: Updated config with new access_token and refresh_token
    """
    global access_token_expires_at
    global refresh_token_expires_at
    if "refresh_token" not in config:
        logger.error("No refresh token found in config, cannot refresh access token")
        raise BadCredentialsException("No refresh token found in config")

    logger.info("Refreshing OAuth access token")

    token_url = "https://github.com/login/oauth/access_token"

    data = {
        "client_id": config["client_id"],
        "client_secret": config["client_secret"],
        "refresh_token": config["refresh_token"],
        "grant_type": "refresh_token",
    }

    headers = {"Accept": "application/json"}

    try:
        response = requests.post(token_url, data=data, headers=headers)
        response.raise_for_status()
        token_data = response.json()

        config["access_token"] = token_data["access_token"]
        now = datetime.now(pytz.UTC)
        if "expires_in" in token_data:
            config["access_token_expires_at"] = (
                now + timedelta(seconds=token_data["expires_in"] - 60)
            ).strftime("%Y-%m-%dT%H:%M:%S.000Z")
            access_token_expires_at = config["access_token_expires_at"]
        if "refresh_token_expires_in" in token_data:
            config["refresh_token_expires_at"] = (
                now + timedelta(seconds=token_data["refresh_token_expires_in"] - 60)
            ).strftime("%Y-%m-%dT%H:%M:%S.000Z")
            refresh_token_expires_at = config["refresh_token_expires_at"]
        if "refresh_token" in token_data:
            config["refresh_token"] = token_data["refresh_token"]
        save_config(config)

        session.headers["Authorization"] = "Bearer " + config["access_token"]

        logger.info("Successfully refreshed OAuth access token")
        return config

    except requests.exceptions.RequestException as e:
        logger.error(f"Failed to refresh OAuth token: {str(e)}")
        raise BadCredentialsException(f"Failed to refresh OAuth token: {str(e)}")


def save_config(config):
    """
    Saves the updated config back to the config file.

    Args:
        config (dict): The updated configuration
    """
    try:
        with open(config_path, "w") as f:
            json.dump(config, f, indent=4)
        logger.info(f"Updated config saved to {config_path}")
    except Exception as e:
        logger.warning(f"Failed to save updated config: {str(e)}")


SYNC_FUNCTIONS = {
    "commits": get_all_commits,
    "comments": get_all_comments,
    "issues": get_all_issues,
    "assignees": get_all_assignees,
    "collaborators": get_all_collaborators,
    "pull_requests": get_all_pull_requests,
    "releases": get_all_releases,
    "stargazers": get_all_stargazers,
    "events": get_all_events,
    "issue_events": get_all_issue_events,
    "issue_milestones": get_all_issue_milestones,
    "issue_labels": get_all_issue_labels,
    "projects": get_all_projects,
    "commit_comments": get_all_commit_comments,
    "teams": get_all_teams,
    "organizations": get_all_organizations,
    "deployments": get_all_deployments,
    "workflows": get_all_workflows,
    "artifacts": get_all_artifacts,
    COPILOT_USER_METRICS_STREAM: get_copilot_user_metrics_1_day,
}

SUB_STREAMS = {
    "pull_requests": [
        "reviews",
        "review_comments",
        "pr_commits",
        "pull_request_details",
        "pull_request_files",
    ],
    "projects": ["project_cards", "project_columns"],
    "teams": ["team_members", "team_memberships"],
    "organizations": ["organization_members", "organization_outside_collaborators"],
    "workflows": ["workflow_runs", "workflow_run_jobs"],
}

LAST_SYNCED_REPOSITORY_KEY = "last_synced_repository"
STREAM_CHECKPOINT_SECONDS = 60

RUN_ONCE_STREAMS = {
    "teams",
    "organizations",
    COPILOT_USER_METRICS_STREAM,
}

# Tracks which stream schemas have already been emitted so each SCHEMA message
# is written at most once per process, rather than once per repo (and once per
# installation in the GitHub App path).
_schemas_written = set()


def do_sync(config, state, catalog, skip_state_init=False):
    access_token = config["access_token"]
    if config["is_jwt_token"]:
        session.headers.update({"authorization": "token " + access_token})
    else:
        session.headers.update({"Authorization": "Bearer " + access_token})

    start_date = config["start_date"] if "start_date" in config else None
    # get selected streams, make sure stream dependencies are met
    selected_stream_ids = get_selected_streams(catalog)
    validate_dependencies(selected_stream_ids)

    # When called per-installation by do_sync_all_installations, the caller has
    # already translated/written state once across the full repo set, so just
    # resolve this installation's repos and skip re-initialising state (which
    # would otherwise drop other installations' bookmarks).
    if skip_state_init:
        if config.get("repository") or config.get("repositories"):
            repositories = extract_repos_from_config(config)
        else:
            repositories = [None]
    else:
        # Enterprise Copilot jobs are not repository-scoped. If repositories are
        # not provided, only allow the enterprise Copilot pathway to run once
        # with `repo=None`. Org Copilot metrics should come through the regular
        # VCS connector config, which includes repository config.
        has_repo_config = bool(config.get("repository")) or any(
            isinstance(repo_obj, dict) and bool(repo_obj.get("repository"))
            for repo_obj in (config.get("repositories") or []) # check against {repositories: [{repository: "org/repo"}]}
        )
        if not has_repo_config:
            if not enterprise_slug:
                raise ValueError(
                    "Config does not contain 'repository' or 'repositories' keys. Repository-less Copilot runs require enterprise_slug."
                )
            repositories = [None]
            singer.write_state(state)
        else:
            repositories = extract_repos_from_config(config)
            state = translate_state(state, catalog, repositories)
            singer.write_state(state)

    resume_index = resume_repository_index(config, state, repositories)
    if resume_index:
        logger.info(
            "Resuming after repository %s; skipping %s finished repositories",
            repositories[resume_index - 1],
            resume_index,
        )

    # pylint: disable=too-many-nested-blocks
    for index, repo in enumerate(repositories):
        if index < resume_index:
            continue
        if repo:
            logger.info("Starting sync of repository: %s", repo)

        for stream in catalog["streams"]:
            stream_id = stream["tap_stream_id"]
            stream_schema = stream["schema"]
            mdata = stream["metadata"]

            # if it is a "sub_stream", it will be sync'd by its parent
            if not SYNC_FUNCTIONS.get(stream_id):
                continue

            if index > 0 and stream_id in RUN_ONCE_STREAMS:
                # these streams only need to be run once, not per repo
                continue

            if repo is None:
                if stream_id in RUN_ONCE_STREAMS:
                    if stream_id == COPILOT_USER_METRICS_STREAM and not enterprise_slug:
                        continue
                else:
                    continue

            # if stream is selected, write schema and sync
            if stream_id in selected_stream_ids:
                if stream_id not in _schemas_written:
                    singer.write_schema(stream_id, stream_schema, stream["key_properties"])
                    _schemas_written.add(stream_id)

                # get sync function and any sub streams
                sync_func = SYNC_FUNCTIONS[stream_id]
                sub_stream_ids = SUB_STREAMS.get(stream_id, None)
                stream_started_at = time.monotonic()

                # sync stream
                if not sub_stream_ids:
                    state = sync_func(stream_schema, repo, state, mdata, start_date)

                # handle streams with sub streams
                else:
                    stream_schemas = {stream_id: stream_schema}
                    stream_mdata = {stream_id: mdata}

                    # get and write selected sub stream schemas
                    for sub_stream_id in sub_stream_ids:
                        if sub_stream_id in selected_stream_ids:
                            sub_stream = get_stream_from_catalog(sub_stream_id, catalog)
                            stream_schemas[sub_stream_id] = sub_stream["schema"]
                            stream_mdata[sub_stream_id] = sub_stream["metadata"]
                            if sub_stream_id not in _schemas_written:
                                singer.write_schema(
                                    sub_stream_id,
                                    sub_stream["schema"],
                                    sub_stream["key_properties"],
                                )
                                _schemas_written.add(sub_stream_id)

                    # sync stream and it's sub streams
                    state = sync_func(
                        stream_schemas, repo, state, stream_mdata, start_date
                    )

                if time.monotonic() - stream_started_at >= STREAM_CHECKPOINT_SECONDS:
                    singer.write_state(state)

        if repo:
            state[LAST_SYNCED_REPOSITORY_KEY] = repo

        # Emit state once per repo, plus after any stream that ran for at least
        # STREAM_CHECKPOINT_SECONDS, rather than after every stream. The state
        # dict accumulates a bookmark for every (repo, stream) pair and only
        # grows, so writing it inside the stream loop re-serialised the whole
        # (ever-growing) map N*S times, producing quadratic output. Per-repo
        # writes keep crash-safety at repo granularity while cutting the number
        # of STATE messages by a factor of the selected-stream count.
        singer.write_state(state)

    if state.pop(LAST_SYNCED_REPOSITORY_KEY, None):
        singer.write_state(state)

    return state


def resume_repository_index(config, state, repositories):
    if not config.get("resume_from_last_repository"):
        return 0
    last_repository = (state or {}).get(LAST_SYNCED_REPOSITORY_KEY)
    if last_repository not in repositories:
        return 0
    return repositories.index(last_repository) + 1


def do_sync_all_installations(config, state, catalog):
    """Discover every installation of the GitHub App and sync all of their repos.

    Triggered when the config provides `app_id` + `private_key` but no
    `installation_id`. For each installation we mint a scoped installation token
    and enumerate the repositories it can access, then run the regular per-repo
    sync against that installation.
    """
    global organization

    installations = list_app_installations(config)
    logger.info("GitHub App is installed on %d installation(s)", len(installations))

    # Gather each installation's repos up front so state can be translated once
    # across the full repo set. translate_state rebuilds state for only the
    # repos it is handed, so translating per-installation would drop the
    # bookmarks of every other installation.
    plan = []
    all_repos = []
    for inst in installations:
        token, _ = get_installation_token(config, inst["id"])
        repos = list_installation_repos(token)
        logger.info(
            "Installation id=%s account=%s type=%s: %d repositories",
            inst["id"],
            inst["account"],
            inst["account_type"],
            len(repos),
        )
        if not repos and inst["account_type"] != "Organization":
            continue
        plan.append((inst, repos))
        all_repos.extend(repos)

    if all_repos:
        state = translate_state(state, catalog, all_repos)
        singer.write_state(state)

    for inst, repos in plan:
        if inst["account_type"] == "Organization":
            organization = inst["account"]
        else:
            organization = None
        logger.info(
            "Starting sync for installation account=%s (%d repos)",
            inst["account"],
            len(repos),
        )
        # Mint a fresh installation token right before syncing so it does not
        # expire while earlier installations are still being processed, and arm
        # the refresh machinery to re-mint it if this installation's sync runs
        # long enough to outlive the ~1h token lifetime.
        install_config = dict(config)
        install_config["access_token"] = _arm_app_token_refresh(config, inst["id"])
        install_config["is_jwt_token"] = True
        if repos:
            install_config["repository"] = " ".join(repos)
        state = do_sync(install_config, state, catalog, skip_state_init=True)

    return state


@singer.utils.handle_top_exception(logger)
def main():
    global access_token_expires_at
    global refresh_token_expires_at
    global config_path
    global organization
    global enterprise_slug
    global is_nango_token
    global nango_provider_config_key
    global nango_token_type
    global api_base_url

    # Store config path for later use
    parser = argparse.ArgumentParser()
    parser.add_argument("--config", type=str, default="config.json")
    path_args, unknown = parser.parse_known_args()
    config_path = path_args.config

    args = singer.utils.parse_args(REQUIRED_CONFIG_KEYS)

    args.config["is_jwt_token"] = False

    # Allow GitHub App credentials to be supplied via environment variables as a
    # fallback when not present in the config file (mirrors GITHUB_ACCESS_TOKEN).
    if not args.config.get("app_id") and os.getenv("GITHUB_APP_ID"):
        args.config["app_id"] = os.getenv("GITHUB_APP_ID")
    if not args.config.get("private_key") and os.getenv("GITHUB_PRIVATE_KEY"):
        args.config["private_key"] = os.getenv("GITHUB_PRIVATE_KEY")

    # `organization` is optional: in multi-installation discovery mode it is set
    # per installation from the installation's account login.
    organization = args.config.get("organization")
    enterprise_slug = args.config.get("enterprise_slug")
    access_token_expires_at = args.config.get("access_token_expires_at")
    refresh_token_expires_at = args.config.get("refresh_token_expires_at")
    # Self-hosted GitHub Enterprise Server: point all requests at the
    # `{base_url}/api/v3` REST API instead of api.github.com.
    self_hosted = str(args.config.get("self_hosted", "")).strip().lower() in (
        "yes",
        "true",
        "1",
    )
    base_url = args.config.get("base_url") or os.getenv("GITHUB_BASE_URL")
    if self_hosted and base_url:
        api_base_url = base_url.rstrip("/") + "/api/v3"
        logger.info(f"Self-hosted GitHub Enterprise; using API base {api_base_url}")

    nango_connection_id = args.config.get("nango_connection_id")
    nango_secret_key = args.config.get("nango_secret_key")

    if nango_connection_id and nango_secret_key:
        # Self-hosted connections authenticate with a personal access token
        # (github-pat); cloud connections use the GitHub App OAuth integration.
        nango_provider_config_key = "github-pat" if self_hosted else "github-app-oauth"
        # "user" authenticates with the authorising user's token instead of the
        # installation token, so a long backfill has its own rate-limit quota.
        nango_token_type = args.config.get("nango_token_type") or "app"
        args.config, access_token_expires_at = refresh_nango_token(
            args.config, nango_provider_config_key, nango_token_type
        )
        is_nango_token = True
        refresh_token_expires_at = None
        if access_token_expires_at:
            # set to 20 minutes before actual expiry to avoid Nango frontend edge case, refreshing token automatically within 15 minutes of expiring
            access_token_expires_at = (
                parse_nango_expires_at(access_token_expires_at)
                - NANGO_EXPIRY_MARGIN
            ).strftime("%Y-%m-%dT%H:%M:%SZ")
            logger.info(
                f"Refreshed Nango access token, expires at {access_token_expires_at}"
            )
        else:
            # API key connections (github-pat) and non-expiring GitHub App user
            # tokens need no refresh.
            logger.info(
                "Retrieved Nango %s token (no expiry)",
                "user" if nango_token_type == "user" else "personal access",
            )

    # Multi-installation discovery mode: with only `app_id` + `private_key` (no
    # `installation_id`), authenticate as the app, enumerate every installation,
    # and sync all repositories of each one with its own scoped token.
    discover_installations = (
        not args.config.get("access_token")
        and "app_id" in args.config
        and "private_key" in args.config
        and not args.config.get("installation_id")
    )

    if discover_installations:
        if args.discover:
            do_discover(args.config)
        else:
            catalog = args.properties if args.properties else get_catalog()
            do_sync_all_installations(args.config, args.state, catalog)
        return

    if not args.config.get("access_token"):
        if (
            "app_id" in args.config
            and "private_key" in args.config
            and args.config.get("installation_id")
        ):
            args.config["access_token"] = _arm_app_token_refresh(
                args.config, args.config["installation_id"]
            )
            args.config["is_jwt_token"] = True
        elif (
            "refresh_token" in args.config
            and "client_id" in args.config
            and "client_secret" in args.config
        ):
            args.config = refresh_oauth_token(args.config)
        elif os.getenv("GITHUB_ACCESS_TOKEN") is not None:
            args.config["access_token"] = os.getenv("GITHUB_ACCESS_TOKEN")
        else:
            raise BadCredentialsException(
                "No valid authentication method provided. Either provide an access_token, or app credentials, or OAuth credentials with refresh token."
            )

    if args.discover:
        do_discover(args.config)
    else:
        catalog = args.properties if args.properties else get_catalog()

        do_sync(args.config, args.state, catalog)


if __name__ == "__main__":
    main()
