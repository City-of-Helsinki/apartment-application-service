"""
Test cases for customer api of sales.
"""

import uuid
from datetime import date, timedelta
from decimal import Decimal
from unittest.mock import patch

import pytest
from django.contrib.auth.models import Group
from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from rest_framework import status

from apartment.tests.factories import ApartmentDocumentFactory
from application_form.enums import (
    ApartmentReservationCancellationReason,
    ApartmentReservationState,
)
from application_form.models import LotteryEvent
from application_form.tests.factories import (
    ApartmentReservationFactory,
    ApplicantFactory,
    ApplicationFactory,
)
from cost_index.tests.factories import ApartmentRevaluationFactory
from cost_index.utils import reservation_right_of_occupancy_payment
from customer.api.sales.views import (
    _resolve_customer_group_customer_ids,
    CustomerViewSet,
)
from customer.models import Customer, CustomerComment
from customer.tests.factories import CustomerFactory
from customer.tests.utils import assert_customer_list_match_data
from invoicing.enums import InstallmentType
from invoicing.tests.factories import ApartmentInstallmentFactory
from users.enums import Roles
from users.models import Profile
from users.tests.factories import ProfileFactory, UserFactory
from users.tests.utils import assert_customer_match_data, assert_profile_match_data


@pytest.mark.django_db
def test_get_customer_api_detail_unauthorized(user_api_client):
    customer = CustomerFactory()

    response = user_api_client.get(
        reverse("customer:sales-customer-detail", args=(customer.pk,)),
        format="json",
    )

    assert response.status_code == 403


@pytest.mark.django_db
def test_get_customer_api_detail(sales_ui_salesperson_api_client):
    apartment = ApartmentDocumentFactory(
        sales_price=2000,
        debt_free_sales_price=1500,
        right_of_occupancy_payment=300,
    )
    customer = CustomerFactory(secondary_profile=ProfileFactory())
    ApartmentReservationFactory(
        application_apartment__application__customer=customer,
        application_apartment__apartment_uuid=apartment.uuid,
        customer=customer,
        apartment_uuid=apartment.uuid,
        has_hitas_ownership=True,
        has_children=False,
        queue_position=1,
    )

    response = sales_ui_salesperson_api_client.get(
        reverse("customer:sales-customer-detail", args=(customer.pk,)),
        format="json",
    )

    assert response.status_code == status.HTTP_200_OK
    assert response.data
    assert response.data.get("id") == customer.pk
    assert "primary_profile" in response.data
    assert_profile_match_data(
        customer.primary_profile, response.data["primary_profile"]
    )
    assert "secondary_profile" in response.data
    assert_profile_match_data(
        customer.secondary_profile, response.data["secondary_profile"]
    )
    # Reservations are now served by a dedicated paginated sub-resource.
    assert "apartment_reservations" not in response.data


@pytest.mark.django_db
def test_get_customer_api_detail_resolves_profile_fields_from_latest_applicant(
    sales_ui_salesperson_api_client,
):
    """
    - Customer detail resolves missing and dash-like profile fields.
    - Latest primary applicant is used as fallback source.
    """
    customer = CustomerFactory(
        primary_profile__email="-",
        primary_profile__phone_number="",
        primary_profile__street_address="-",
        primary_profile__postal_code=" ",
        primary_profile__city="-",
    )

    application = ApplicationFactory(customer=customer)
    ApplicantFactory(
        application=application,
        is_primary_applicant=True,
        email="ramona2@test.tst",
        phone_number="0100200",
        street_address="Kekekatu 22",
        postal_code="00200",
        city="Helsinki",
    )

    response = sales_ui_salesperson_api_client.get(
        reverse("customer:sales-customer-detail", args=(customer.pk,)),
        format="json",
    )

    assert response.status_code == status.HTTP_200_OK
    primary = response.data["primary_profile"]
    assert primary["email"] == "ramona2@test.tst"
    assert primary["phone_number"] == "0100200"
    assert primary["street_address"] == "Kekekatu 22"
    assert primary["postal_code"] == "00200"
    assert primary["city"] == "Helsinki"


@pytest.mark.django_db
def test_customer_detail_does_not_fetch_apartments(sales_ui_salesperson_api_client):
    """
    The customer detail endpoint must not perform per-reservation apartment
    lookups; those are now served by the paginated sub-resource.
    """
    apartment = ApartmentDocumentFactory()
    customer = CustomerFactory()
    for position in range(1, 4):
        ApartmentReservationFactory(
            apartment_uuid=apartment.uuid,
            customer=customer,
            list_position=position,
        )

    with patch("customer.api.sales.serializers.get_apartment") as mocked_get_apartment:
        response = sales_ui_salesperson_api_client.get(
            reverse("customer:sales-customer-detail", args=(customer.pk,)),
            format="json",
        )

    assert response.status_code == status.HTTP_200_OK
    assert mocked_get_apartment.call_count == 0


@pytest.mark.django_db
def test_customer_apartment_reservations_unauthorized(user_api_client):
    customer = CustomerFactory()

    response = user_api_client.get(
        reverse("customer:sales-customer-apartment-reservations", args=(customer.pk,)),
        format="json",
    )

    assert response.status_code == 403


@pytest.mark.django_db
def test_customer_apartment_reservations_not_found(sales_ui_salesperson_api_client):
    response = sales_ui_salesperson_api_client.get(
        reverse("customer:sales-customer-apartment-reservations", args=(99999,)),
        format="json",
    )

    assert response.status_code == status.HTTP_404_NOT_FOUND


@pytest.mark.django_db
def test_customer_apartment_reservations_returns_serialized_row(
    sales_ui_salesperson_api_client,
):
    apartment = ApartmentDocumentFactory(
        sales_price=2000,
        debt_free_sales_price=1500,
        right_of_occupancy_payment=300,
    )
    customer = CustomerFactory(secondary_profile=ProfileFactory())
    reservation = ApartmentReservationFactory(
        application_apartment__application__customer=customer,
        application_apartment__apartment_uuid=apartment.uuid,
        customer=customer,
        apartment_uuid=apartment.uuid,
        has_hitas_ownership=True,
        has_children=False,
        queue_position=1,
    )
    installment = ApartmentInstallmentFactory(
        apartment_reservation=reservation, value=100
    )

    response = sales_ui_salesperson_api_client.get(
        reverse("customer:sales-customer-apartment-reservations", args=(customer.pk,)),
        format="json",
    )

    assert response.status_code == status.HTTP_200_OK
    assert set(response.data.keys()) == {"count", "next", "previous", "results"}
    assert response.data["count"] == 1
    assert response.data["next"] is None
    assert response.data["previous"] is None

    results = response.data["results"]
    assert len(results) == 1

    state_change_events = results[0].pop("state_change_events")
    assert state_change_events[0]["timestamp"] is not None
    state_change_events[0].pop("timestamp")
    assert state_change_events == [
        {
            "comment": reservation.state_change_events.first().comment,
            "state": reservation.state_change_events.first().state.value,
            "cancellation_reason": None,
            "changed_by": None,
        }
    ]

    assert results == [
        {
            "id": reservation.id,
            "project_uuid": apartment.project_uuid,
            "project_housing_company": apartment.project_housing_company,
            "project_ownership_type": apartment.project_ownership_type,
            "project_street_address": apartment.project_street_address,
            "project_district": apartment.project_district,
            "apartment_uuid": apartment.uuid,
            "apartment_number": apartment.apartment_number,
            "apartment_structure": apartment.apartment_structure,
            "apartment_living_area": apartment.living_area,
            "apartment_sales_price": 2000,
            "apartment_debt_free_sales_price": 1500,
            "apartment_right_of_occupancy_payment": 300,
            "apartment_installments": [
                {
                    "type": installment.type.value,
                    "amount": 10000,
                    "account_number": installment.account_number,
                    "due_date": (
                        str(installment.due_date) if installment.due_date else None
                    ),
                    "reference_number": installment.reference_number,
                    "added_to_be_sent_to_sap_at": installment.added_to_be_sent_to_sap_at,  # noqa: E501
                    "payment_state": {
                        "status": "UNPAID",
                        "is_overdue": False,
                    },
                    "payments": [],
                }
            ],
            "lottery_position": None,
            "project_lottery_completed": False,
            "queue_position": 1,
            "queue_position_before_cancelation": None,
            "priority_number": reservation.application_apartment.priority_number,
            "state": reservation.state.value,
            "offer": None,
            "right_of_residence": reservation.right_of_residence,
            "right_of_residence_is_old_batch": reservation.right_of_residence_is_old_batch,  # noqa: E501
            "has_children": reservation.has_children,
            "has_hitas_ownership": reservation.has_hitas_ownership,
            "is_age_over_55": reservation.is_age_over_55,
            "is_right_of_occupancy_housing_changer": reservation.is_right_of_occupancy_housing_changer,  # noqa: E501
            "submitted_late": reservation.submitted_late,
        }
    ]


@pytest.mark.django_db
def test_customer_apartment_reservations_state_event_cancellation_reason(
    sales_ui_salesperson_api_client,
):
    apartment = ApartmentDocumentFactory()
    customer = CustomerFactory()
    reservation = ApartmentReservationFactory(
        apartment_uuid=apartment.uuid,
        customer=customer,
    )
    reservation.set_state(
        ApartmentReservationState.CANCELED,
        cancellation_reason=ApartmentReservationCancellationReason.CANCELED,
    )

    response = sales_ui_salesperson_api_client.get(
        reverse("customer:sales-customer-apartment-reservations", args=(customer.pk,)),
        format="json",
    )

    assert response.status_code == status.HTTP_200_OK
    assert (
        response.data["results"][0]["state_change_events"][1]["cancellation_reason"]
        == "canceled"
    )


@pytest.mark.django_db
@pytest.mark.parametrize("has_profile", (False, True))
def test_customer_apartment_reservations_state_event_changed_by(
    sales_ui_salesperson_api_client, has_profile
):
    apartment = ApartmentDocumentFactory()
    customer = CustomerFactory()
    reservation = ApartmentReservationFactory(
        apartment_uuid=apartment.uuid,
        customer=customer,
    )
    user = UserFactory()
    Group.objects.get(name__iexact=Roles.DJANGO_SALESPERSON.name).user_set.add(user)
    if has_profile:
        ProfileFactory(user=user)

    reservation.set_state(
        ApartmentReservationState.CANCELED,
        cancellation_reason=ApartmentReservationCancellationReason.CANCELED,
        user=user,
    )

    response = sales_ui_salesperson_api_client.get(
        reverse("customer:sales-customer-apartment-reservations", args=(customer.pk,)),
        format="json",
    )

    assert response.status_code == status.HTTP_200_OK
    assert (
        response.data["results"][0]["state_change_events"][1]["changed_by"]
        == {
            "id": user.id,
            "first_name": user.first_name,
            "last_name": user.last_name,
            "email": user.email,
        }
        if not has_profile
        else {
            "id": user.id,
            "first_name": user.profile.first_name,
            "last_name": user.profile.last_name,
            "email": user.profile.email,
        }
    )


@pytest.mark.django_db
def test_customer_apartment_reservations_pagination_envelope(
    sales_ui_salesperson_api_client,
):
    apartment = ApartmentDocumentFactory()
    customer = CustomerFactory()
    for position in range(1, 8):
        ApartmentReservationFactory(
            apartment_uuid=apartment.uuid,
            customer=customer,
            list_position=position,
        )

    response = sales_ui_salesperson_api_client.get(
        reverse("customer:sales-customer-apartment-reservations", args=(customer.pk,)),
        format="json",
    )

    assert response.status_code == status.HTTP_200_OK
    assert response.data["count"] == 7
    # Default page size is 5.
    assert len(response.data["results"]) == 5
    assert response.data["previous"] is None
    assert response.data["next"] is not None

    response_page_two = sales_ui_salesperson_api_client.get(
        reverse("customer:sales-customer-apartment-reservations", args=(customer.pk,))
        + "?page=2",
        format="json",
    )

    assert response_page_two.status_code == status.HTTP_200_OK
    assert response_page_two.data["count"] == 7
    assert len(response_page_two.data["results"]) == 2
    assert response_page_two.data["next"] is None


@pytest.mark.django_db
def test_customer_apartment_reservations_respects_page_size_query(
    sales_ui_salesperson_api_client,
):
    apartment = ApartmentDocumentFactory()
    customer = CustomerFactory()
    for position in range(1, 13):
        ApartmentReservationFactory(
            apartment_uuid=apartment.uuid,
            customer=customer,
            list_position=position,
        )

    response = sales_ui_salesperson_api_client.get(
        reverse("customer:sales-customer-apartment-reservations", args=(customer.pk,))
        + "?page_size=3",
        format="json",
    )

    assert response.status_code == status.HTTP_200_OK
    assert len(response.data["results"]) == 3


@pytest.mark.django_db
def test_customer_apartment_reservations_only_fetches_page_apartments(
    sales_ui_salesperson_api_client,
):
    """
    Serializing one page must call ``get_apartment`` only for distinct apartment
    UUIDs on the current page (not for the full reservation count), and never
    for rows on other pages.
    """
    apartment = ApartmentDocumentFactory()
    customer = CustomerFactory()
    for position in range(1, 13):
        ApartmentReservationFactory(
            apartment_uuid=apartment.uuid,
            customer=customer,
            list_position=position,
        )

    with patch(
        "apartment.elastic.queries.get_apartment",
        return_value=apartment,
    ) as mocked_get_apartment:
        response = sales_ui_salesperson_api_client.get(
            reverse(
                "customer:sales-customer-apartment-reservations",
                args=(customer.pk,),
            )
            + "?page_size=3",
            format="json",
        )

    assert response.status_code == status.HTTP_200_OK
    assert len(response.data["results"]) == 3
    assert mocked_get_apartment.call_count == 1


@pytest.mark.django_db
def test_customer_apartment_reservations_one_get_apartment_per_distinct_uuid(
    sales_ui_salesperson_api_client,
):
    """Three different apartments on one page require three ``get_apartment`` calls."""
    from apartment.elastic import queries

    customer = CustomerFactory()
    apartments = [ApartmentDocumentFactory() for _ in range(3)]
    for i, apt in enumerate(apartments, start=1):
        ApartmentReservationFactory(
            apartment_uuid=apt.uuid,
            customer=customer,
            list_position=i,
        )

    with patch.object(
        queries,
        "get_apartment",
        wraps=queries.get_apartment,
    ) as wrapped_get_apartment:
        response = sales_ui_salesperson_api_client.get(
            reverse(
                "customer:sales-customer-apartment-reservations",
                args=(customer.pk,),
            )
            + "?page_size=5",
            format="json",
        )

    assert response.status_code == status.HTTP_200_OK
    assert len(response.data["results"]) == 3
    assert wrapped_get_apartment.call_count == 3


@pytest.mark.django_db
def test_get_customer_api_list_without_any_parameters(sales_ui_salesperson_api_client):
    CustomerFactory(secondary_profile=None)
    CustomerFactory(secondary_profile=ProfileFactory())

    expected_data = []

    response = sales_ui_salesperson_api_client.get(
        reverse("customer:sales-customer-list"), format="json"
    )

    assert response.status_code == status.HTTP_200_OK
    assert response.data == expected_data


@pytest.mark.parametrize("with_secondary_profile", (False, True))
@pytest.mark.django_db
def test_create_customer(sales_ui_salesperson_api_client, with_secondary_profile):
    data = {
        "additional_information": "",
        "has_children": False,
        "has_hitas_ownership": False,
        "is_age_over_55": False,
        "is_right_of_occupancy_housing_changer": False,
        "last_contact_date": None,
        "primary_profile": {
            "first_name": "Matti",
            "last_name": "Mainio",
            "email": "matti@example.com",
            "phone_number": "777-123123",
            "national_identification_number": "070780-111A",
            "street_address": "Jokutie 5 D",
            "postal_code": "88890",
            "city": "Helsinki",
            "contact_language": "fi",
            "date_of_birth": "1980-07-07",
        },
        "right_of_residence": 127,
    }

    if with_secondary_profile:
        data["secondary_profile"] = {
            "first_name": "Jussi",
            "last_name": "Juonio",
            "email": "jussi@example.com",
            "phone_number": "777-321321",
            "national_identification_number": "080890-222B",
            "street_address": "Jokutie 5 D",
            "postal_code": "99990",
            "city": "Turku",
            "contact_language": "sv",
            "date_of_birth": "1990-08-08",
        }
    else:
        data["secondary_profile"] = None

    response = sales_ui_salesperson_api_client.post(
        reverse("customer:sales-customer-list"), data=data, format="json"
    )
    assert response.status_code == status.HTTP_201_CREATED, response.data

    assert Customer.objects.count() == 1
    assert Profile.objects.count() == 2 if with_secondary_profile else 1
    customer = Customer.objects.get(pk=response.data["id"])
    assert_customer_match_data(customer, data)


@pytest.mark.parametrize("has_secondary_profile", (False, True))
@pytest.mark.parametrize("updated_with_secondary_profile", (False, True))
@pytest.mark.django_db
def test_update_customer(
    sales_ui_salesperson_api_client,
    has_secondary_profile,
    updated_with_secondary_profile,
):
    customer = CustomerFactory(
        primary_profile=ProfileFactory(),
        secondary_profile=ProfileFactory() if has_secondary_profile else None,
    )

    data = {
        "additional_information": "moar info",
        "has_children": True,
        "has_hitas_ownership": True,
        "is_age_over_55": True,
        "is_right_of_occupancy_housing_changer": False,
        "last_contact_date": "2020-01-01",
        "primary_profile": {
            "first_name": "Matti",
            "last_name": "Mainio",
            "email": "matti@example.com",
            "phone_number": "777-123123",
            "national_identification_number": "070780-111A",
            "street_address": "Jokutie 5 D",
            "postal_code": "88890",
            "city": "Helsinki",
            "contact_language": "fi",
            "date_of_birth": "1980-07-07",
        },
        "right_of_residence": 127,
        "right_of_residence_is_old_batch": True,
    }

    if updated_with_secondary_profile:
        data["secondary_profile"] = {
            "first_name": "Jussi",
            "last_name": "Juonio",
            "email": "jussi@example.com",
            "phone_number": "777-321321",
            "national_identification_number": "080890-222B",
            "street_address": "Jokutie 5 D",
            "postal_code": "99990",
            "city": "Turku",
            "contact_language": "sv",
            "date_of_birth": "1990-08-08",
        }
    else:
        data["secondary_profile"] = None

    response = sales_ui_salesperson_api_client.put(
        reverse("customer:sales-customer-detail", kwargs={"pk": customer.pk}),
        data=data,
        format="json",
    )
    assert response.status_code == status.HTTP_200_OK

    assert Customer.objects.count() == 1

    if not has_secondary_profile and not updated_with_secondary_profile:
        expected_profile_count = 1
    else:
        expected_profile_count = 2
    assert Profile.objects.count() == expected_profile_count

    customer.refresh_from_db()
    assert_customer_match_data(customer, data)


@pytest.mark.django_db
def test_get_customer_api_list_with_parameters(sales_ui_salesperson_api_client):
    customers = {}
    customer = CustomerFactory(
        primary_profile__first_name="John",
        primary_profile__last_name="Doe",
        secondary_profile=None,
    )
    customers[customer.id] = customer

    customer_with_secondary = CustomerFactory(
        primary_profile__first_name="Jane",
        primary_profile__last_name="Doe",
        secondary_profile=ProfileFactory(first_name="John", last_name="Doe"),
    )
    customers[customer_with_secondary.id] = customer_with_secondary

    # Search value is less than min length
    response = sales_ui_salesperson_api_client.get(
        reverse("customer:sales-customer-list"),
        data={
            "last_name": customer.primary_profile.last_name[
                : CustomerViewSet.SEARCH_VALUE_MIN_LENGTH - 1
            ]
        },
        format="json",
    )
    assert response.status_code == status.HTTP_200_OK
    assert response.data == []

    # Search value's minimum length has reached
    response = sales_ui_salesperson_api_client.get(
        reverse("customer:sales-customer-list"),
        data={
            "last_name": customer.primary_profile.last_name[
                : CustomerViewSet.SEARCH_VALUE_MIN_LENGTH
            ]
        },
        format="json",
    )
    assert response.status_code == status.HTTP_200_OK
    assert response.data
    assert len(response.data) == 2
    for item in response.data:
        assert_customer_list_match_data(customers[item["id"]], item)

    # Search value with two params
    response = sales_ui_salesperson_api_client.get(
        reverse("customer:sales-customer-list"),
        data={
            "first_name": customer_with_secondary.primary_profile.first_name[
                : CustomerViewSet.SEARCH_VALUE_MIN_LENGTH
            ],
            "last_name": customer_with_secondary.primary_profile.last_name[
                : CustomerViewSet.SEARCH_VALUE_MIN_LENGTH
            ],
        },
        format="json",
    )
    assert response.status_code == status.HTTP_200_OK
    assert response.data
    assert len(response.data) == 1
    for item in response.data:
        assert_customer_list_match_data(customers[item["id"]], item)


@pytest.mark.django_db
def test_customer_apartment_reservations_ordering(sales_ui_salesperson_api_client):
    """
    The paginated sub-resource orders reservations DB-side by:
      1. non-canceled first (canceled last)
      2. queue_position ascending, nulls last
      3. id ascending
    """
    project_uuid = uuid.uuid4()
    apartment_a5 = ApartmentDocumentFactory(
        project_uuid=project_uuid, apartment_number="A5"
    )
    apartment_a10 = ApartmentDocumentFactory(
        project_uuid=project_uuid, apartment_number="A10"
    )
    LotteryEvent.objects.create(apartment_uuid=apartment_a5.uuid)
    LotteryEvent.objects.create(apartment_uuid=apartment_a10.uuid)

    customer = CustomerFactory()

    canceled_first = ApartmentReservationFactory(
        apartment_uuid=apartment_a10.uuid,
        customer=customer,
        state=ApartmentReservationState.CANCELED,
        queue_position=None,
        list_position=2,
    )
    canceled_second = ApartmentReservationFactory(
        apartment_uuid=apartment_a5.uuid,
        customer=customer,
        state=ApartmentReservationState.CANCELED,
        queue_position=None,
        list_position=1,
    )
    submitted_q2 = ApartmentReservationFactory(
        apartment_uuid=apartment_a5.uuid,
        customer=customer,
        state=ApartmentReservationState.SUBMITTED,
        queue_position=2,
        list_position=2,
    )
    reserved_q1 = ApartmentReservationFactory(
        apartment_uuid=apartment_a10.uuid,
        customer=customer,
        state=ApartmentReservationState.RESERVED,
        queue_position=1,
        list_position=1,
    )

    response = sales_ui_salesperson_api_client.get(
        reverse(
            "customer:sales-customer-apartment-reservations",
            kwargs={"pk": customer.pk},
        ),
        format="json",
    )
    assert response.status_code == status.HTTP_200_OK

    returned_ids = [r["id"] for r in response.data["results"]]

    assert returned_ids == [
        reserved_q1.id,
        submitted_q2.id,
        canceled_first.id,
        canceled_second.id,
    ]


@pytest.mark.django_db
def test_get_customer_api_list_search_by_hetu_primary_profile(
    sales_ui_salesperson_api_client,
):
    """
    Search by hetu (national_identification_number) returns the customer whose
    primary profile hetu matches exactly.

    - Creates two customers with distinct hetu values on their primary profiles
    - Searches for the hetu of the first customer
    - Expects exactly one result matching that customer
    """
    hetu = "070780-111A"
    target_customer = CustomerFactory(
        primary_profile=ProfileFactory(national_identification_number=hetu),
        secondary_profile=None,
    )
    CustomerFactory(
        primary_profile=ProfileFactory(national_identification_number="080890-222B"),
        secondary_profile=None,
    )

    response = sales_ui_salesperson_api_client.get(
        reverse("customer:sales-customer-list"),
        data={"hetu": hetu},
        format="json",
    )

    assert response.status_code == status.HTTP_200_OK
    assert len(response.data) == 1
    assert response.data[0]["id"] == target_customer.id


@pytest.mark.django_db
def test_get_customer_api_list_search_by_hetu_secondary_profile(
    sales_ui_salesperson_api_client,
):
    """
    Search by hetu returns the customer whose secondary profile hetu matches.

    - Creates a customer whose secondary profile has a known hetu
    - Creates another customer that should not be returned
    - Expects exactly one result matching the customer with that secondary profile hetu
    """
    hetu = "080890-222B"
    target_customer = CustomerFactory(
        primary_profile=ProfileFactory(national_identification_number="070780-111A"),
        secondary_profile=ProfileFactory(national_identification_number=hetu),
    )
    CustomerFactory(
        primary_profile=ProfileFactory(national_identification_number="010170-333C"),
        secondary_profile=None,
    )

    response = sales_ui_salesperson_api_client.get(
        reverse("customer:sales-customer-list"),
        data={"hetu": hetu},
        format="json",
    )

    assert response.status_code == status.HTTP_200_OK
    assert len(response.data) == 1
    assert response.data[0]["id"] == target_customer.id


@pytest.mark.django_db
def test_get_customer_api_list_search_by_hetu_no_match(
    sales_ui_salesperson_api_client,
):
    """
    Search by hetu with no matching customer returns an empty list.

    - Creates a customer with a different hetu
    - Searches for a hetu that does not exist in the database
    - Expects an empty list
    """
    CustomerFactory(
        primary_profile=ProfileFactory(national_identification_number="070780-111A"),
        secondary_profile=None,
    )

    response = sales_ui_salesperson_api_client.get(
        reverse("customer:sales-customer-list"),
        data={"hetu": "010199-999X"},
        format="json",
    )

    assert response.status_code == status.HTTP_200_OK
    assert response.data == []


@pytest.mark.django_db
def test_get_customer_api_list_search_by_date_of_birth_primary_profile(
    sales_ui_salesperson_api_client,
):
    """
    Search by date_of_birth (Finnish format d.m.Y) returns the customer whose
    primary profile date of birth matches exactly.

    - Creates two customers with distinct dates of birth on their primary profiles
    - Searches using the Finnish date format for the first customer
    - Expects exactly one result matching that customer
    """
    import datetime

    dob = datetime.date(1978, 9, 3)
    target_customer = CustomerFactory(
        primary_profile=ProfileFactory(date_of_birth=dob),
        secondary_profile=None,
    )
    CustomerFactory(
        primary_profile=ProfileFactory(date_of_birth=datetime.date(1990, 1, 15)),
        secondary_profile=None,
    )

    response = sales_ui_salesperson_api_client.get(
        reverse("customer:sales-customer-list"),
        data={"date_of_birth": "3.9.1978"},
        format="json",
    )

    assert response.status_code == status.HTTP_200_OK
    assert len(response.data) == 1
    assert response.data[0]["id"] == target_customer.id


@pytest.mark.django_db
def test_get_customer_api_list_search_by_date_of_birth_secondary_profile(
    sales_ui_salesperson_api_client,
):
    """
    Search by date_of_birth returns the customer whose secondary profile date of
    birth matches exactly.

    - Creates a customer whose secondary profile has a known date of birth
    - Creates another customer that should not be returned
    - Expects exactly one result matching the customer with that secondary profile dob
    """
    import datetime

    dob = datetime.date(1985, 12, 31)
    target_customer = CustomerFactory(
        primary_profile=ProfileFactory(date_of_birth=datetime.date(1980, 7, 7)),
        secondary_profile=ProfileFactory(date_of_birth=dob),
    )
    CustomerFactory(
        primary_profile=ProfileFactory(date_of_birth=datetime.date(1975, 3, 20)),
        secondary_profile=None,
    )

    response = sales_ui_salesperson_api_client.get(
        reverse("customer:sales-customer-list"),
        data={"date_of_birth": "31.12.1985"},
        format="json",
    )

    assert response.status_code == status.HTTP_200_OK
    assert len(response.data) == 1
    assert response.data[0]["id"] == target_customer.id


@pytest.mark.django_db
def test_get_customer_api_list_search_by_date_of_birth_no_match(
    sales_ui_salesperson_api_client,
):
    """
    Search by date_of_birth with no matching customer returns an empty list.

    - Creates a customer with a different date of birth
    - Searches for a date that does not exist in the database
    - Expects an empty list
    """
    import datetime

    CustomerFactory(
        primary_profile=ProfileFactory(date_of_birth=datetime.date(1980, 7, 7)),
        secondary_profile=None,
    )

    response = sales_ui_salesperson_api_client.get(
        reverse("customer:sales-customer-list"),
        data={"date_of_birth": "1.1.2000"},
        format="json",
    )

    assert response.status_code == status.HTTP_200_OK
    assert response.data == []


@pytest.mark.django_db
def test_get_customer_api_list_search_by_date_of_birth_invalid_format(
    sales_ui_salesperson_api_client,
):
    """
    Search by date_of_birth with an invalid date string returns an empty list
    instead of raising an exception.

    - Sends a malformed date string
    - Expects an empty list and HTTP 200
    """
    CustomerFactory(secondary_profile=None)

    response = sales_ui_salesperson_api_client.get(
        reverse("customer:sales-customer-list"),
        data={"date_of_birth": "not-a-date"},
        format="json",
    )

    assert response.status_code == status.HTTP_200_OK
    assert response.data == []


@pytest.mark.django_db
def test_get_customer_api_list_search_by_hetu_alone_bypasses_min_length_check(
    sales_ui_salesperson_api_client,
):
    """
    Providing only hetu (without first_name, last_name, phone_number or email)
    is sufficient to trigger a search and does not return an empty list due to
    the minimum-length guard applied to other search fields.

    - Creates one customer with a known hetu
    - Searches using only the hetu parameter
    - Expects one result (not an empty list due to min-length guard)
    """
    hetu = "070780-111A"
    target_customer = CustomerFactory(
        primary_profile=ProfileFactory(national_identification_number=hetu),
        secondary_profile=None,
    )

    response = sales_ui_salesperson_api_client.get(
        reverse("customer:sales-customer-list"),
        data={"hetu": hetu},
        format="json",
    )

    assert response.status_code == status.HTTP_200_OK
    assert len(response.data) == 1
    assert response.data[0]["id"] == target_customer.id


@pytest.mark.django_db
def test_get_customer_api_list_deduplicates_safe_solo_customers_by_hetu(
    sales_ui_salesperson_api_client,
):
    """
    Safe-solo duplicates are represented as one row in sales customer list.

    - Two customers have different primary profiles but the same hetu.
    - Both are solo customers (secondary profile is null).
    - Query by shared email returns a single deduplicated row.
    """
    shared_hetu = "311299A1234"
    shared_email = "solo_dedupe@example.com"
    customer_1 = CustomerFactory(
        primary_profile=ProfileFactory(
            first_name="Test",
            last_name="Solo",
            email=shared_email,
            national_identification_number=shared_hetu,
        ),
        secondary_profile=None,
    )
    customer_2 = CustomerFactory(
        primary_profile=ProfileFactory(
            first_name="Test",
            last_name="Solo",
            email=shared_email,
            national_identification_number=shared_hetu,
        ),
        secondary_profile=None,
    )

    response = sales_ui_salesperson_api_client.get(
        reverse("customer:sales-customer-list"),
        data={"email": shared_email},
        format="json",
    )

    assert response.status_code == status.HTTP_200_OK
    assert len(response.data) == 1
    assert response.data[0]["id"] == min(customer_1.id, customer_2.id)


@pytest.mark.django_db
def test_get_customer_api_list_merged_safe_solo_prefers_latest_non_empty_values(
    sales_ui_salesperson_api_client,
):
    """
    Merged safe-solo row prefers non-empty values from latest duplicate.

    - Two solo customers share the same hetu, so they are merged in list response.
    - Latest customer contains a new primary email and no phone number value.
    - Response uses latest non-empty email, while keeping earlier phone number.
    """
    shared_hetu = "311299A1234"
    customer_1 = CustomerFactory(
        primary_profile=ProfileFactory(
            first_name="Test",
            last_name="Solo",
            email="older@example.com",
            phone_number="0401234567",
            national_identification_number=shared_hetu,
        ),
        secondary_profile=None,
    )
    customer_2 = CustomerFactory(
        primary_profile=ProfileFactory(
            first_name="Test",
            last_name="Solo",
            email="latest@example.com",
            phone_number="-",
            national_identification_number=shared_hetu,
        ),
        secondary_profile=None,
    )

    response = sales_ui_salesperson_api_client.get(
        reverse("customer:sales-customer-list"),
        data={"hetu": shared_hetu},
        format="json",
    )

    assert response.status_code == status.HTTP_200_OK
    assert len(response.data) == 1
    assert response.data[0]["id"] == min(customer_1.id, customer_2.id)
    assert response.data[0]["primary_email"] == "latest@example.com"
    assert response.data[0]["primary_phone_number"] == "0401234567"


@pytest.mark.django_db
def test_get_customer_api_list_merges_latest_group_values_outside_filtered_rows(
    sales_ui_salesperson_api_client,
):
    """
    List merge must use latest duplicate values from full group, not only filtered rows.

    - Old customer matches first_name filter and enters queryset.
    - Newer duplicate with same hetu has different first_name and is outside filter.
    - Response still includes merged values from newest duplicate.
    """
    shared_hetu = "260991-943W"
    customer_old = CustomerFactory(
        primary_profile=ProfileFactory(
            first_name="Huhtiistinen2",
            last_name="Ilmari Folke2",
            email="old@example.com",
            national_identification_number=shared_hetu,
        ),
        secondary_profile=None,
    )
    customer_latest = CustomerFactory(
        primary_profile=ProfileFactory(
            first_name="UusiEtunimi",
            last_name="UusiSukunimi",
            email="new@example.com",
            national_identification_number=shared_hetu,
        ),
        secondary_profile=None,
    )

    response = sales_ui_salesperson_api_client.get(
        reverse("customer:sales-customer-list"),
        data={"first_name": "Huhtiistinen2"},
        format="json",
    )

    assert response.status_code == status.HTTP_200_OK
    assert len(response.data) == 1
    assert response.data[0]["id"] == min(customer_old.id, customer_latest.id)
    assert response.data[0]["primary_first_name"] == "UusiEtunimi"
    assert response.data[0]["primary_last_name"] == "UusiSukunimi"
    assert response.data[0]["primary_email"] == "new@example.com"


@pytest.mark.django_db
def test_customer_apartment_reservations_aggregates_safe_solo_group(
    sales_ui_salesperson_api_client,
):
    """
    Apartment reservations endpoint aggregates rows from safe-solo duplicates.

    - Two solo customers share the same hetu.
    - Reservations exist under both customer IDs.
    - Sub-resource returns reservations from both customers.
    """
    shared_hetu = "311299A1234"
    customer_1 = CustomerFactory(
        primary_profile=ProfileFactory(national_identification_number=shared_hetu),
        secondary_profile=None,
    )
    customer_2 = CustomerFactory(
        primary_profile=ProfileFactory(national_identification_number=shared_hetu),
        secondary_profile=None,
    )

    apartment_1 = ApartmentDocumentFactory()
    apartment_2 = ApartmentDocumentFactory()

    reservation_1 = ApartmentReservationFactory(
        customer=customer_1,
        apartment_uuid=apartment_1.uuid,
        application_apartment__apartment_uuid=apartment_1.uuid,
    )
    reservation_2 = ApartmentReservationFactory(
        customer=customer_2,
        apartment_uuid=apartment_2.uuid,
        application_apartment__apartment_uuid=apartment_2.uuid,
    )

    response = sales_ui_salesperson_api_client.get(
        reverse(
            "customer:sales-customer-apartment-reservations",
            args=(customer_1.pk,),
        ),
        format="json",
    )

    assert response.status_code == status.HTTP_200_OK
    assert response.data["count"] == 2
    returned_ids = {item["id"] for item in response.data["results"]}
    assert returned_ids == {reservation_1.id, reservation_2.id}


@pytest.mark.django_db
def test_customer_comments_aggregates_safe_solo_group(
    sales_ui_salesperson_api_client,
):
    """
    Customer comments endpoint lists comments across safe-solo duplicates.

    - Two solo customers share the same hetu.
    - Both customers have comments.
    - Nested comments endpoint returns the aggregated set.
    """
    shared_hetu = "311299A1234"
    customer_1 = CustomerFactory(
        primary_profile=ProfileFactory(national_identification_number=shared_hetu),
        secondary_profile=None,
    )
    customer_2 = CustomerFactory(
        primary_profile=ProfileFactory(national_identification_number=shared_hetu),
        secondary_profile=None,
    )
    comment_1 = CustomerComment.objects.create(customer=customer_1, content="one")
    comment_2 = CustomerComment.objects.create(customer=customer_2, content="two")

    response = sales_ui_salesperson_api_client.get(
        reverse("customer:customer-comments", kwargs={"customer_pk": customer_1.pk}),
        format="json",
    )

    assert response.status_code == status.HTTP_200_OK
    returned_ids = {item["id"] for item in response.data}
    assert returned_ids == {comment_1.id, comment_2.id}


@pytest.mark.django_db
def test_get_customer_api_list_deduplicates_strict_safe_pair_by_hetu(
    sales_ui_salesperson_api_client,
):
    """
    Strict safe-pair duplicates are represented as one row in sales list.

    - Two customers share the same pair hetu values (A+B).
    - Neither A nor B appears with other partners or alone.
    - Query by one pair hetu returns a single deduplicated row.
    """
    hetu_a = "150190A111K"
    hetu_b = "200292A222L"

    customer_1 = CustomerFactory(
        primary_profile=ProfileFactory(
            first_name="Pair",
            last_name="One",
            email="pair_primary@example.com",
            national_identification_number=hetu_a,
        ),
        secondary_profile=ProfileFactory(
            first_name="Pair",
            last_name="Two",
            email="pair_secondary@example.com",
            national_identification_number=hetu_b,
        ),
    )
    customer_2 = CustomerFactory(
        primary_profile=ProfileFactory(
            first_name="Pair",
            last_name="One",
            email="pair_primary@example.com",
            national_identification_number=hetu_a,
        ),
        secondary_profile=ProfileFactory(
            first_name="Pair",
            last_name="Two",
            email="pair_secondary@example.com",
            national_identification_number=hetu_b,
        ),
    )

    response = sales_ui_salesperson_api_client.get(
        reverse("customer:sales-customer-list"),
        data={"hetu": hetu_a},
        format="json",
    )

    assert response.status_code == status.HTTP_200_OK
    assert len(response.data) == 1
    assert response.data[0]["id"] == min(customer_1.id, customer_2.id)


@pytest.mark.django_db
def test_get_customer_api_list_merged_strict_pair_prefers_latest_non_empty_values(
    sales_ui_salesperson_api_client,
):
    """
    Merged strict-pair row prefers non-empty values from latest duplicate.

    - Two strict-pair duplicates share the same A+B hetu values.
    - Latest duplicate has updated primary email and right_of_residence.
    - Response uses updated values while keeping canonical merged row id.
    """
    hetu_a = "150190A111K"
    hetu_b = "200292A222L"

    customer_1 = CustomerFactory(
        primary_profile=ProfileFactory(
            first_name="Pair",
            last_name="One",
            email="older_pair@example.com",
            national_identification_number=hetu_a,
        ),
        secondary_profile=ProfileFactory(
            first_name="Pair",
            last_name="Two",
            national_identification_number=hetu_b,
        ),
        right_of_residence=12,
    )
    customer_2 = CustomerFactory(
        primary_profile=ProfileFactory(
            first_name="Pair",
            last_name="One",
            email="latest_pair@example.com",
            national_identification_number=hetu_a,
        ),
        secondary_profile=ProfileFactory(
            first_name="Pair",
            last_name="Two",
            national_identification_number=hetu_b,
        ),
        right_of_residence=34,
    )

    response = sales_ui_salesperson_api_client.get(
        reverse("customer:sales-customer-list"),
        data={"hetu": hetu_a},
        format="json",
    )

    assert response.status_code == status.HTTP_200_OK
    assert len(response.data) == 1
    assert response.data[0]["id"] == min(customer_1.id, customer_2.id)
    assert response.data[0]["primary_email"] == "latest_pair@example.com"
    assert response.data[0]["right_of_residence"] == 34


@pytest.mark.django_db
def test_customer_apartment_reservations_aggregates_strict_safe_pair_group(
    sales_ui_salesperson_api_client,
):
    """
    Apartment reservations endpoint aggregates rows from strict safe-pair duplicates.

    - Two customers share the same pair hetu values (A+B).
    - Reservations exist under both customer IDs.
    - Sub-resource returns reservations from both customers.
    """
    hetu_a = "150190A111K"
    hetu_b = "200292A222L"
    customer_1 = CustomerFactory(
        primary_profile=ProfileFactory(national_identification_number=hetu_a),
        secondary_profile=ProfileFactory(national_identification_number=hetu_b),
    )
    customer_2 = CustomerFactory(
        primary_profile=ProfileFactory(national_identification_number=hetu_a),
        secondary_profile=ProfileFactory(national_identification_number=hetu_b),
    )

    apartment_1 = ApartmentDocumentFactory()
    apartment_2 = ApartmentDocumentFactory()

    reservation_1 = ApartmentReservationFactory(
        customer=customer_1,
        apartment_uuid=apartment_1.uuid,
        application_apartment__apartment_uuid=apartment_1.uuid,
    )
    reservation_2 = ApartmentReservationFactory(
        customer=customer_2,
        apartment_uuid=apartment_2.uuid,
        application_apartment__apartment_uuid=apartment_2.uuid,
    )

    response = sales_ui_salesperson_api_client.get(
        reverse(
            "customer:sales-customer-apartment-reservations",
            args=(customer_1.pk,),
        ),
        format="json",
    )

    assert response.status_code == status.HTTP_200_OK
    assert response.data["count"] == 2
    returned_ids = {item["id"] for item in response.data["results"]}
    assert returned_ids == {reservation_1.id, reservation_2.id}


@pytest.mark.django_db
def test_customer_comments_aggregates_strict_safe_pair_group(
    sales_ui_salesperson_api_client,
):
    """
    Customer comments endpoint lists comments across strict safe-pair duplicates.

    - Two customers share the same pair hetu values (A+B).
    - Both customers have comments.
    - Nested comments endpoint returns the aggregated set.
    """
    hetu_a = "150190A111K"
    hetu_b = "200292A222L"
    customer_1 = CustomerFactory(
        primary_profile=ProfileFactory(national_identification_number=hetu_a),
        secondary_profile=ProfileFactory(national_identification_number=hetu_b),
    )
    customer_2 = CustomerFactory(
        primary_profile=ProfileFactory(national_identification_number=hetu_a),
        secondary_profile=ProfileFactory(national_identification_number=hetu_b),
    )
    comment_1 = CustomerComment.objects.create(customer=customer_1, content="one")
    comment_2 = CustomerComment.objects.create(customer=customer_2, content="two")

    response = sales_ui_salesperson_api_client.get(
        reverse("customer:customer-comments", kwargs={"customer_pk": customer_1.pk}),
        format="json",
    )

    assert response.status_code == status.HTTP_200_OK
    returned_ids = {item["id"] for item in response.data}
    assert returned_ids == {comment_1.id, comment_2.id}


def _count_customer_queries(captured: CaptureQueriesContext) -> int:
    """
    Return the number of captured queries that touch the customer table.

            Parameters:
                    captured (CaptureQueriesContext): Captured queries

            Returns:
                    count (int): Queries whose SQL contains "customer_customer"
    """
    return sum(
        1 for query in captured.captured_queries if "customer_customer" in query["sql"]
    )


def _count_hetu_filter_queries(captured: CaptureQueriesContext) -> int:
    """
    Return the number of captured customer queries filtering on hetu.

            Parameters:
                    captured (CaptureQueriesContext): Captured queries

            Returns:
                    count (int): Customer queries with national_identification_number
                    in the WHERE clause
    """
    count = 0
    for query in captured.captured_queries:
        sql = query["sql"]
        if "customer_customer" not in sql or " WHERE " not in sql:
            continue
        where_clause = sql.split(" WHERE ", 1)[1]
        if "national_identification_number" in where_clause:
            count += 1
    return count


def _resolve_with_query_count(customer: Customer) -> tuple[list[int], int]:
    """
    Resolve a customer's group and count the customer table queries it runs.

            Parameters:
                    customer (Customer): Customer to resolve

            Returns:
                    result (tuple): Grouped customer ids and customer query count
    """
    with CaptureQueriesContext(connection) as captured:
        grouped_ids = _resolve_customer_group_customer_ids(customer)
    return grouped_ids, _count_customer_queries(captured)


@pytest.mark.django_db
def test_resolve_group_couple_without_duplicates_runs_one_query():
    """
    Couple customer without duplicates resolves to itself with one hetu query.

    - Customer has distinct hetus on primary and secondary profiles.
    - No other customer shares either hetu.
    - Result is [customer.id] and exactly one customer_customer query runs.
    """
    customer = CustomerFactory(
        primary_profile=ProfileFactory(national_identification_number="150190A111K"),
        secondary_profile=ProfileFactory(national_identification_number="200292A222L"),
    )
    CustomerFactory(
        primary_profile=ProfileFactory(national_identification_number="010101A333M"),
        secondary_profile=None,
    )

    grouped_ids, query_count = _resolve_with_query_count(customer)

    assert grouped_ids == [customer.id]
    assert query_count == 1


@pytest.mark.django_db
@pytest.mark.parametrize("swapped", (False, True))
def test_resolve_group_strict_safe_pair_runs_one_query(swapped):
    """
    Strict safe pair is grouped with one hetu query.

    - Two customers share the same two hetus (primary/secondary swapped or not).
    - Neither hetu appears with any other partner.
    - Result is both ids sorted and exactly one customer_customer query runs.
    """
    hetu_a = "150190A111K"
    hetu_b = "200292A222L"
    customer_1 = CustomerFactory(
        primary_profile=ProfileFactory(national_identification_number=hetu_a),
        secondary_profile=ProfileFactory(national_identification_number=hetu_b),
    )
    customer_2 = CustomerFactory(
        primary_profile=ProfileFactory(
            national_identification_number=hetu_b if swapped else hetu_a
        ),
        secondary_profile=ProfileFactory(
            national_identification_number=hetu_a if swapped else hetu_b
        ),
    )

    grouped_ids, query_count = _resolve_with_query_count(customer_1)

    assert grouped_ids == sorted([customer_1.id, customer_2.id])
    assert query_count == 1


@pytest.mark.django_db
def test_resolve_group_safe_solo_runs_one_query():
    """
    Safe-solo duplicates are grouped with one hetu query.

    - Two solo customers share one hetu.
    - The hetu never appears with a partner.
    - Result is both ids sorted and exactly one customer_customer query runs.
    """
    shared_hetu = "311299A1234"
    customer_1 = CustomerFactory(
        primary_profile=ProfileFactory(national_identification_number=shared_hetu),
        secondary_profile=None,
    )
    customer_2 = CustomerFactory(
        primary_profile=ProfileFactory(national_identification_number=shared_hetu),
        secondary_profile=None,
    )

    grouped_ids, query_count = _resolve_with_query_count(customer_2)

    assert grouped_ids == sorted([customer_1.id, customer_2.id])
    assert query_count == 1


@pytest.mark.django_db
def test_resolve_group_solo_hetu_also_paired_elsewhere_is_not_grouped():
    """
    Hetu that is solo in one customer and paired in another is not grouped.

    - Customer 1 is solo with hetu A.
    - Customer 2 has hetu A together with partner hetu B.
    - Result is [customer_1.id] and exactly one customer_customer query runs.
    """
    hetu_a = "311299A1234"
    customer_1 = CustomerFactory(
        primary_profile=ProfileFactory(national_identification_number=hetu_a),
        secondary_profile=None,
    )
    CustomerFactory(
        primary_profile=ProfileFactory(national_identification_number=hetu_a),
        secondary_profile=ProfileFactory(national_identification_number="200292A222L"),
    )

    grouped_ids, query_count = _resolve_with_query_count(customer_1)

    assert grouped_ids == [customer_1.id]
    assert query_count == 1


@pytest.mark.django_db
def test_resolve_group_pair_with_third_partner_is_not_grouped():
    """
    Same hetu pair in two customers is not grouped when a hetu has another partner.

    - Customers 1 and 2 both have hetus A+B.
    - Customer 3 has hetu A together with a third person's hetu C.
    - Result is [customer_1.id] and exactly one customer_customer query runs.
    """
    hetu_a = "150190A111K"
    hetu_b = "200292A222L"
    customer_1 = CustomerFactory(
        primary_profile=ProfileFactory(national_identification_number=hetu_a),
        secondary_profile=ProfileFactory(national_identification_number=hetu_b),
    )
    CustomerFactory(
        primary_profile=ProfileFactory(national_identification_number=hetu_a),
        secondary_profile=ProfileFactory(national_identification_number=hetu_b),
    )
    CustomerFactory(
        primary_profile=ProfileFactory(national_identification_number="010101A333M"),
        secondary_profile=ProfileFactory(national_identification_number=hetu_a),
    )

    grouped_ids, query_count = _resolve_with_query_count(customer_1)

    assert grouped_ids == [customer_1.id]
    assert query_count == 1


@pytest.mark.django_db
def test_resolve_group_customer_without_hetu_runs_no_query():
    """
    Customer without any hetu resolves to itself without querying customers.

    - Primary profile has an empty hetu and there is no secondary profile.
    - Result is [customer.id] and no customer_customer query runs.
    """
    customer = CustomerFactory(
        primary_profile=ProfileFactory(national_identification_number=""),
        secondary_profile=None,
    )

    grouped_ids, query_count = _resolve_with_query_count(customer)

    assert grouped_ids == [customer.id]
    assert query_count == 0


@pytest.mark.django_db
def test_resolve_group_is_cached_for_all_group_members():
    """
    Resolved group is cached in the Django cache for every group member.

    - First call for customer 1 resolves a safe-solo group.
    - Second call for customer 1 runs no customer_customer query, same ids.
    - Call for customer 2 (other group member) runs no customer_customer query.
    """
    shared_hetu = "311299A1234"
    customer_1 = CustomerFactory(
        primary_profile=ProfileFactory(national_identification_number=shared_hetu),
        secondary_profile=None,
    )
    customer_2 = CustomerFactory(
        primary_profile=ProfileFactory(national_identification_number=shared_hetu),
        secondary_profile=None,
    )
    expected_ids = sorted([customer_1.id, customer_2.id])

    first_ids, _ = _resolve_with_query_count(customer_1)
    second_ids, second_query_count = _resolve_with_query_count(customer_1)
    other_ids, other_query_count = _resolve_with_query_count(customer_2)

    assert first_ids == expected_ids
    assert second_ids == expected_ids
    assert second_query_count == 0
    assert other_ids == expected_ids
    assert other_query_count == 0


@pytest.mark.django_db
def test_customer_apartment_reservations_next_page_skips_hetu_queries(
    sales_ui_salesperson_api_client,
):
    """
    Next reservations page reuses the cached customer group.

    - Customer pair has reservations spread over two pages (page_size=1).
    - Page 1 request resolves the group.
    - Page 2 request runs no customer_customer query filtering on hetu.
    """
    hetu_a = "150190A111K"
    hetu_b = "200292A222L"
    customer_1 = CustomerFactory(
        primary_profile=ProfileFactory(national_identification_number=hetu_a),
        secondary_profile=ProfileFactory(national_identification_number=hetu_b),
    )
    customer_2 = CustomerFactory(
        primary_profile=ProfileFactory(national_identification_number=hetu_a),
        secondary_profile=ProfileFactory(national_identification_number=hetu_b),
    )
    apartment = ApartmentDocumentFactory()
    for position, customer in enumerate((customer_1, customer_2), start=1):
        ApartmentReservationFactory(
            customer=customer,
            apartment_uuid=apartment.uuid,
            application_apartment__apartment_uuid=apartment.uuid,
            list_position=position,
        )
    url = reverse(
        "customer:sales-customer-apartment-reservations", args=(customer_1.pk,)
    )

    with patch("apartment.elastic.queries.get_apartment", return_value=apartment):
        first_response = sales_ui_salesperson_api_client.get(
            url + "?page=1&page_size=1", format="json"
        )
        with CaptureQueriesContext(connection) as captured:
            second_response = sales_ui_salesperson_api_client.get(
                url + "?page=2&page_size=1", format="json"
            )

    assert first_response.status_code == status.HTTP_200_OK
    assert first_response.data["count"] == 2
    assert second_response.status_code == status.HTTP_200_OK
    assert len(second_response.data["results"]) == 1
    assert _count_hetu_filter_queries(captured) == 0


@pytest.mark.django_db
def test_resolve_group_pair_with_whitespace_variant_hetu_is_not_grouped():
    """
    Pair whose stored hetu differs only by whitespace is not grouped.

    - Customer A has hetus X+Y.
    - Customer B has X+" Y" (raw stored value with a leading space).
    - Old exact database pair filter did not match B, so result is [A.id].
    """
    hetu_x = "150190A111K"
    hetu_y = "200292A222L"
    customer_a = CustomerFactory(
        primary_profile=ProfileFactory(national_identification_number=hetu_x),
        secondary_profile=ProfileFactory(national_identification_number=hetu_y),
    )
    CustomerFactory(
        primary_profile=ProfileFactory(national_identification_number=hetu_x),
        secondary_profile=ProfileFactory(national_identification_number=f" {hetu_y}"),
    )

    assert _resolve_customer_group_customer_ids(customer_a) == [customer_a.id]


@pytest.mark.django_db
def test_customer_comment_create_ignores_stale_cached_group(
    sales_ui_salesperson_api_client,
):
    """
    Comment write resolves the group freshly instead of using a stale cache.

    - Safe-solo group A,B (A.id < B.id) is resolved for B and cached.
    - Group is broken by giving A a partner with another hetu.
    - POST comment for B is saved on B, not on canonical A from the stale cache.
    """
    shared_hetu = "311299A1234"
    customer_a = CustomerFactory(
        primary_profile=ProfileFactory(national_identification_number=shared_hetu),
        secondary_profile=None,
    )
    customer_b = CustomerFactory(
        primary_profile=ProfileFactory(national_identification_number=shared_hetu),
        secondary_profile=None,
    )
    assert customer_a.id < customer_b.id
    assert _resolve_customer_group_customer_ids(customer_b) == [
        customer_a.id,
        customer_b.id,
    ]

    customer_a.secondary_profile = ProfileFactory(
        national_identification_number="200292A222L"
    )
    customer_a.save()

    response = sales_ui_salesperson_api_client.post(
        reverse("customer:customer-comments", kwargs={"customer_pk": customer_b.pk}),
        data={"content": "after split"},
        format="json",
    )

    assert response.status_code == status.HTTP_201_CREATED
    comment = CustomerComment.objects.get(content="after split")
    assert comment.customer_id == customer_b.id


def _count_decrypt_filter_queries(captured: CaptureQueriesContext) -> int:
    """
    Return the number of captured queries filtering on a decrypted value.

            Parameters:
                    captured (CaptureQueriesContext): Captured queries

            Returns:
                    count (int): Queries with "pgp_pub_decrypt" in the WHERE clause
    """
    count = 0
    for query in captured.captured_queries:
        sql = query["sql"]
        if " WHERE " not in sql:
            continue
        if "pgp_pub_decrypt" in sql.split(" WHERE ", 1)[1]:
            count += 1
    return count


def _resolve_with_decrypt_count(customer: Customer) -> tuple[list[int], int]:
    """
    Resolve a customer's group and count the decrypt-filter queries it runs.

            Parameters:
                    customer (Customer): Customer to resolve

            Returns:
                    result (tuple): Grouped customer ids and decrypt-filter count
    """
    with CaptureQueriesContext(connection) as captured:
        grouped_ids = _resolve_customer_group_customer_ids(customer)
    return grouped_ids, _count_decrypt_filter_queries(captured)


def _create_solo_customer(hetu: str, last_name: str = "Benchmarkila") -> Customer:
    """
    Create a solo customer with the given hetu and last name.

            Parameters:
                    hetu (str): Primary profile hetu
                    last_name (str): Primary profile last name

            Returns:
                    customer (Customer): Created customer without secondary profile
    """
    return CustomerFactory(
        primary_profile=ProfileFactory(
            last_name=last_name, national_identification_number=hetu
        ),
        secondary_profile=None,
    )


_DISTINCT_HETUS = [
    "010101A111A",
    "020202A222B",
    "030303A333C",
    "040404A444D",
    "050505A555E",
]


@pytest.mark.django_db
def test_get_customer_api_list_groups_distinct_customers_with_one_decrypt_query(
    sales_ui_salesperson_api_client,
):
    """
    List groups all matching customers with a single hetu decrypt query.

    - Five solo customers match the last_name filter, each with a distinct hetu.
    - Exactly one query filters on a decrypted value.
    - All five customers are returned as separate rows.
    """
    for hetu in _DISTINCT_HETUS:
        _create_solo_customer(hetu)

    with CaptureQueriesContext(connection) as captured:
        response = sales_ui_salesperson_api_client.get(
            reverse("customer:sales-customer-list"),
            data={"last_name": "Benchmarkila"},
            format="json",
        )

    assert response.status_code == status.HTTP_200_OK
    assert len(response.data) == 5
    assert _count_decrypt_filter_queries(captured) == 1


@pytest.mark.django_db
def test_get_customer_api_list_groups_duplicates_with_one_decrypt_query(
    sales_ui_salesperson_api_client,
):
    """
    List deduplicates a safe-solo pair using a single hetu decrypt query.

    - Two solo customers share a hetu; three others have distinct hetus.
    - All five match the last_name filter.
    - Exactly one decrypt-filter query runs and four rows are returned.
    """
    shared_hetu = "311299A1234"
    customer_1 = _create_solo_customer(shared_hetu)
    customer_2 = _create_solo_customer(shared_hetu)
    for hetu in _DISTINCT_HETUS[:3]:
        _create_solo_customer(hetu)

    with CaptureQueriesContext(connection) as captured:
        response = sales_ui_salesperson_api_client.get(
            reverse("customer:sales-customer-list"),
            data={"last_name": "Benchmarkila"},
            format="json",
        )

    assert response.status_code == status.HTTP_200_OK
    assert len(response.data) == 4
    returned_ids = {item["id"] for item in response.data}
    assert min(customer_1.id, customer_2.id) in returned_ids
    assert max(customer_1.id, customer_2.id) not in returned_ids
    assert _count_decrypt_filter_queries(captured) == 1


@pytest.mark.django_db
def test_get_customer_api_list_repeat_request_uses_cached_groups(
    sales_ui_salesperson_api_client,
):
    """
    Repeated identical list request reuses cached customer groups.

    - Five solo customers with distinct hetus match the last_name filter.
    - First request resolves and caches the groups.
    - Second identical request runs no decrypt-filter query.
    """
    for hetu in _DISTINCT_HETUS:
        _create_solo_customer(hetu)
    url = reverse("customer:sales-customer-list")
    params = {"last_name": "Benchmarkila"}

    first_response = sales_ui_salesperson_api_client.get(
        url, data=params, format="json"
    )
    with CaptureQueriesContext(connection) as captured:
        second_response = sales_ui_salesperson_api_client.get(
            url, data=params, format="json"
        )

    assert first_response.status_code == status.HTTP_200_OK
    assert second_response.status_code == status.HTTP_200_OK
    assert second_response.data == first_response.data
    assert _count_decrypt_filter_queries(captured) == 0


@pytest.mark.django_db
def test_resolve_group_couple_runs_one_decrypt_query():
    """
    Couple customer group is resolved with one hetu decrypt query.

    - Customer has distinct hetus on primary and secondary profiles.
    - Cache is cold.
    - Exactly one decrypt-filter query runs and result is [customer.id].
    """
    customer = CustomerFactory(
        primary_profile=ProfileFactory(national_identification_number="150190A111K"),
        secondary_profile=ProfileFactory(national_identification_number="200292A222L"),
    )

    grouped_ids, decrypt_count = _resolve_with_decrypt_count(customer)

    assert grouped_ids == [customer.id]
    assert decrypt_count == 1


@pytest.mark.django_db
def test_resolve_group_cache_invalidated_by_profile_save():
    """
    Saving any profile invalidates cached customer groups.

    - Group for customer A is resolved and cached.
    - An unrelated profile is created (saved).
    - Next resolve for A runs one decrypt-filter query again.
    """
    customer_a = _create_solo_customer("311299A1234")
    _resolve_with_decrypt_count(customer_a)

    ProfileFactory()

    grouped_ids, decrypt_count = _resolve_with_decrypt_count(customer_a)

    assert grouped_ids == [customer_a.id]
    assert decrypt_count == 1


@pytest.mark.django_db
def test_resolve_group_cache_invalidated_by_customer_save():
    """
    Saving any customer invalidates cached customer groups.

    - Unrelated customer exists before the group for customer A is cached.
    - Unrelated customer is saved.
    - Next resolve for A runs one decrypt-filter query again.
    """
    customer_a = _create_solo_customer("311299A1234")
    other_customer = _create_solo_customer("010101A111A", last_name="Muu")
    _resolve_with_decrypt_count(customer_a)

    other_customer.additional_information = "changed"
    other_customer.save()

    grouped_ids, decrypt_count = _resolve_with_decrypt_count(customer_a)

    assert grouped_ids == [customer_a.id]
    assert decrypt_count == 1


@pytest.mark.django_db
def test_resolve_group_cache_invalidated_by_customer_delete():
    """
    Deleting any customer invalidates cached customer groups.

    - Unrelated customer exists before the group for customer A is cached.
    - Unrelated customer is deleted.
    - Next resolve for A runs one decrypt-filter query again.
    """
    customer_a = _create_solo_customer("311299A1234")
    other_customer = _create_solo_customer("010101A111A", last_name="Muu")
    _resolve_with_decrypt_count(customer_a)

    other_customer.delete()

    grouped_ids, decrypt_count = _resolve_with_decrypt_count(customer_a)

    assert grouped_ids == [customer_a.id]
    assert decrypt_count == 1


@pytest.mark.django_db
def test_resolve_group_cache_kept_without_saves():
    """
    Cached customer group is reused when nothing is saved in between.

    - Group for customer A is resolved and cached.
    - No customer or profile is saved or deleted.
    - Next resolve for A runs no decrypt-filter query.
    """
    customer_a = _create_solo_customer("311299A1234")
    _resolve_with_decrypt_count(customer_a)

    grouped_ids, decrypt_count = _resolve_with_decrypt_count(customer_a)

    assert grouped_ids == [customer_a.id]
    assert decrypt_count == 0


@pytest.mark.django_db
def test_resolve_group_split_is_visible_immediately_after_save():
    """
    Breaking a cached safe-solo group is visible without waiting for the TTL.

    - Safe-solo group A,B is resolved and cached.
    - B gets a secondary profile with another hetu and is saved.
    - Next resolve for A returns only [A.id].
    """
    shared_hetu = "311299A1234"
    customer_a = _create_solo_customer(shared_hetu)
    customer_b = _create_solo_customer(shared_hetu)
    assert _resolve_customer_group_customer_ids(customer_a) == sorted(
        [customer_a.id, customer_b.id]
    )

    customer_b.secondary_profile = ProfileFactory(
        national_identification_number="200292A222L"
    )
    customer_b.save()

    assert _resolve_customer_group_customer_ids(customer_a) == [customer_a.id]


@pytest.mark.django_db
def test_invalidate_customer_groups_can_be_called_directly():
    """
    invalidate_customer_groups is a callable module-level function.

    - Group for customer A is resolved and cached.
    - invalidate_customer_groups() is called directly.
    - Next resolve for A runs one decrypt-filter query again.
    """
    from customer.api.sales.views import invalidate_customer_groups

    customer_a = _create_solo_customer("311299A1234")
    _resolve_with_decrypt_count(customer_a)

    invalidate_customer_groups()

    _, decrypt_count = _resolve_with_decrypt_count(customer_a)

    assert decrypt_count == 1


def _create_reservation_revaluation(
    reservation, end_date: date, start_payment: str, end_payment: str
):
    """
    Create a revaluation with explicit values for a reservation.

            Parameters:
                    reservation (ApartmentReservation): Owning reservation
                    end_date (date): Revaluation end date
                    start_payment (str): start_right_of_occupancy_payment
                    end_payment (str): end_right_of_occupancy_payment

            Returns:
                    revaluation (ApartmentRevaluation): Created revaluation
    """
    return ApartmentRevaluationFactory(
        apartment_reservation=reservation,
        start_date=end_date - timedelta(days=365),
        end_date=end_date,
        start_cost_index_value=Decimal("100.00"),
        end_cost_index_value=Decimal("110.00"),
        start_right_of_occupancy_payment=Decimal(start_payment),
        end_right_of_occupancy_payment=Decimal(end_payment),
        alteration_work=Decimal("10.00"),
    )


def _get_reservations_page(client, customer: Customer, page_size: int):
    """
    Fetch one reservations page and capture the queries it runs.

            Parameters:
                    client (APIClient): Authenticated sales UI client
                    customer (Customer): Customer whose reservations are listed
                    page_size (int): Requested page size

            Returns:
                    result (tuple): Response and captured queries context
    """
    with CaptureQueriesContext(connection) as captured:
        response = client.get(
            reverse(
                "customer:sales-customer-apartment-reservations",
                args=(customer.pk,),
            )
            + f"?page_size={page_size}",
            format="json",
        )
    return response, captured


@pytest.mark.django_db
def test_customer_apartment_reservations_query_count_independent_of_page_size(
    sales_ui_salesperson_api_client,
):
    """
    Reservation page query count does not grow with the number of rows.

    - Customer has 12 reservations on one apartment, each with a PAYMENT_1
    - Some reservations have their own revaluation; other reservations on the
      apartment have revaluations before and after the PAYMENT_1 due dates
    - Group cache and other per-request caches are warmed first
    - page_size=2 and page_size=10 run the same number of queries
    - apartment_right_of_occupancy_payment matches the query-based function
    """
    apartment = ApartmentDocumentFactory(right_of_occupancy_payment=123_400)
    customer = CustomerFactory()
    reservations = []
    for position in range(1, 13):
        reservation = ApartmentReservationFactory(
            apartment_uuid=apartment.uuid,
            customer=customer,
            list_position=position,
            queue_position=position,
            state=ApartmentReservationState.SUBMITTED,
        )
        ApartmentInstallmentFactory(
            apartment_reservation=reservation,
            type=InstallmentType.PAYMENT_1,
            due_date=date(2021, 1, 1) + timedelta(days=60 * position),
        )
        if position % 3 == 0:
            _create_reservation_revaluation(
                reservation, date(2020, 6, 1), f"{position}000.00", "9999.00"
            )
        reservations.append(reservation)
    for list_position, end_date, end_payment in [
        (13, date(2021, 3, 1), "2000.00"),
        (14, date(2022, 1, 1), "2500.00"),
        (15, date(2030, 1, 1), "3000.00"),
    ]:
        _create_reservation_revaluation(
            ApartmentReservationFactory(
                apartment_uuid=apartment.uuid, list_position=list_position
            ),
            end_date,
            "1500.00",
            end_payment,
        )
    _resolve_customer_group_customer_ids(customer)

    with patch("apartment.elastic.queries.get_apartment", return_value=apartment):
        warmup_response, _ = _get_reservations_page(
            sales_ui_salesperson_api_client, customer, 1
        )
        small_response, small_captured = _get_reservations_page(
            sales_ui_salesperson_api_client, customer, 2
        )
        large_response, large_captured = _get_reservations_page(
            sales_ui_salesperson_api_client, customer, 10
        )

    assert warmup_response.status_code == status.HTTP_200_OK
    assert small_response.status_code == status.HTTP_200_OK
    assert large_response.status_code == status.HTTP_200_OK
    assert len(small_response.data["results"]) == 2
    assert len(large_response.data["results"]) == 10
    assert len(large_captured.captured_queries) == len(small_captured.captured_queries)
    for row in large_response.data["results"]:
        assert row["apartment_right_of_occupancy_payment"] == (
            reservation_right_of_occupancy_payment(
                row["id"], apartment.uuid, apartment.right_of_occupancy_payment
            )
        )
