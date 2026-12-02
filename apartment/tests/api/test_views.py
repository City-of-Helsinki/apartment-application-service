import codecs
import csv
import io
import re
import uuid
from datetime import datetime, timedelta
from unittest.mock import patch
from urllib.parse import quote, urlencode

import pytest
from django.urls import reverse

from apartment.models import ProjectExtraData
from apartment.tests.factories import add_to_store, ApartmentDocumentFactory
from application_form.enums import (
    ApartmentReservationCancellationReason,
    ApartmentReservationState,
    ApplicationType,
)
from application_form.models import ApartmentReservation
from application_form.services.application import cancel_reservation
from application_form.services.lottery.machine import distribute_apartments
from application_form.services.queue import add_application_to_queues
from application_form.tests.conftest import generate_apartments
from application_form.tests.factories import (
    ApartmentReservationFactory,
    ApplicationApartmentFactory,
    ApplicationFactory,
    LotteryEventFactory,
)
from customer.tests.factories import CustomerFactory
from users.enums import UserKeyValueKeys
from users.models import UserKeyValue
from users.tests.utils import assert_customer_match_data


def _store_apartment(apartment):
    add_to_store([apartment])
    return apartment


def _read_csv_response_rows(response):
    decoded_content = response.content.decode("utf-8-sig")
    rows = list(csv.reader(io.StringIO(decoded_content), delimiter=";"))
    if rows and rows[0] and rows[0][0] == "sep=":
        return rows[1:]
    return rows


@pytest.mark.django_db
@pytest.mark.usefixtures("elastic_apartments")
def test_apartment_list_get_unauthorized(
    user_api_client, drupal_salesperson_api_client
):
    response = user_api_client.get(reverse("apartment:apartment-list"), format="json")
    assert response.status_code == 403

    response = drupal_salesperson_api_client.get(
        reverse("apartment:apartment-list"), format="json"
    )
    assert response.status_code == 403


@pytest.mark.django_db
@pytest.mark.usefixtures("elastic_apartments")
def test_apartment_list_get(sales_ui_salesperson_api_client):
    response = sales_ui_salesperson_api_client.get(
        reverse("apartment:apartment-list"), format="json"
    )
    assert response.status_code == 200
    assert len(response.data) > 0


@pytest.mark.django_db
def test_apartment_list_get_with_project_uuid(
    sales_ui_salesperson_api_client, elastic_project_with_5_apartments
):
    project_uuid, apartments = elastic_project_with_5_apartments
    data = {"project_uuid": project_uuid}
    response = sales_ui_salesperson_api_client.get(
        reverse("apartment:apartment-list"),
        data=data,
        format="json",
    )
    assert response.status_code == 200
    assert len(response.data) == 5
    assert response.data[0].get("uuid") == apartments[0].uuid


@pytest.mark.django_db
@pytest.mark.usefixtures("elastic_apartments")
def test_project_list_get_unauthorized(user_api_client):
    response = user_api_client.get(reverse("apartment:project-list"), format="json")
    assert response.status_code == 403


@pytest.mark.django_db
@pytest.mark.usefixtures("elastic_apartments")
def test_project_list_get(sales_ui_salesperson_api_client):
    response = sales_ui_salesperson_api_client.get(
        reverse("apartment:project-list"), format="json"
    )

    assert response.status_code == 200
    assert response.data["count"] > 0
    assert len(response.data["results"]) > 0


@pytest.mark.django_db
def test_project_list_prioritizes_published_projects(
    sales_ui_salesperson_api_client,
):
    published_project = ApartmentDocumentFactory(project_published=True)
    unpublished_project = ApartmentDocumentFactory(project_published=False)
    add_to_store([published_project, unpublished_project])

    response = sales_ui_salesperson_api_client.get(
        f"{reverse('apartment:project-list')}?page_size=50",
        format="json",
    )

    assert response.status_code == 200
    result_uuids = [item["uuid"] for item in response.data["results"]]

    assert str(published_project.project_uuid) in result_uuids
    assert str(unpublished_project.project_uuid) in result_uuids
    assert result_uuids.index(str(published_project.project_uuid)) < result_uuids.index(
        str(unpublished_project.project_uuid)
    )


@pytest.mark.django_db
def test_project_list_excludes_archived_by_default(sales_ui_salesperson_api_client):
    active_project = ApartmentDocumentFactory(project_archived=False)
    archived_project = ApartmentDocumentFactory(project_archived=True)
    add_to_store([active_project, archived_project])

    response = sales_ui_salesperson_api_client.get(
        reverse("apartment:project-list"), format="json"
    )

    assert response.status_code == 200
    result_uuids = {item["uuid"] for item in response.data["results"]}
    assert str(active_project.project_uuid) in result_uuids
    assert str(archived_project.project_uuid) not in result_uuids


@pytest.mark.django_db
def test_project_list_include_archived_returns_archived_projects(
    sales_ui_salesperson_api_client,
):
    active_project = ApartmentDocumentFactory(project_archived=False)
    archived_project = ApartmentDocumentFactory(project_archived=True)
    add_to_store([active_project, archived_project])

    response = sales_ui_salesperson_api_client.get(
        f"{reverse('apartment:project-list')}?include_archived=true",
        format="json",
    )

    assert response.status_code == 200
    result_uuids = {item["uuid"] for item in response.data["results"]}
    assert str(active_project.project_uuid) in result_uuids
    assert str(archived_project.project_uuid) in result_uuids


@pytest.mark.django_db
def test_project_list_archived_only_returns_only_archived_projects(
    sales_ui_salesperson_api_client,
):
    active_project = ApartmentDocumentFactory(project_archived=False)
    archived_project = ApartmentDocumentFactory(project_archived=True)
    add_to_store([active_project, archived_project])

    response = sales_ui_salesperson_api_client.get(
        f"{reverse('apartment:project-list')}?archived_only=true",
        format="json",
    )

    assert response.status_code == 200
    result_uuids = {item["uuid"] for item in response.data["results"]}
    assert str(archived_project.project_uuid) in result_uuids
    assert str(active_project.project_uuid) not in result_uuids


@pytest.mark.django_db
def test_project_list_forwards_include_archived_to_projects_query(
    sales_ui_salesperson_api_client, monkeypatch
):
    captured_filters = {}

    def _mock_get_projects(**filters):
        captured_filters.update(filters)
        return []

    monkeypatch.setattr("apartment.api.views.get_projects", _mock_get_projects)

    response = sales_ui_salesperson_api_client.get(
        f"{reverse('apartment:project-list')}?include_archived=true",
        format="json",
    )

    assert response.status_code == 200
    assert captured_filters == {"include_archived": True}


@pytest.mark.django_db
def test_project_list_archived_only_has_priority_over_include_archived(
    sales_ui_salesperson_api_client, monkeypatch
):
    captured_filters = {}

    def _mock_get_projects(**filters):
        captured_filters.update(filters)
        return []

    monkeypatch.setattr("apartment.api.views.get_projects", _mock_get_projects)

    response = sales_ui_salesperson_api_client.get(
        f"{reverse('apartment:project-list')}"
        "?include_archived=true&archived_only=true",
        format="json",
    )

    assert response.status_code == 200
    assert captured_filters == {"archived_only": True}


@pytest.mark.django_db
@pytest.mark.usefixtures("elastic_apartments")
def test_get_correct_project_data(sales_ui_salesperson_api_client):
    project = ApartmentDocumentFactory()
    add_to_store([project])

    response = sales_ui_salesperson_api_client.get(
        reverse(
            "apartment:project-detail", kwargs={"project_uuid": project.project_uuid}
        ),
        format="json",
    )
    assert response.status_code == 200

    assert response.data["uuid"] == str(project.project_uuid)


@pytest.mark.django_db
@pytest.mark.usefixtures("elastic_apartments")
def test_project_all_fields_are_present(sales_ui_salesperson_api_client):
    project = ApartmentDocumentFactory()
    add_to_store([project])
    response = sales_ui_salesperson_api_client.get(
        reverse(
            "apartment:project-detail", kwargs={"project_uuid": project.project_uuid}
        ),
        format="json",
    )
    assert response.status_code == 200

    for key, value in response.data.items():
        assert value != ""


@pytest.mark.django_db
@pytest.mark.usefixtures("elastic_apartments")
def test_project_list_some_fields_are_empty(sales_ui_salesperson_api_client):
    project = ApartmentDocumentFactory(
        project_description="Project description",
    )
    add_to_store([project])

    response = sales_ui_salesperson_api_client.get(
        f"{reverse('apartment:project-list')}?page_size=50",
        format="json",
    )

    project_data = [
        pr for pr in response.data["results"] if pr["uuid"] == str(project.project_uuid)
    ][0]

    assert project_data["description"] == "Project description"
    assert response.status_code == 200


@pytest.mark.django_db
@pytest.mark.usefixtures("elastic_apartments")
def test_project_list_handle_missing_fields(sales_ui_salesperson_api_client):
    project = ApartmentDocumentFactory()
    del project.project_holding_type

    # FIXME: ValueError: could not convert string to float: ''
    project.project_coordinate_lat = ""

    add_to_store([project])

    response = sales_ui_salesperson_api_client.get(
        f"{reverse('apartment:project-list')}?page_size=50", format="json"
    )

    assert response.status_code == 200
    assert len(response.data["results"]) > 0
    project_data = next(
        data
        for data in response.data["results"]
        if data["uuid"] == str(project.project_uuid)
    )
    assert project_data["coordinate_lat"] is None
    assert project_data["holding_type"] is None


@pytest.mark.django_db
def test_project_list_contains_apartment_sale_state_counts(
    sales_ui_salesperson_api_client, elasticsearch
):
    apartments = []
    try:
        first_apartment = ApartmentDocumentFactory(
            apartment_state_of_sale="RESERVED",
            project_apartment_count=4,
        )
        apartments.append(first_apartment)

        apartments.append(
            ApartmentDocumentFactory(
                project_uuid=first_apartment.project_uuid,
                apartment_state_of_sale="RESERVED",
                project_apartment_count=4,
            )
        )
        apartments.append(
            ApartmentDocumentFactory(
                project_uuid=first_apartment.project_uuid,
                apartment_state_of_sale="FREE_FOR_RESERVATIONS",
                project_apartment_count=4,
            )
        )
        apartments.append(
            ApartmentDocumentFactory(
                project_uuid=first_apartment.project_uuid,
                apartment_state_of_sale="RESERVED",
                project_apartment_count=4,
            )
        )

        ApartmentReservationFactory(
            apartment_uuid=first_apartment.uuid,
            state=ApartmentReservationState.SOLD,
            list_position=1,
            queue_position=1,
        )
        ApartmentReservationFactory(
            apartment_uuid=apartments[1].uuid,
            state=ApartmentReservationState.RESERVED,
            list_position=1,
            queue_position=1,
        )
        ApartmentReservationFactory(
            apartment_uuid=apartments[2].uuid,
            state=ApartmentReservationState.RESERVED,
            list_position=1,
            queue_position=1,
        )
        ApartmentReservationFactory(
            apartment_uuid=apartments[2].uuid,
            state=ApartmentReservationState.OFFERED,
            list_position=2,
            queue_position=2,
        )

        response = sales_ui_salesperson_api_client.get(
            reverse("apartment:project-list"), format="json"
        )

        assert response.status_code == 200

        project = next(
            item
            for item in response.data["results"]
            if item["uuid"] == str(first_apartment.project_uuid)
        )
        assert project["apartment_count"] == 4
        assert project["sold_apartment_count"] == 1
        assert project["reserved_apartment_count"] == 2
        assert project["free_apartment_count"] == 1
    finally:
        for apartment in apartments:
            apartment.delete(refresh=True)


@pytest.mark.django_db
def test_project_list_uses_reservation_states_instead_of_elastic_sale_state(
    sales_ui_salesperson_api_client, elasticsearch
):
    apartment = ApartmentDocumentFactory(
        apartment_state_of_sale="SOLD",
        project_apartment_count=1,
    )

    try:
        response = sales_ui_salesperson_api_client.get(
            reverse("apartment:project-list"), format="json"
        )

        assert response.status_code == 200

        project = next(
            item
            for item in response.data["results"]
            if item["uuid"] == str(apartment.project_uuid)
        )
        assert project["apartment_count"] == 1
        assert project["sold_apartment_count"] == 0
        assert project["reserved_apartment_count"] == 0
        assert project["free_apartment_count"] == 1
    finally:
        apartment.delete(refresh=True)


@pytest.mark.django_db
def test_project_list_is_paginated(sales_ui_salesperson_api_client, elasticsearch):
    apartments = []
    try:
        for i in range(12):
            apartments.append(
                ApartmentDocumentFactory(
                    project_housing_company=f"HC {i:02d}",
                    project_apartment_count=1,
                )
            )
        add_to_store(apartments)

        response = sales_ui_salesperson_api_client.get(
            reverse("apartment:project-list"),
            data={"page": 1, "page_size": 10},
            format="json",
        )

        assert response.status_code == 200
        assert response.data["count"] >= 12
        assert len(response.data["results"]) == 10
        assert response.data["next"] is not None

        response_page_2 = sales_ui_salesperson_api_client.get(
            reverse("apartment:project-list"),
            data={"page": 2, "page_size": 10},
            format="json",
        )
        assert response_page_2.status_code == 200
        assert len(response_page_2.data["results"]) >= 2
    finally:
        for apartment in apartments:
            apartment.delete(refresh=True)


@pytest.mark.django_db
def test_project_list_archived_only_is_paginated(
    sales_ui_salesperson_api_client, elasticsearch
):
    apartments = []
    try:
        for i in range(3):
            apartments.append(
                ApartmentDocumentFactory(
                    project_housing_company=f"Archived HC {i:02d}",
                    project_archived=True,
                    project_apartment_count=1,
                )
            )
        for i in range(2):
            apartments.append(
                ApartmentDocumentFactory(
                    project_housing_company=f"Active HC {i:02d}",
                    project_archived=False,
                    project_apartment_count=1,
                )
            )
        add_to_store(apartments)

        response = sales_ui_salesperson_api_client.get(
            reverse("apartment:project-list"),
            data={"page": 1, "page_size": 2, "archived_only": True},
            format="json",
        )

        assert response.status_code == 200
        assert response.data["count"] == 3
        assert len(response.data["results"]) == 2
        assert response.data["next"] is not None
        page_1_uuids = {item["uuid"] for item in response.data["results"]}
        archived_uuids = {
            str(apartment.project_uuid)
            for apartment in apartments
            if apartment.project_archived
        }
        assert page_1_uuids.issubset(archived_uuids)

        response_page_2 = sales_ui_salesperson_api_client.get(
            reverse("apartment:project-list"),
            data={"page": 2, "page_size": 2, "archived_only": True},
            format="json",
        )

        assert response_page_2.status_code == 200
        assert response_page_2.data["count"] == 3
        assert len(response_page_2.data["results"]) == 1
        assert response_page_2.data["previous"] is not None
        page_2_uuids = {item["uuid"] for item in response_page_2.data["results"]}
        assert page_2_uuids.issubset(archived_uuids)
    finally:
        for apartment in apartments:
            apartment.delete(refresh=True)


@pytest.mark.django_db
def test_project_list_sale_state_counts_only_calculated_for_current_page(
    sales_ui_salesperson_api_client, elasticsearch
):
    apartments = []
    try:
        for i in range(5):
            apartments.append(
                ApartmentDocumentFactory(
                    project_housing_company=f"Paged {i}",
                    project_apartment_count=1,
                )
            )
        add_to_store(apartments)

        with patch(
            "apartment.api.views.get_project_apartment_sale_state_counts",
            return_value={},
        ) as mocked:
            response = sales_ui_salesperson_api_client.get(
                reverse("apartment:project-list"),
                data={"page": 1, "page_size": 2},
                format="json",
            )

        assert response.status_code == 200
        assert len(response.data["results"]) == 2
        mocked.assert_called_once()
        called_uuids = set(mocked.call_args[0][0])
        returned_uuids = {item["uuid"] for item in response.data["results"]}
        assert called_uuids == returned_uuids
    finally:
        for apartment in apartments:
            apartment.delete(refresh=True)


@pytest.mark.django_db
@pytest.mark.usefixtures("elastic_apartments")
def test_selected_project_list_get_unauthorized(user_api_client):
    response = user_api_client.get(
        reverse("apartment:report-selected-project-list"), format="json"
    )
    assert response.status_code == 403


@pytest.mark.django_db
@pytest.mark.usefixtures("elastic_apartments")
def test_selected_project_list_get(
    sales_ui_salesperson_api_client,
    elastic_project_with_5_apartments,
):
    project_uuid, apartments = elastic_project_with_5_apartments

    # should initially return no projects when there are no projects saved yet
    response = sales_ui_salesperson_api_client.get(
        reverse("apartment:report-selected-project-list"), format="json"
    )
    assert response.status_code == 200
    assert len(response.data) == 0

    UserKeyValue.objects.create(
        user=sales_ui_salesperson_api_client.user,
        key=UserKeyValueKeys.INCLUDE_SALES_REPORT_PROJECT_UUID.value,
        value=project_uuid,
    )

    # should only return saved project_uuids
    response = sales_ui_salesperson_api_client.get(
        reverse("apartment:report-selected-project-list"), format="json"
    )
    assert response.status_code == 200
    assert project_uuid in [p["uuid"] for p in response.data]


@pytest.mark.django_db
@pytest.mark.parametrize("lottery_exists", (True, False))
def test_project_detail_lottery_completed_at_field(
    sales_ui_salesperson_api_client, elastic_project_with_5_apartments, lottery_exists
):
    project_uuid, apartments = elastic_project_with_5_apartments

    if lottery_exists:
        lottery_event = LotteryEventFactory(apartment_uuid=apartments[0].uuid)

    url = reverse(
        "apartment:project-detail",
        kwargs={"project_uuid": project_uuid},
    )
    response = sales_ui_salesperson_api_client.get(url, format="json")
    assert response.status_code == 200

    assert response.data["lottery_completed_at"] == (
        lottery_event.timestamp if lottery_exists else None
    )


@pytest.mark.django_db
@pytest.mark.parametrize("applications_exist", (True, False))
def test_project_detail_application_count_field(
    sales_ui_salesperson_api_client,
    elastic_project_with_5_apartments,
    applications_exist,
):
    project_uuid, apartments = elastic_project_with_5_apartments

    if applications_exist:
        # two applications, the first one is for two apartments which should not matter
        application_1 = ApplicationFactory()
        ApplicationApartmentFactory(
            application=application_1,
            apartment_uuid=apartments[0].uuid,
            priority_number=1,
        )
        ApplicationApartmentFactory(
            application=application_1,
            apartment_uuid=apartments[1].uuid,
            priority_number=2,
        )
        application_2 = ApplicationFactory()
        ApplicationApartmentFactory(
            application=application_2,
            apartment_uuid=apartments[2].uuid,
            priority_number=1,
        )

    # another project application that should not be counted
    ApplicationApartmentFactory()

    url = reverse(
        "apartment:project-detail",
        kwargs={"project_uuid": project_uuid},
    )
    response = sales_ui_salesperson_api_client.get(url, format="json")
    assert response.status_code == 200

    assert response.data["application_count"] == (2 if applications_exist else 0)


@pytest.mark.django_db
def test_project_get_with_project_uuid_unauthorized(
    user_api_client, elastic_project_with_5_apartments
):
    project_uuid, _ = elastic_project_with_5_apartments
    response = user_api_client.get(
        reverse("apartment:project-detail", kwargs={"project_uuid": project_uuid}),
        format="json",
    )
    assert response.status_code == 403


@pytest.mark.django_db
def test_project_detail_returns_all_apartments(
    sales_ui_salesperson_api_client, elastic_project_with_5_apartments
):
    project_uuid = uuid.uuid4()
    apartments = [
        ApartmentDocumentFactory(apartment_published=True, project_uuid=project_uuid)
        for _ in range(4)
    ]
    # One unpublished apartment
    unpublished_apartment = ApartmentDocumentFactory(
        apartment_published=False, project_uuid=project_uuid
    )
    apartments.append(unpublished_apartment)
    add_to_store(apartments)

    response = sales_ui_salesperson_api_client.get(
        reverse("apartment:project-detail", kwargs={"project_uuid": project_uuid}),
        format="json",
    )
    assert response.status_code == 200
    assert response.data
    assert response.data.get("apartments")
    assert len(response.data.get("apartments")) == len(apartments)


@pytest.mark.django_db
def test_project_get_with_project_uuid(
    sales_ui_salesperson_api_client, elastic_project_with_5_apartments
):
    project_uuid, _ = elastic_project_with_5_apartments
    response = sales_ui_salesperson_api_client.get(
        reverse("apartment:project-detail", kwargs={"project_uuid": project_uuid}),
        format="json",
    )

    assert response.status_code == 200
    assert response.data
    assert response.data.get("uuid") == str(project_uuid)
    assert response.data.get("apartments")
    assert len(response.data.get("apartments")) == 5
    assert response.data.get("apartments")[0].get("url")


@pytest.mark.django_db
def test_project_get_with_project_uuid_not_exist(sales_ui_salesperson_api_client):
    response = sales_ui_salesperson_api_client.get(
        reverse("apartment:project-detail", kwargs={"project_uuid": uuid.uuid4()}),
        format="json",
    )
    assert response.status_code == 404


def _assert_apartment_reservations_data(reservations):
    for reservation in reservations:
        assert "priority_number" in reservation
        assert "has_children" in reservation
        reservation_obj = ApartmentReservation.objects.get(pk=reservation["id"])

        if (
            reservation["state"] == ApartmentReservationState.CANCELED.value
            and reservation_obj.state_change_events.count() > 0
        ):
            assert reservation["cancellation_reason"] is not None
            assert reservation["cancellation_timestamp"] is not None


@pytest.mark.django_db
def test_project_detail_apartment_reservations(
    sales_ui_salesperson_api_client, elastic_project_with_5_apartments
):
    expect_apartments_count = 5

    project_uuid, apartments = elastic_project_with_5_apartments
    for apartment in apartments:
        ApartmentReservationFactory(
            apartment_uuid=apartment.uuid,
            list_position=1,
            queue_position=None,
            state=ApartmentReservationState.CANCELED,
        )
        ApartmentReservationFactory(
            apartment_uuid=apartment.uuid,
            list_position=2,
            queue_position=1,
            state=ApartmentReservationState.RESERVED,
        )
        for i in range(2, 5):
            ApartmentReservationFactory(
                apartment_uuid=apartment.uuid,
                list_position=i + 1,
                queue_position=i,
                state=ApartmentReservationState.SUBMITTED,
            )

    response = sales_ui_salesperson_api_client.get(
        reverse("apartment:project-detail", kwargs={"project_uuid": project_uuid}),
        format="json",
    )
    assert response.status_code == 200
    assert response.data

    assert response.data["apartments"]
    apartments_data = response.data["apartments"]
    assert len(apartments_data) == expect_apartments_count

    apartments = {apartment.uuid: apartment for apartment in apartments}
    for apartment_data in apartments_data:
        expect_apartment_data = apartments[apartment_data["apartment_uuid"]]
        assert (
            apartment_data["apartment_number"] == expect_apartment_data.apartment_number
        )
        assert (
            apartment_data["apartment_structure"]
            == expect_apartment_data.apartment_structure
        )
        assert apartment_data["living_area"] == expect_apartment_data.living_area
        assert apartment_data["reservation_count"] == 4

        _assert_apartment_reservations_data([apartment_data["winning_reservation"]])
        assert_customer_match_data(
            ApartmentReservation.objects.get(
                id=apartment_data["winning_reservation"]["id"]
            ).customer,
            apartment_data["winning_reservation"]["customer"],
            compact=True,
        )
        assert apartment_data["winning_reservation"]["state"] == "reserved"


@pytest.mark.django_db
def test_project_detail_apartment_reservations_has_children(
    sales_ui_salesperson_api_client, elastic_project_with_5_apartments
):
    expect_apartments_count = 5

    project_uuid, apartments = elastic_project_with_5_apartments
    for apartment in apartments:
        ApartmentReservationFactory(
            apartment_uuid=apartment.uuid,
            list_position=1,
            queue_position=1,
            state=ApartmentReservationState.SUBMITTED,
        )
        ApartmentReservationFactory(
            apartment_uuid=apartment.uuid,
            list_position=2,
            queue_position=2,
            application_apartment=None,
            state=ApartmentReservationState.SUBMITTED,
        )
    response = sales_ui_salesperson_api_client.get(
        reverse("apartment:project-detail", kwargs={"project_uuid": project_uuid}),
        format="json",
    )
    assert response.status_code == 200
    assert response.data

    assert response.data["apartments"]
    apartments_data = response.data["apartments"]
    assert len(apartments_data) == expect_apartments_count

    for apartment_data in apartments_data:
        _assert_apartment_reservations_data([apartment_data["winning_reservation"]])


@pytest.mark.django_db
def test_project_detail_apartment_reservations_multiple_winning(
    sales_ui_salesperson_api_client, elastic_project_with_5_apartments
):
    project_uuid, apartments = elastic_project_with_5_apartments
    customer = CustomerFactory()
    app1 = ApplicationFactory(
        type=ApplicationType.HITAS, customer=customer, has_children=False
    )
    app2 = ApplicationFactory(type=ApplicationType.HITAS)

    high_priority_app = ApplicationFactory(
        type=ApplicationType.HITAS, has_children=True
    )

    # Customer of app1 will win the apartments[1]
    # (apartments[0] will be cancelled due to lower priority)
    app1.application_apartments.create(
        apartment_uuid=apartments[0].uuid, priority_number=3
    )
    app1.application_apartments.create(
        apartment_uuid=apartments[1].uuid, priority_number=2
    )
    app1.application_apartments.create(
        apartment_uuid=apartments[2].uuid, priority_number=1
    )
    # Higher priority wins the apartments[2]
    high_priority_app.application_apartments.create(
        apartment_uuid=apartments[2].uuid, priority_number=1
    )

    # Customer of app2 win apartments[3]
    app2.application_apartments.create(
        apartment_uuid=apartments[3].uuid, priority_number=1
    )

    add_application_to_queues(app1)
    add_application_to_queues(app2)
    add_application_to_queues(high_priority_app)
    distribute_apartments(project_uuid)
    response = sales_ui_salesperson_api_client.get(
        reverse("apartment:project-detail", kwargs={"project_uuid": project_uuid}),
        format="json",
    )
    assert response.status_code == 200
    apartments_data = response.data["apartments"]
    for apartment_data in apartments_data:
        if apartment_data["winning_reservation"]:
            assert not apartment_data["winning_reservation"][
                "has_multiple_winning_apartments"
            ]


@pytest.mark.django_db
def test_apartment_detail_reservations(
    sales_ui_salesperson_api_client, elastic_project_with_5_apartments
):
    project_uuid, apartments = elastic_project_with_5_apartments
    apartment = apartments[0]

    cancelled_reservation = ApartmentReservationFactory(
        apartment_uuid=apartment.uuid,
        list_position=1,
        application_apartment=None,
        state=ApartmentReservationState.SUBMITTED,
    )
    cancel_reservation(
        cancelled_reservation,
        cancellation_reason=ApartmentReservationCancellationReason.CANCELED.value,
    )

    ApartmentReservationFactory(
        apartment_uuid=apartment.uuid,
        list_position=2,
        queue_position=1,
        state=ApartmentReservationState.RESERVED,
    )
    for i in range(2, 5):
        ApartmentReservationFactory(
            apartment_uuid=apartment.uuid,
            list_position=i + 1,
            queue_position=i,
            state=ApartmentReservationState.SUBMITTED,
        )

    # another apartment, should not be returned
    ApartmentReservationFactory(
        apartment_uuid=apartments[1].uuid,
        list_position=1,
        queue_position=1,
        state=ApartmentReservationState.RESERVED,
    )
    # another apartment, should not be returned
    ApartmentReservationFactory(
        apartment_uuid=apartments[1].uuid,
        list_position=2,
        queue_position=2,
        state=ApartmentReservationState.SUBMITTED,
    )

    response = sales_ui_salesperson_api_client.get(
        reverse(
            "apartment:apartment-detail-reservations-list",
            kwargs={"apartment_uuid": apartment.uuid},
        ),
        format="json",
    )
    assert response.status_code == 200
    reservation_data = response.data
    assert len(reservation_data) == 5

    _assert_apartment_reservations_data(reservation_data)


@pytest.mark.django_db
def test_export_applicants_csv_per_project_unauthorized(
    user_api_client, elastic_project_with_5_apartments
):
    project_uuid, apartments = elastic_project_with_5_apartments

    data = {"project_uuid": uuid.uuid4()}
    response = user_api_client.get(
        reverse("apartment:project-detail-export-applicant", kwargs=data),
        format="json",
    )
    assert response.status_code == 403


@pytest.mark.django_db
def test_export_applicants_csv_per_project(
    sales_ui_salesperson_api_client, elasticsearch
):
    """
    Test export applicants information to CSV
    """
    project = generate_apartments(
        elasticsearch, 1, {"project_street_address": "Test street 23, test road 40"}
    )[0]
    project_uuid = project.project_uuid

    data = {"project_uuid": uuid.uuid4()}
    response = sales_ui_salesperson_api_client.get(
        reverse("apartment:project-detail-export-applicant", kwargs=data),
        format="json",
    )
    assert response.status_code == 404

    data = {"project_uuid": project_uuid}
    response = sales_ui_salesperson_api_client.get(
        reverse("apartment:project-detail-export-applicant", kwargs=data),
        format="json",
    )

    content_disposition_header = response.headers["Content-Disposition"]
    assert response.headers["Content-Type"] == "text/csv; charset=utf-8-sig"
    assert (
        quote(project.project_street_address.replace(" ", "_"))
        in content_disposition_header
    )

    # comma in Content-Disposition isn't allowed
    # see: https://stackoverflow.com/a/23868112
    assert "," not in content_disposition_header
    assert response.status_code == 200


@pytest.mark.django_db
def test_export_applicants_mailing_list_csv_per_project(
    sales_ui_salesperson_api_client, elasticsearch
):
    """
    Test export applicants mailing list to CSV.
    """
    project = generate_apartments(
        elasticsearch, 1, {"project_street_address": "Test street 23, test road 40"}
    )[0]
    project_uuid = project.project_uuid

    data = {
        "project_uuid": uuid.uuid4(),
        "export_type": ApartmentReservationState.RESERVED.value,
    }
    response = sales_ui_salesperson_api_client.get(
        reverse("apartment:project-detail-export-applicant-mailing-list", kwargs=data),
        format="json",
    )
    assert response.status_code == 404

    data = {
        "project_uuid": project_uuid,
        "export_type": ApartmentReservationState.RESERVED.value,
    }
    response = sales_ui_salesperson_api_client.get(
        reverse("apartment:project-detail-export-applicant-mailing-list", kwargs=data),
        format="json",
    )

    content_disposition_header = response.headers["Content-Disposition"]
    assert response.headers["Content-Type"] == "text/csv; charset=utf-8-sig"
    assert (
        quote(project.project_street_address.replace(" ", "_"))
        in content_disposition_header
    )

    # comma in Content-Disposition isn't allowed
    # see: https://stackoverflow.com/a/23868112
    assert "," not in content_disposition_header
    assert response.status_code == 200


@pytest.mark.django_db
def test_export_applicants_mailing_list_csv_per_project_short_list_type(
    sales_ui_salesperson_api_client, elasticsearch
):
    """Test export applicants mailing list CSV with short list type."""
    project = generate_apartments(
        elasticsearch, 1, {"project_street_address": "Test street 23, test road 40"}
    )[0]
    project_uuid = project.project_uuid

    data = {
        "project_uuid": project_uuid,
        "export_type": ApartmentReservationState.RESERVED.value,
    }
    response = sales_ui_salesperson_api_client.get(
        reverse("apartment:project-detail-export-applicant-mailing-list", kwargs=data),
        data={"list_type": "short"},
        format="json",
    )
    assert response.status_code == 200
    assert response.headers["X-Mailing-List-Type"] == "short"
    csv_rows = _read_csv_response_rows(response)
    assert csv_rows[0] == [
        "Asunnon numero",
        "Ensisijainen hakija etunimi",
        "Ensisijainen hakija sukunimi",
        "Ensisijainen hakija sähköposti",
        "Ensisijainen hakija puhelin",
        "Ensisijainen hakija osoite",
        "Ensisijainen hakija postinumero",
        "Ensisijainen hakija postitoimipaikka",
        "Kanssahakija etunimi",
        "Kanssahakija sukunimi",
        "Kanssahakija sähköposti",
        "Kanssahakija puhelin",
        "Kanssahakija osoite",
        "Kanssahakija postinumero",
        "Kanssahakija postitoimipaikka",
    ]

    invalid_response = sales_ui_salesperson_api_client.get(
        reverse("apartment:project-detail-export-applicant-mailing-list", kwargs=data),
        data={"list_type": "invalid"},
        format="json",
    )
    assert invalid_response.status_code == 400


@pytest.mark.django_db
def test_export_lottery_result_csv_per_project_unauthorized(
    user_api_client, elastic_project_with_5_apartments
):
    project_uuid, apartments = elastic_project_with_5_apartments

    app = ApplicationFactory()
    app.application_apartments.create(
        apartment_uuid=apartments[0].uuid, priority_number=1
    )
    add_application_to_queues(app)
    distribute_apartments(project_uuid)

    data = {"project_uuid": project_uuid}
    response = user_api_client.get(
        reverse("apartment:project-detail-lottery-result", kwargs=data),
        format="json",
    )

    assert response.status_code == 403


@pytest.mark.django_db
def test_export_lottery_result_csv_per_project(
    sales_ui_salesperson_api_client, elasticsearch
):
    """
    Test export applicants information to CSV
    """
    apartments = generate_apartments(
        elasticsearch, 5, {"project_street_address": "Test street 23, test road 40"}
    )
    project = apartments[0]
    project_uuid = project.project_uuid

    data = {"project_uuid": uuid.uuid4()}
    response = sales_ui_salesperson_api_client.get(
        reverse("apartment:project-detail-lottery-result", kwargs=data),
        format="json",
    )
    assert response.status_code == 404

    data = {"project_uuid": project_uuid}
    response = sales_ui_salesperson_api_client.get(
        reverse("apartment:project-detail-lottery-result", kwargs=data),
        format="json",
    )
    assert response.status_code == 400
    assert "lottery has not happened" in str(response.data)

    app = ApplicationFactory()
    app.application_apartments.create(
        apartment_uuid=apartments[0].uuid, priority_number=1
    )
    add_application_to_queues(app)
    distribute_apartments(project_uuid)
    response = sales_ui_salesperson_api_client.get(
        reverse("apartment:project-detail-lottery-result", kwargs=data),
        format="json",
    )

    content_disposition = response.headers["Content-Disposition"]
    assert response.headers["Content-Type"] == "text/csv; charset=utf-8-sig"

    assert (
        quote(project.project_street_address.replace(" ", "_")) in content_disposition
    )

    assert "," not in content_disposition
    assert response.status_code == 200


@pytest.mark.django_db
def test_export_unsold_apartments_csv_per_project_unauthorized(
    user_api_client, elastic_project_with_5_apartments
):
    project_uuid, _ = elastic_project_with_5_apartments

    response = user_api_client.get(
        reverse(
            "apartment:project-detail-export-unsold-apartments",
            kwargs={"project_uuid": project_uuid},
        ),
        format="json",
    )

    assert response.status_code == 403


@pytest.mark.django_db
def test_export_unsold_apartments_csv_headers_and_filename(
    sales_ui_salesperson_api_client,
):
    apartment = ApartmentDocumentFactory(
        project_ownership_type="Hitas",
        apartment_number="A1",
        apartment_state_of_sale="FREE_FOR_RESERVATIONS",
    )

    response = sales_ui_salesperson_api_client.get(
        reverse(
            "apartment:project-detail-export-unsold-apartments",
            kwargs={"project_uuid": apartment.project_uuid},
        ),
        format="json",
    )

    assert response.status_code == 200
    assert response.headers["Content-Type"] == "text/csv; charset=utf-8"
    assert response.content.startswith(codecs.BOM_UTF8)
    assert response.content.decode("utf-8-sig").startswith("sep=;\r\n")
    assert re.match(
        rf"attachment; filename=myymattomat_asunnot_{apartment.project_uuid}"
        r"_\d{4}-\d{2}-\d{2}\.csv$",
        response.headers["Content-Disposition"],
    )


@pytest.mark.django_db
def test_export_unsold_apartments_csv_hitas_columns(
    sales_ui_salesperson_api_client,
):
    first = ApartmentDocumentFactory(
        project_ownership_type="Hitas",
        apartment_number="B2",
        apartment_state_of_sale="FREE_FOR_RESERVATIONS",
        floor=3,
        living_area=55.5,
        apartment_structure="2h+k",
        sales_price=100000,
        loan_share=20000,
        debt_free_sales_price=120000,
        maintenance_fee=300,
        financing_fee=150,
    )
    ApartmentDocumentFactory(
        project_uuid=first.project_uuid,
        project_ownership_type="Hitas",
        apartment_number="A1",
        apartment_state_of_sale="RESERVED",
        floor=1,
        living_area=45.0,
        apartment_structure="1h+kt",
        sales_price=80000,
        loan_share=10000,
        debt_free_sales_price=90000,
        maintenance_fee=25005,
        financing_fee=12050,
    )

    response = sales_ui_salesperson_api_client.get(
        reverse(
            "apartment:project-detail-export-unsold-apartments",
            kwargs={"project_uuid": first.project_uuid},
        ),
        format="json",
    )

    rows = _read_csv_response_rows(response)
    assert rows[0] == [
        "Asunnon numero",
        "Kerros",
        "Pinta-ala",
        "Huoneiston tyyppi",
        "Myyntihinta",
        "Yhtiölainaosuus",
        "Velaton hinta",
        "Hoitovastike",
        "Rahoitusvastike",
    ]
    assert [row[0] for row in rows[1:]] == ["A1", "B2"]
    assert rows[1][7] == "250,05"
    assert rows[1][8] == "120,50"


@pytest.mark.django_db
def test_export_unsold_apartments_csv_haso_columns(
    sales_ui_salesperson_api_client,
):
    first = ApartmentDocumentFactory(
        project_ownership_type="Haso",
        apartment_number="A1",
        apartment_state_of_sale="FREE_FOR_RESERVATIONS",
        floor=2,
        living_area=48.5,
        apartment_structure="2h+k",
        maintenance_fee=41050,
        right_of_occupancy_payment=9900050,
    )

    response = sales_ui_salesperson_api_client.get(
        reverse(
            "apartment:project-detail-export-unsold-apartments",
            kwargs={"project_uuid": first.project_uuid},
        ),
        format="json",
    )

    rows = _read_csv_response_rows(response)
    assert rows[0] == [
        "Asunnon numero",
        "Kerros",
        "Pinta-ala",
        "Huoneiston tyyppi",
        "Kayttovastike",
        "Asumisoikeusmaksu",
    ]
    assert rows[1][4] == "410,50"
    assert rows[1][5] == "99000,50"


@pytest.mark.django_db
def test_export_unsold_apartments_csv_excludes_sold_and_includes_other_states(
    sales_ui_salesperson_api_client,
):
    first = ApartmentDocumentFactory(
        project_ownership_type="Hitas",
        apartment_number="A1",
        apartment_state_of_sale="SOLD",
    )
    ApartmentDocumentFactory(
        project_uuid=first.project_uuid,
        project_ownership_type="Hitas",
        apartment_number="A2",
        apartment_state_of_sale="RESERVED",
    )
    ApartmentDocumentFactory(
        project_uuid=first.project_uuid,
        project_ownership_type="Hitas",
        apartment_number="A3",
        apartment_state_of_sale="FREE_FOR_RESERVATIONS",
    )

    response = sales_ui_salesperson_api_client.get(
        reverse(
            "apartment:project-detail-export-unsold-apartments",
            kwargs={"project_uuid": first.project_uuid},
        ),
        format="json",
    )

    rows = _read_csv_response_rows(response)
    apartment_numbers = [row[0] for row in rows[1:]]
    assert "A1" not in apartment_numbers
    assert apartment_numbers == ["A2", "A3"]


@pytest.mark.django_db
def test_export_unsold_apartments_csv_empty_set_returns_only_header(
    sales_ui_salesperson_api_client,
):
    apartment = ApartmentDocumentFactory(
        project_ownership_type="Haso",
        apartment_number="A1",
        apartment_state_of_sale="SOLD",
    )

    response = sales_ui_salesperson_api_client.get(
        reverse(
            "apartment:project-detail-export-unsold-apartments",
            kwargs={"project_uuid": apartment.project_uuid},
        ),
        format="json",
    )

    rows = _read_csv_response_rows(response)
    assert len(rows) == 1
    assert rows[0] == [
        "Asunnon numero",
        "Kerros",
        "Pinta-ala",
        "Huoneiston tyyppi",
        "Kayttovastike",
        "Asumisoikeusmaksu",
    ]


@pytest.mark.django_db
def test_export_unsold_apartments_csv_project_not_found(
    sales_ui_salesperson_api_client,
):
    response = sales_ui_salesperson_api_client.get(
        reverse(
            "apartment:project-detail-export-unsold-apartments",
            kwargs={"project_uuid": uuid.uuid4()},
        ),
        format="json",
    )

    assert response.status_code == 404


@pytest.mark.django_db
def test_export_unsold_apartments_csv_unsupported_ownership_type(
    sales_ui_salesperson_api_client,
):
    apartment = ApartmentDocumentFactory(
        project_ownership_type="Puolihitas",
        apartment_number="A1",
        apartment_state_of_sale="FREE_FOR_RESERVATIONS",
    )

    response = sales_ui_salesperson_api_client.get(
        reverse(
            "apartment:project-detail-export-unsold-apartments",
            kwargs={"project_uuid": apartment.project_uuid},
        ),
        format="json",
    )

    assert response.status_code == 400
    assert "Unsupported ownership type" in str(response.data)


@pytest.mark.django_db
def test_export_unsold_apartments_csv_uses_semicolon_delimiter(
    sales_ui_salesperson_api_client,
):
    apartment = ApartmentDocumentFactory(
        project_ownership_type="Hitas",
        apartment_number="A1",
        apartment_state_of_sale="FREE_FOR_RESERVATIONS",
    )

    response = sales_ui_salesperson_api_client.get(
        reverse(
            "apartment:project-detail-export-unsold-apartments",
            kwargs={"project_uuid": apartment.project_uuid},
        ),
        format="json",
    )

    csv_lines = response.content.decode("utf-8-sig").splitlines()
    assert csv_lines[0] == "sep=;"
    assert ";" in csv_lines[1]


@pytest.mark.django_db
def test_project_detail_apartment_states(
    sales_ui_salesperson_api_client, elastic_project_with_5_apartments
):
    project_uuid, apartments = elastic_project_with_5_apartments
    apartments = sorted(apartments, key=lambda x: x["uuid"])

    # first apartment
    ApartmentReservationFactory(
        apartment_uuid=apartments[0].uuid,
        queue_position=1,
        list_position=1,
        state=ApartmentReservationState.SUBMITTED,
    )

    # second apartment
    LotteryEventFactory(apartment_uuid=apartments[1].uuid)

    # third apartment
    ApartmentReservationFactory(
        apartment_uuid=apartments[2].uuid,
        queue_position=1,
        list_position=1,
        state=ApartmentReservationState.RESERVED,
    )
    ApartmentReservationFactory(
        apartment_uuid=apartments[2].uuid,
        queue_position=2,
        list_position=2,
        state=ApartmentReservationState.SUBMITTED,
    )
    LotteryEventFactory(apartment_uuid=apartments[2].uuid)

    # fourth apartment
    ApartmentReservationFactory(
        apartment_uuid=apartments[3].uuid,
        queue_position=1,
        list_position=1,
        state=ApartmentReservationState.OFFERED,
    )
    ApartmentReservationFactory(
        apartment_uuid=apartments[3].uuid,
        queue_position=2,
        list_position=2,
        state=ApartmentReservationState.SUBMITTED,
    )
    LotteryEventFactory(apartment_uuid=apartments[3].uuid)

    # fifth apartment
    ApartmentReservationFactory(
        apartment_uuid=apartments[4].uuid,
        queue_position=None,
        list_position=1,
        state=ApartmentReservationState.CANCELED,
    )
    ApartmentReservationFactory(
        apartment_uuid=apartments[4].uuid,
        queue_position=1,
        list_position=2,
        state=ApartmentReservationState.OFFER_ACCEPTED,
    )
    LotteryEventFactory(apartment_uuid=apartments[4].uuid)

    response = sales_ui_salesperson_api_client.get(
        reverse("apartment:project-detail", kwargs={"project_uuid": project_uuid}),
        format="json",
    )
    assert response.status_code == 200

    states = [
        a["state"]
        for a in sorted(response.data["apartments"], key=lambda x: x["apartment_uuid"])
    ]
    assert states == [
        "free",
        "free",
        "reserved",
        "offered",
        "offer_accepted",
    ]


@pytest.mark.django_db
def test_project_detail_apartment_state_sold_with_additional_active_reservation(
    sales_ui_salesperson_api_client, elastic_project_with_5_apartments
):
    project_uuid, apartments = elastic_project_with_5_apartments
    apartment = apartments[0]

    ApartmentReservationFactory(
        apartment_uuid=apartment.uuid,
        queue_position=1,
        list_position=1,
        state=ApartmentReservationState.SOLD,
    )
    ApartmentReservationFactory(
        apartment_uuid=apartment.uuid,
        queue_position=2,
        list_position=2,
        state=ApartmentReservationState.RESERVED,
    )

    response = sales_ui_salesperson_api_client.get(
        reverse("apartment:project-detail", kwargs={"project_uuid": project_uuid}),
        format="json",
    )
    assert response.status_code == 200

    apartment_data = next(
        item
        for item in response.data["apartments"]
        if item["apartment_uuid"] == str(apartment.uuid)
    )
    assert apartment_data["state"] == "sold"


@pytest.mark.django_db
def test_export_sale_report_unauthorized(
    user_api_client, elastic_project_with_5_apartments
):
    query_params = {
        "start_date": "2020-02-12",
        "end_date": "2020-03-12",
    }
    response = user_api_client.get(
        _build_url_with_query_params(reverse("apartment:sale-report"), query_params),
        format="json",
    )
    assert response.status_code == 403


@pytest.mark.django_db
def test_export_sale_report(
    sales_ui_salesperson_api_client,
    elastic_project_with_5_apartments,
):
    """
    Test export applicants information to CSV
    """
    export_project_uuid, export_apartments = elastic_project_with_5_apartments

    response = sales_ui_salesperson_api_client.get(
        reverse("apartment:sale-report"),
        format="json",
    )
    assert response.status_code == 400
    assert "Missing start date or end date" in str(response.data)
    base_url = reverse("apartment:sale-report")
    query_params = {
        "start_date": "1990-22-12",
        "end_date": "1990-22-12",
    }
    response = sales_ui_salesperson_api_client.get(
        _build_url_with_query_params(base_url, query_params), format="json"
    )
    assert response.status_code == 400
    assert "Invalid datetime format" in str(response.data)

    query_params = {
        "start_date": "1990-02-12",
        "end_date": "1990-01-12",
    }
    response = sales_ui_salesperson_api_client.get(
        _build_url_with_query_params(base_url, query_params), format="json"
    )
    assert response.status_code == 400
    assert "greater than" in str(response.data)

    query_params = {
        "start_date": (datetime.now() - timedelta(days=1)).strftime("%Y-%m-%d"),
        "end_date": (datetime.now() + timedelta(days=1)).strftime("%Y-%m-%d"),
        "project_uuids": export_project_uuid,
    }

    response = sales_ui_salesperson_api_client.get(
        _build_url_with_query_params(base_url, query_params), format="json"
    )
    assert (
        response.headers["Content-Type"]
        == "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
    )  # noqa: E501
    assert response.status_code == 200
    assert (
        f"{query_params['start_date']}_-_{query_params['end_date']}.xlsx"
        in response.get("Content-Disposition")
    )

    # new UUID should have been added to sales report UUIDs
    assert (
        UserKeyValue.objects.user_key_values(
            user=sales_ui_salesperson_api_client.user,
            key=UserKeyValueKeys.INCLUDE_SALES_REPORT_PROJECT_UUID.value,
        )
        .filter(value=export_project_uuid)
        .count()
        == 1
    )

    # UUID should be removed from sales report UUIDs if its not included in query params
    query_params = {
        "start_date": (datetime.now() - timedelta(days=1)).strftime("%Y-%m-%d"),
        "end_date": (datetime.now() + timedelta(days=1)).strftime("%Y-%m-%d"),
        "project_uuids": uuid.uuid4(),
    }

    response = sales_ui_salesperson_api_client.get(
        _build_url_with_query_params(base_url, query_params), format="json"
    )
    assert (
        UserKeyValue.objects.user_key_values(
            user=sales_ui_salesperson_api_client.user,
            key=UserKeyValueKeys.INCLUDE_SALES_REPORT_PROJECT_UUID.value,
        )
        .filter(value=export_project_uuid)
        .count()
        == 0
    )


def _build_url_with_query_params(base_url, query_params):
    return "{}?{}".format(base_url, urlencode(query_params))


@pytest.mark.django_db
def test_get_project_extra_data_endpoint_unauthorized(user_api_client):
    apartment = _store_apartment(ApartmentDocumentFactory())
    project_uuid = apartment.project_uuid

    url = reverse(
        "apartment:project-detail-extra-data", kwargs={"project_uuid": project_uuid}
    )

    response = user_api_client.get(url, format="json")
    assert response.status_code == 403


@pytest.mark.django_db
@pytest.mark.parametrize("has_extra_data_instance", (False, True))
def test_get_project_extra_data_endpoint(
    sales_ui_salesperson_api_client, has_extra_data_instance
):
    apartment = _store_apartment(ApartmentDocumentFactory())
    project_uuid = apartment.project_uuid

    if has_extra_data_instance:
        ProjectExtraData.objects.create(
            project_uuid=project_uuid,
            offer_message_intro="test intro",
            offer_message_content="test content",
        )

    url = reverse(
        "apartment:project-detail-extra-data", kwargs={"project_uuid": project_uuid}
    )

    response = sales_ui_salesperson_api_client.get(url, format="json")
    assert response.status_code == 200
    expected = (
        {"offer_message_intro": "test intro", "offer_message_content": "test content"}
        if has_extra_data_instance
        else {"offer_message_intro": "", "offer_message_content": ""}
    )
    assert response.data == expected


@pytest.mark.django_db
def test_put_project_extra_data_endpoint_unauthorized(user_api_client):
    apartment = _store_apartment(ApartmentDocumentFactory())
    project_uuid = apartment.project_uuid

    data = {
        "offer_message_intro": "updated test intro",
        "offer_message_content": "updated test content",
    }

    url = reverse(
        "apartment:project-detail-extra-data", kwargs={"project_uuid": project_uuid}
    )

    response = user_api_client.put(url, data=data, format="json")
    assert response.status_code == 403


@pytest.mark.django_db
@pytest.mark.parametrize("has_extra_data_instance", (False, True))
def test_put_project_extra_data_endpoint(
    sales_ui_salesperson_api_client, has_extra_data_instance
):
    apartment = _store_apartment(ApartmentDocumentFactory())
    project_uuid = apartment.project_uuid

    if has_extra_data_instance:
        ProjectExtraData.objects.create(
            project_uuid=project_uuid,
            offer_message_intro="test intro",
            offer_message_content="test content",
        )

    data = {
        "offer_message_intro": "updated test intro",
        "offer_message_content": "updated test content",
    }

    url = reverse(
        "apartment:project-detail-extra-data", kwargs={"project_uuid": project_uuid}
    )

    response = sales_ui_salesperson_api_client.put(url, data=data, format="json")
    assert response.status_code == 200
    assert response.data == {
        "offer_message_intro": "updated test intro",
        "offer_message_content": "updated test content",
    }
    extra_data = ProjectExtraData.objects.get(project_uuid=project_uuid)
    assert extra_data.offer_message_intro == "updated test intro"
    assert extra_data.offer_message_content == "updated test content"


@pytest.mark.django_db
def test_get_project_extra_data_endpoint_non_existing_project(
    sales_ui_salesperson_api_client,
):
    _store_apartment(ApartmentDocumentFactory())
    project_uuid = uuid.uuid4()

    url = reverse("apartment:project-detail", kwargs={"project_uuid": project_uuid})
    response = sales_ui_salesperson_api_client.get(url, format="json")

    assert response.status_code == 404


@pytest.mark.django_db
@pytest.mark.parametrize("has_extra_data_instance", (False, True))
def test_get_project_detail_extra_data_field(
    sales_ui_salesperson_api_client, has_extra_data_instance
):
    apartment = _store_apartment(ApartmentDocumentFactory())
    project_uuid = apartment.project_uuid

    if has_extra_data_instance:
        ProjectExtraData.objects.create(
            project_uuid=project_uuid,
            offer_message_intro="test intro",
            offer_message_content="test content",
        )

    url = reverse("apartment:project-detail", kwargs={"project_uuid": project_uuid})

    response = sales_ui_salesperson_api_client.get(url, format="json")
    assert response.status_code == 200
    expected = (
        {"offer_message_intro": "test intro", "offer_message_content": "test content"}
        if has_extra_data_instance
        else {"offer_message_intro": "", "offer_message_content": ""}
    )
    assert response.data["extra_data"] == expected
