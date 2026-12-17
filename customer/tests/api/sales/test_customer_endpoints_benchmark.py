"""
Benchmarks for the sales UI customer endpoints.

Skipped by default. Run with timings printed:

    pytest customer/tests/api/sales/test_customer_endpoints_benchmark.py \
        --benchmark -s

Each hetu lookup decrypts every profile row (django-pgcrypto-fields), so the
timings depend on the profile count. Environment variables:
- BENCHMARK_PROFILES: synthetic profiles to seed (default 40000)
- BENCHMARK_LIST_MATCHES: customers the list search returns (default 10)
- BENCHMARK_RUNS: requests per scenario, median reported (default 2)

"cold" clears the Django cache before every request (no cached customer
group), "warm" repeats the request with the cache kept. The Drupal apartment
fetch is mocked, so reservation timings are Django and database time only.
"""

import os
import statistics
import time
from datetime import date
from unittest.mock import patch

import pytest
from django.core.cache import cache
from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from rest_framework import status

from apartment.tests.factories import ApartmentDocumentFactory
from application_form.models import ApartmentReservation
from customer.models import Customer
from users.models import Profile

PROFILE_COUNT = int(os.environ.get("BENCHMARK_PROFILES", 40_000))
LIST_MATCHES = int(os.environ.get("BENCHMARK_LIST_MATCHES", 10))
RUNS = int(os.environ.get("BENCHMARK_RUNS", 2))
RESERVATIONS = 60
# Page size the sales UI requests (useAllCustomerReservations).
UI_PAGE_SIZE = 50
VOLUME_LAST_NAME = "Benchvolume"
LIST_LAST_NAME = "Benchlistmatch"
BATCH_SIZE = 2_000

pytestmark = pytest.mark.benchmark


def _profile(index: int, last_name: str = VOLUME_LAST_NAME) -> Profile:
    """
    Return an unsaved synthetic profile with a unique fake hetu.

            Parameters:
                    index (int): Unique number used in the hetu and names
                    last_name (str): Profile last name

            Returns:
                    profile (Profile): Unsaved profile
    """
    hetu = f"BENCH{index:06d}"
    return Profile(
        first_name=f"Bench{index}",
        last_name=last_name,
        email=f"bench{index}@example.invalid",
        phone_number="+358 40 000 0000",
        street_address="Benchkatu 1",
        city="Helsinki",
        postal_code="00100",
        contact_language="fi",
        date_of_birth=date(1980, 1, 1),
        national_identification_number=hetu,
    )


def _seed(apartment_uuid) -> dict:
    """
    Create the benchmark customers, reservations and profile volume.

    Uses bulk_create, so no save signals fire while seeding.

            Parameters:
                    apartment_uuid (UUID): Apartment for the reservations

            Returns:
                    ids (dict): Couple customer id and list search customer ids
    """
    primary, secondary = Profile.objects.bulk_create([_profile(1), _profile(2)])
    (couple,) = Customer.objects.bulk_create(
        [Customer(primary_profile=primary, secondary_profile=secondary)]
    )
    for position in range(RESERVATIONS):
        ApartmentReservation(
            customer=couple, apartment_uuid=apartment_uuid, list_position=position
        ).save()

    list_profiles = Profile.objects.bulk_create(
        _profile(10 + i, LIST_LAST_NAME) for i in range(LIST_MATCHES)
    )
    list_customers = Customer.objects.bulk_create(
        Customer(primary_profile=p) for p in list_profiles
    )

    first_volume_index = 10 + LIST_MATCHES
    for start in range(0, PROFILE_COUNT, BATCH_SIZE):
        profiles = Profile.objects.bulk_create(
            _profile(first_volume_index + i)
            for i in range(start, min(start + BATCH_SIZE, PROFILE_COUNT))
        )
        Customer.objects.bulk_create(Customer(primary_profile=p) for p in profiles)

    return {"couple": couple.pk, "list": [c.pk for c in list_customers]}


def _cleanup() -> None:
    """Delete every benchmark row from the test database."""
    bench_profiles = Profile.objects.filter(
        last_name__in=[VOLUME_LAST_NAME, LIST_LAST_NAME]
    )
    customers = Customer.objects.filter(primary_profile__in=bench_profiles)
    ApartmentReservation.objects.filter(customer__in=customers).delete()
    customers.delete()
    bench_profiles.delete()


@pytest.fixture(scope="module")
def benchmark_data(django_db_setup, django_db_blocker):
    """
    Seed the benchmark data once per module, outside test transactions.

            Yields:
                    data (dict): Customer ids and the apartment document
    """
    apartment = ApartmentDocumentFactory()
    with django_db_blocker.unblock():
        _cleanup()
        try:
            ids = _seed(apartment.uuid)
            yield {**ids, "apartment": apartment}
        finally:
            _cleanup()


def _measure(client, url: str, *, cold: bool) -> tuple[float, int, float, object]:
    """
    Request url RUNS times and return median timings.

            Parameters:
                    client (APIClient): Authenticated sales UI client
                    url (str): Endpoint URL with query string
                    cold (bool): Clear the Django cache before each request

            Returns:
                    result (tuple): Median wall ms, query count, median SQL ms
                    and the last response
    """
    wall, sql = [], []
    if not cold:
        client.get(url, format="json")  # fill the cache once
    for _ in range(RUNS):
        if cold:
            cache.clear()
        with CaptureQueriesContext(connection) as captured:
            start = time.perf_counter()
            response = client.get(url, format="json")
            wall.append((time.perf_counter() - start) * 1000)
        sql.append(sum(float(q["time"]) for q in captured.captured_queries) * 1000)
        assert response.status_code == status.HTTP_200_OK
    return statistics.median(wall), len(captured), statistics.median(sql), response


def _report(label: str, client, url: str) -> object:
    """
    Print cold and warm timings for url and return the last response.

            Parameters:
                    label (str): Row label
                    client (APIClient): Authenticated sales UI client
                    url (str): Endpoint URL with query string

            Returns:
                    response (Response): Last warm response
    """
    for cold in (True, False):
        wall, queries, sql, response = _measure(client, url, cold=cold)
        print(
            f"\n[benchmark] {label:<38} {'cold' if cold else 'warm'}: "
            f"{wall:8.0f} ms wall, {sql:8.0f} ms SQL, {queries:3d} queries "
            f"({PROFILE_COUNT} profiles, median of {RUNS})"
        )
    return response


@pytest.mark.django_db
def test_benchmark_customer_list(benchmark_data, sales_ui_salesperson_api_client):
    """
    Benchmark GET /sales/customers/?last_name=... returning LIST_MATCHES rows.

    - Every matching customer has a hetu, so each is grouped.
    """
    url = reverse("customer:sales-customer-list") + f"?last_name={LIST_LAST_NAME}"
    response = _report(
        f"list ({LIST_MATCHES} matches)", sales_ui_salesperson_api_client, url
    )
    assert len(response.data) == LIST_MATCHES


@pytest.mark.django_db
def test_benchmark_customer_detail(benchmark_data, sales_ui_salesperson_api_client):
    """
    Benchmark GET /sales/customers/<id>/ for a couple customer.
    """
    url = reverse("customer:sales-customer-detail", args=(benchmark_data["couple"],))
    response = _report("detail", sales_ui_salesperson_api_client, url)
    assert response.data["id"] == benchmark_data["couple"]


@pytest.mark.django_db
@pytest.mark.parametrize("page", (1, 2))
def test_benchmark_customer_apartment_reservations(
    benchmark_data, sales_ui_salesperson_api_client, page
):
    """
    Benchmark GET /sales/customers/<id>/apartment_reservations/ per UI page.

    - Couple customer with RESERVATIONS reservations, UI page size.
    - Drupal apartment fetch is mocked.
    """
    url = reverse(
        "customer:sales-customer-apartment-reservations",
        args=(benchmark_data["couple"],),
    ) + (f"?page={page}&page_size={UI_PAGE_SIZE}")
    with patch(
        "apartment.elastic.queries.get_apartment",
        return_value=benchmark_data["apartment"],
    ):
        response = _report(
            f"apartment_reservations page {page}",
            sales_ui_salesperson_api_client,
            url,
        )
    assert response.data["count"] == RESERVATIONS
