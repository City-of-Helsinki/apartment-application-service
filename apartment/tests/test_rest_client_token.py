"""
Tests for DrupalSearchClient OAuth token caching under concurrency.

- Concurrent callers on a cold client trigger a single token request
- Cached unexpired tokens are reused; expired tokens are refreshed once
- Token request errors reach every caller and later calls retry
"""

import threading
import time
from unittest.mock import Mock, patch

import pytest
import requests
from django.test import override_settings

from apartment.elastic.rest_client import DrupalSearchClient

THREAD_COUNT = 8

TOKEN_SETTINGS = {
    "DRUPAL_SEARCH_API_TOKEN_URL": "http://drupal.test/oauth/token",
    "DRUPAL_SEARCH_API_CLIENT_ID": "example_client_id",
    "DRUPAL_SEARCH_API_CLIENT_SECRET": "example_client_secret",
    "DRUPAL_SEARCH_API_TIMEOUT": 1,
    "DRUPAL_SEARCH_API_VERIFY_SSL": True,
}


def _token_response(token: str = "tok") -> Mock:
    """
    Build a successful OAuth token response.

            Parameters:
                    token (str): Access token to return

            Returns:
                    response (Mock): Response with raise_for_status and json
    """
    response = Mock()
    response.raise_for_status.return_value = None
    response.json.return_value = {"access_token": token, "expires_in": 300}
    return response


def _slow_token_post(*args, **kwargs) -> Mock:
    """
    Fake requests.post that is slow enough for callers to overlap.

            Returns:
                    response (Mock): Successful token response
    """
    time.sleep(0.2)
    return _token_response()


def _failing_token_post(*args, **kwargs):
    """
    Fake requests.post that fails like an HTTP error from the token endpoint.

            Raises:
                    requests.HTTPError: Always
    """
    time.sleep(0.05)
    raise requests.HTTPError("token endpoint unavailable")


def _call_concurrently(client: DrupalSearchClient) -> list:
    """
    Call _get_access_token from several threads released at the same moment.

            Parameters:
                    client (DrupalSearchClient): Client shared by all threads

            Returns:
                    outcomes (list): Token or raised exception for each thread
    """
    barrier = threading.Barrier(THREAD_COUNT)
    outcomes = [None] * THREAD_COUNT

    def worker(index: int):
        """Wait for all threads, then fetch a token and record the outcome."""
        barrier.wait()
        try:
            outcomes[index] = client._get_access_token()
        except Exception as error:  # noqa: B902
            outcomes[index] = error

    threads = [
        threading.Thread(target=worker, args=(index,)) for index in range(THREAD_COUNT)
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=10)
    return outcomes


@override_settings(**TOKEN_SETTINGS)
def test_concurrent_token_requests_fetch_token_once():
    """
    - Eight threads call _get_access_token on one fresh client at once
    - Token endpoint is slow, so the callers overlap
    - Expects one token request and "tok" for every thread
    """
    client = DrupalSearchClient()

    with patch.object(requests, "post", side_effect=_slow_token_post) as post:
        outcomes = _call_concurrently(client)

    assert post.call_count == 1
    assert outcomes == ["tok"] * THREAD_COUNT


@override_settings(**TOKEN_SETTINGS)
def test_cached_unexpired_token_makes_no_request():
    """
    - Client already holds a token that expires in the future
    - Expects the cached token and no token request
    """
    client = DrupalSearchClient()
    client._access_token = "cached"
    client._token_expires_at = time.time() + 300

    with patch.object(requests, "post", side_effect=_slow_token_post) as post:
        token = client._get_access_token()

    assert token == "cached"
    assert post.call_count == 0


@override_settings(**TOKEN_SETTINGS)
def test_expired_token_is_refreshed_once():
    """
    - Client holds a token whose expiry is in the past
    - Two sequential calls follow
    - Expects one token request and the new token from both calls
    """
    client = DrupalSearchClient()
    client._access_token = "stale"
    client._token_expires_at = time.time() - 1

    with patch.object(
        requests, "post", side_effect=lambda *a, **k: _token_response()
    ) as post:
        first = client._get_access_token()
        second = client._get_access_token()

    assert first == "tok"
    assert second == "tok"
    assert post.call_count == 1


@override_settings(**TOKEN_SETTINGS)
def test_token_request_error_reaches_all_callers_and_later_call_retries():
    """
    - Token endpoint raises requests.HTTPError for concurrent callers
    - Expects every thread to see HTTPError and no token to be cached
    - A later call with a working endpoint requests a token again
    """
    client = DrupalSearchClient()

    with patch.object(requests, "post", side_effect=_failing_token_post):
        outcomes = _call_concurrently(client)

    assert all(isinstance(outcome, requests.HTTPError) for outcome in outcomes)

    with patch.object(
        requests, "post", side_effect=lambda *a, **k: _token_response()
    ) as post:
        token = client._get_access_token()

    assert token == "tok"
    assert post.call_count == 1


@pytest.mark.parametrize(
    "missing_setting",
    [
        "DRUPAL_SEARCH_API_TOKEN_URL",
        "DRUPAL_SEARCH_API_CLIENT_ID",
        "DRUPAL_SEARCH_API_CLIENT_SECRET",
    ],
)
def test_token_not_requested_without_credentials(missing_setting):
    """
    - One of the token URL, client id or client secret is empty
    - Expects None and no token request
    """
    with override_settings(**{**TOKEN_SETTINGS, missing_setting: ""}):
        client = DrupalSearchClient()
        with patch.object(requests, "post") as post:
            token = client._get_access_token()

    assert token is None
    assert post.call_count == 0
