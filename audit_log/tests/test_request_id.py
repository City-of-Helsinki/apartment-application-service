from uuid import UUID

import pytest
from django.conf import settings
from django.urls import reverse
from logger_extra.logger_context import logger_context
from resilient_logger.models import ResilientLogEntry
from resilient_logger.sources.resilient_log_source_entry import ResilientLogSourceEntry

from audit_log import audit_logging
from audit_log.enums import Operation
from users.masking import mask_uuid
from users.tests.utils import _create_token

X_REQUEST_ID_MIDDLEWARE = "logger_extra.middleware.XRequestIdMiddleware"


def _get_own_profile(api_client, profile, **extra):
    """
    Authenticate as the profile owner and GET its detail (writes a READ entry).

            Parameters:
                    api_client (APIClient): DRF test client
                    profile (Profile): Profile to authenticate as and read
                    **extra: Extra request META, e.g. HTTP_X_REQUEST_ID

            Returns:
                    response (Response): The API response
    """
    api_client.credentials(HTTP_AUTHORIZATION=f"Bearer {_create_token(profile)}")
    return api_client.get(_profile_detail_url(profile), **extra)


def _profile_detail_url(profile):
    """
    Return the profile detail URL for the given profile.

            Parameters:
                    profile (Profile): Profile whose pk may be a str (fixture id)

            Returns:
                    url (str): Masked profile detail URL
    """
    return reverse("users:profile-detail", args=(mask_uuid(UUID(str(profile.pk))),))


def _assert_uuid4(value):
    """
    Assert that the value is a canonical UUID4 string.

            Parameters:
                    value (str): Value to check
    """
    assert str(UUID(value, version=4)) == value


def test_x_request_id_middleware_is_first():
    """
    - XRequestIdMiddleware is the first MIDDLEWARE entry
    - logger_extra is in INSTALLED_APPS
    """
    assert settings.MIDDLEWARE[0] == X_REQUEST_ID_MIDDLEWARE
    assert "logger_extra" in settings.INSTALLED_APPS


@pytest.mark.django_db
@pytest.mark.parametrize(
    "request_id",
    ["a", "abc-123_DEF", "0f1e2d3c-4b5a-6978-8091-a2b3c4d5e6f7", "x" * 64],
)
def test_valid_x_request_id_is_stored_in_audit_log(profile, api_client, request_id):
    """
    - A valid X-Request-ID header is stored as entry.context["request_id"]
    - The response echoes the same X-Request-ID header
    """
    response = _get_own_profile(api_client, profile, HTTP_X_REQUEST_ID=request_id)
    assert response.status_code == 200
    entry = ResilientLogEntry.objects.get()
    assert entry.context["request_id"] == request_id
    assert response["X-Request-ID"] == request_id


@pytest.mark.django_db
def test_missing_x_request_id_generates_uuid4(profile, api_client):
    """
    - Without the header a UUID4 is stored as entry.context["request_id"]
    - The response X-Request-ID header equals the stored request_id
    """
    response = _get_own_profile(api_client, profile)
    assert response.status_code == 200
    entry = ResilientLogEntry.objects.get()
    request_id = entry.context["request_id"]
    _assert_uuid4(request_id)
    assert response["X-Request-ID"] == request_id


@pytest.mark.django_db
def test_x_request_id_differs_between_requests(profile, api_client):
    """
    - Two requests without the header get distinct generated request_ids
    """
    _get_own_profile(api_client, profile)
    _get_own_profile(api_client, profile)
    request_ids = {
        entry.context["request_id"] for entry in ResilientLogEntry.objects.all()
    }
    assert len(request_ids) == 2


@pytest.mark.django_db
@pytest.mark.parametrize(
    "request_id",
    ["bad id;<script>", "x" * 65, "abc/def", "äö", "id\twith\ttabs"],
)
def test_invalid_x_request_id_is_replaced_with_uuid4(profile, api_client, request_id):
    """
    - An invalid header (bad chars or over 64 chars) is not stored
    - A generated UUID4 is stored instead and echoed in the response header
    """
    response = _get_own_profile(api_client, profile, HTTP_X_REQUEST_ID=request_id)
    assert response.status_code == 200
    entry = ResilientLogEntry.objects.get()
    stored = entry.context["request_id"]
    assert stored != request_id
    _assert_uuid4(stored)
    assert response["X-Request-ID"] == stored


@pytest.mark.django_db
def test_x_request_id_stored_for_forbidden_audit_entry(profile, api_client):
    """
    - A request writing a FORBIDDEN entry (unauthenticated) also gets request_id
    """
    response = api_client.get(
        _profile_detail_url(profile), HTTP_X_REQUEST_ID="forbidden-req-1"
    )
    assert response.status_code == 401
    entry = ResilientLogEntry.objects.get()
    assert entry.context["status"] == "FORBIDDEN"
    assert entry.context["request_id"] == "forbidden-req-1"
    assert response["X-Request-ID"] == "forbidden-req-1"


@pytest.mark.django_db
def test_log_outside_request_has_no_request_id(fixed_datetime, profile):
    """
    - audit_logging.log outside a request context does not add request_id
    - The entry is still written with its normal context
    """
    audit_logging.log(None, Operation.READ, profile, get_time=fixed_datetime)
    entry = ResilientLogEntry.objects.get()
    assert "request_id" not in entry.context
    assert entry.context["actor"] == {"role": "SYSTEM", "profile_id": None}
    document = ResilientLogSourceEntry(entry).get_document()
    assert "request_id" not in document["audit_event"].get("extra", {})


@pytest.mark.django_db
def test_log_inside_logger_context_stores_request_id(fixed_datetime, profile):
    """
    - audit_logging.log inside logger_context stores request_id in the entry
    - The ES document contains audit_event.extra.request_id
    """
    with logger_context({"request_id": "abc"}):
        audit_logging.log(profile, Operation.READ, profile, get_time=fixed_datetime)
    entry = ResilientLogEntry.objects.get()
    assert entry.context["request_id"] == "abc"
    document = ResilientLogSourceEntry(entry).get_document()
    assert document["audit_event"]["extra"]["request_id"] == "abc"
