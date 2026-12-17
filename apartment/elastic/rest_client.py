import hashlib
import json
import logging
import threading
import time
from typing import Any, Dict, Optional
from urllib.parse import urljoin, urlparse

import requests
from django.conf import settings
from django.core.cache import cache

_logger = logging.getLogger(__name__)


# TODO: implement access token caching and refresh from database
class DrupalSearchClient:
    def __init__(self):
        self._access_token: Optional[str] = None
        self._token_expires_at: float = 0.0
        # One token request at a time: each takes about a second in Drupal,
        # and parallel apartment fetches would otherwise all request one.
        self._token_lock = threading.Lock()

    @staticmethod
    def _build_safe_url(base_url: str, path: str) -> str:
        """
        Build a safe URL from a configured base URL and a relative path.

        Protects against path traversal and scheme/netloc injection.
        """
        if path is None:
            raise ValueError("Path must be a non-empty string.")
        if not isinstance(path, str):
            raise ValueError("Path must be a string.")

        candidate = path.strip()
        if not candidate:
            raise ValueError("Path must be a non-empty string.")

        # Block absolute URLs and network-path references.
        if "://" in candidate or candidate.startswith("//"):
            raise ValueError("Absolute URLs are not allowed.")

        # Normalize and validate segments to prevent traversal.
        segments = [seg for seg in candidate.split("/") if seg != ""]
        if any(seg in {".", ".."} for seg in segments):
            raise ValueError("Path traversal segments are not allowed.")

        base = base_url.rstrip("/") + "/"
        full = urljoin(base, "/".join(segments))

        base_parsed = urlparse(base)
        full_parsed = urlparse(full)
        if (base_parsed.scheme, base_parsed.netloc) != (
            full_parsed.scheme,
            full_parsed.netloc,
        ):
            raise ValueError("Resolved URL escaped configured base URL.")

        return full

    def _get_access_token(self) -> Optional[str]:
        token_url = settings.DRUPAL_SEARCH_API_TOKEN_URL
        client_id = settings.DRUPAL_SEARCH_API_CLIENT_ID
        client_secret = settings.DRUPAL_SEARCH_API_CLIENT_SECRET

        if not token_url or not client_id or not client_secret:
            return None

        if self._access_token and time.time() < self._token_expires_at:
            return self._access_token

        with self._token_lock:
            # Another thread may have fetched a token while this one waited.
            now = time.time()
            if self._access_token and now < self._token_expires_at:
                return self._access_token

            headers = {"Content-Type": "application/x-www-form-urlencoded"}
            data = {
                "grant_type": "client_credentials",
                "client_id": client_id,
                "client_secret": client_secret,
                "scope": "rest_client",
            }

            response = requests.post(
                token_url,
                data=data,
                headers=headers,
                timeout=settings.DRUPAL_SEARCH_API_TIMEOUT,
                verify=settings.DRUPAL_SEARCH_API_VERIFY_SSL,
            )
            response.raise_for_status()
            payload = response.json()
            token = payload.get("access_token")
            if not token:
                raise ValueError("OAuth token response missing access_token")
            expires_in = int(payload.get("expires_in", 3600))
            self._access_token = token
            # Refresh a bit early to avoid edge timing failures.
            self._token_expires_at = now + max(expires_in - 30, 0)
            return token

    def get(
        self,
        path: str,
        params: Optional[Dict[str, Any]] = None,
        timeout: Optional[int] = None,
    ) -> Dict:
        base_url = settings.DRUPAL_SEARCH_API_BASE_URL.rstrip("/")
        url = self._build_safe_url(base_url, path)
        request_params: Dict[str, Any] = dict(params or {})
        request_params = self._normalize_pagination_params(request_params)

        cache_seconds = getattr(settings, "DRUPAL_SEARCH_API_GET_CACHE_SECONDS", 0)
        cache_key: Optional[str] = None
        if cache_seconds and cache_seconds > 0:
            key_payload = {
                "url": url,
                "params": request_params,
                "language": settings.LANGUAGE_CODE,
            }
            digest = hashlib.sha256(
                json.dumps(key_payload, sort_keys=True, default=str).encode("utf-8")
            ).hexdigest()
            cache_key = f"drupal_search:get:v1:{digest}"
            cached = cache.get(cache_key)
            if cached is not None:
                return cached

        headers = {
            "Accept": "application/json",
            "Accept-Language": settings.LANGUAGE_CODE,
        }
        token = self._get_access_token()
        if token:
            headers["Authorization"] = f"Bearer {token}"

        request_timeout = (
            timeout if timeout is not None else settings.DRUPAL_SEARCH_API_TIMEOUT
        )

        import logging

        _logger = logging.getLogger(__name__)
        _logger.debug(
            "DrupalSearchClient GET request: url=%s, params=%s, headers=%s, timeout=%s",
            url,
            request_params,
            {k: v for k, v in headers.items() if k != "Authorization"},
            request_timeout,
        )

        response = requests.get(
            url,
            params=request_params,
            headers=headers,
            timeout=request_timeout,
            verify=settings.DRUPAL_SEARCH_API_VERIFY_SSL,
        )

        if response.status_code >= 400:
            _logger.error(
                "Drupal search API request failed",
            )
        response.raise_for_status()
        payload = response.json()
        if cache_key is not None:
            cache.set(cache_key, payload, timeout=cache_seconds)
        return payload

    def _normalize_pagination_params(self, params: Dict[str, Any]) -> Dict[str, Any]:
        """
        Map Django-style limit/offset onto Drupal search query params.

        Drupal getPaginationWithPage uses `from` when present. Converting
        offset to `page` with the requested size repeats or skips hits when
        the server caps size below that request (apartments max is 250).
        """
        size_value = params.pop("limit", None)
        if size_value is not None and "size" not in params:
            params["size"] = size_value

        if "page" in params:
            params.pop("offset", None)
            return params

        offset_value = params.pop("offset", None)
        if offset_value is None:
            return params

        if "from" not in params:
            params["from"] = offset_value
        return params
