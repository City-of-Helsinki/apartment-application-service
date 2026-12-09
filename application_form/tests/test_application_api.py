from datetime import datetime, timedelta
from typing import List, Union
from unittest.mock import MagicMock, patch
from uuid import UUID

import pytest
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone
from freezegun import freeze_time
from resilient_logger.models import ResilientLogEntry
from rest_framework import status

from apartment.elastic.documents import ApartmentDocument
from apartment.enums import OwnershipType
from apartment.tests.factories import ApartmentDocumentFactory
from apartment_application_service.settings import (
    METADATA_HANDLER_INFORMATION,
    METADATA_HASO_PROCESS_NUMBER,
    METADATA_HITAS_PROCESS_NUMBER,
)
from application_form import error_codes
from application_form.enums import (
    ApartmentReservationState,
    ApplicationArrivalMethod,
    ApplicationType,
)
from application_form.models import ApartmentReservation, Application
from application_form.services.application import cancel_reservation
from application_form.services.lottery.machine import distribute_apartments
from application_form.services.queue import add_application_to_queues
from application_form.tests.conftest import create_application_data, generate_apartments
from application_form.tests.factories import (
    ApartmentReservationFactory,
    ApplicationApartmentFactory,
    ApplicationFactory,
    LotteryEventFactory,
)
from connections.enums import ApartmentStateOfSale
from customer.models import Customer
from customer.tests.factories import CustomerFactory
from users.models import Profile
from users.tests.factories import ProfileFactory
from users.tests.utils import _create_token


@pytest.mark.django_db
def test_application_post(api_client, elastic_single_project_with_apartments):
    profile = ProfileFactory()
    api_client.credentials(HTTP_AUTHORIZATION=f"Bearer {_create_token(profile)}")
    data = create_application_data(profile)
    response = api_client.post(
        reverse("application_form:application-list"), data, format="json"
    )
    assert response.status_code == 201
    assert response.data == {"application_uuid": data["application_uuid"]}

    for reservation in ApartmentReservation.objects.all():
        assert reservation.state_change_events.last().user is None


@pytest.mark.django_db
def test_application_post_saves_drupal_application_id(
    api_client, elastic_single_project_with_apartments
):
    profile = ProfileFactory()
    api_client.credentials(HTTP_AUTHORIZATION=f"Bearer {_create_token(profile)}")
    data = create_application_data(profile)
    data["drupal_application_id"] = 4321

    response = api_client.post(
        reverse("application_form:application-list"), data, format="json"
    )

    assert response.status_code == 201, response.data

    application = Application.objects.get(external_uuid=data["application_uuid"])
    assert application.drupal_application_id == 4321


@pytest.mark.django_db
def test_application_post_sets_nin(api_client, elastic_single_project_with_apartments):
    # Setup: Create application data with NIN and a profile without NIN
    profile: Profile
    profile = ProfileFactory()  # type: ignore
    data = create_application_data(profile)
    profile.national_identification_number = ""
    profile.save(update_fields=["national_identification_number"])
    assert profile.national_identification_number == ""
    assert not profile.ssn_suffix
    api_client.credentials(HTTP_AUTHORIZATION=f"Bearer {_create_token(profile)}")

    # Run: Post the application data
    response = api_client.post(
        reverse("application_form:application-list"), data, format="json"
    )

    # Check the response and side effects, NIN of profile should be set
    assert response.status_code == 201
    assert response.data == {"application_uuid": data["application_uuid"]}
    profile.refresh_from_db()
    assert profile.ssn_suffix == data["applicant"]["ssn_suffix"]
    assert len(profile.national_identification_number) == 11


@pytest.mark.parametrize("profile_email", ("", "   "))
@pytest.mark.django_db
def test_application_post_fills_empty_profile_email(
    api_client, elastic_single_project_with_apartments, profile_email
):
    """
    - Profile email is empty or whitespace-only.
    - After posting an application, profile email equals the applicant email.
    """
    profile = ProfileFactory(email=profile_email)
    api_client.credentials(HTTP_AUTHORIZATION=f"Bearer {_create_token(profile)}")
    data = create_application_data(profile)
    data["applicant"]["email"] = "applicant@example.com"

    response = api_client.post(
        reverse("application_form:application-list"), data, format="json"
    )

    assert response.status_code == 201, response.data
    profile.refresh_from_db()
    assert profile.email == "applicant@example.com"


@pytest.mark.django_db
def test_application_post_filling_profile_email_bumps_updated_at(
    api_client, elastic_single_project_with_apartments
):
    """
    - Profile email is empty and updated_at is in the past.
    - After posting an application, profile email is filled and updated_at is bumped.
    """
    profile = ProfileFactory(email="")
    past = timezone.now() - timedelta(days=30)
    Profile.objects.filter(pk=profile.pk).update(updated_at=past)
    api_client.credentials(HTTP_AUTHORIZATION=f"Bearer {_create_token(profile)}")
    data = create_application_data(profile)
    data["applicant"]["email"] = "applicant@example.com"

    response = api_client.post(
        reverse("application_form:application-list"), data, format="json"
    )

    assert response.status_code == 201, response.data
    profile.refresh_from_db()
    assert profile.email == "applicant@example.com"
    assert profile.updated_at > past


@pytest.mark.django_db
def test_application_post_filling_profile_ssn_suffix_bumps_updated_at(
    api_client, elastic_single_project_with_apartments
):
    """
    - Profile has an email but empty ssn_suffix, and updated_at is in the past.
    - After posting an application, ssn_suffix is filled and updated_at is bumped.
    """
    profile = ProfileFactory(email="profile@example.com")
    data = create_application_data(profile)
    profile.national_identification_number = ""
    profile.save(update_fields=["national_identification_number"])
    past = timezone.now() - timedelta(days=30)
    Profile.objects.filter(pk=profile.pk).update(updated_at=past)
    api_client.credentials(HTTP_AUTHORIZATION=f"Bearer {_create_token(profile)}")

    response = api_client.post(
        reverse("application_form:application-list"), data, format="json"
    )

    assert response.status_code == 201, response.data
    profile.refresh_from_db()
    assert profile.ssn_suffix == data["applicant"]["ssn_suffix"]
    assert profile.updated_at > past


@pytest.mark.django_db
def test_application_post_filling_profile_email_and_ssn_suffix_saves_once(
    api_client, elastic_single_project_with_apartments
):
    """
    - Profile has empty email and empty ssn_suffix.
    - Posting an application saves the profile exactly once.
    - That save's update_fields include email, ssn_suffix and updated_at.
    """
    profile = ProfileFactory(email="")
    data = create_application_data(profile)
    data["applicant"]["email"] = "applicant@example.com"
    profile.national_identification_number = ""
    profile.save(update_fields=["national_identification_number"])
    api_client.credentials(HTTP_AUTHORIZATION=f"Bearer {_create_token(profile)}")
    original_save = Profile.save

    with patch.object(
        Profile, "save", autospec=True, side_effect=original_save
    ) as mock_save:
        response = api_client.post(
            reverse("application_form:application-list"), data, format="json"
        )

    assert response.status_code == 201, response.data
    # ProfileFactory leaves pk as str; the view-loaded instance has a UUID pk.
    profile_saves = [
        c for c in mock_save.call_args_list if str(c.args[0].pk) == str(profile.pk)
    ]
    assert len(profile_saves) == 1
    update_fields = profile_saves[0].kwargs["update_fields"]
    assert {"email", "ssn_suffix", "updated_at"} <= set(update_fields)
    profile.refresh_from_db()
    assert profile.email == "applicant@example.com"
    assert profile.ssn_suffix == data["applicant"]["ssn_suffix"]


@pytest.mark.django_db
def test_application_post_existing_profile_email_keeps_updated_at(
    api_client, elastic_single_project_with_apartments
):
    """
    - Profile has an email and ssn_suffix matching the application data.
    - Posting an application does not save the profile, so updated_at is unchanged.
    """
    profile = ProfileFactory(email="profile@example.com")
    past = timezone.now() - timedelta(days=30)
    Profile.objects.filter(pk=profile.pk).update(updated_at=past)
    api_client.credentials(HTTP_AUTHORIZATION=f"Bearer {_create_token(profile)}")
    data = create_application_data(profile)
    data["applicant"]["email"] = "applicant@example.com"
    assert data["applicant"]["ssn_suffix"] == profile.ssn_suffix

    response = api_client.post(
        reverse("application_form:application-list"), data, format="json"
    )

    assert response.status_code == 201, response.data
    profile.refresh_from_db()
    assert profile.email == "profile@example.com"
    assert profile.updated_at == past


@pytest.mark.django_db
def test_application_post_keeps_existing_profile_email(
    api_client, elastic_single_project_with_apartments
):
    """
    - Profile already has an email.
    - Posting an application with a different applicant email keeps it unchanged.
    """
    profile = ProfileFactory(email="profile@example.com")
    api_client.credentials(HTTP_AUTHORIZATION=f"Bearer {_create_token(profile)}")
    data = create_application_data(profile)
    data["applicant"]["email"] = "applicant@example.com"

    response = api_client.post(
        reverse("application_form:application-list"), data, format="json"
    )

    assert response.status_code == 201, response.data
    profile.refresh_from_db()
    assert profile.email == "profile@example.com"


@pytest.mark.parametrize("already_existing_customer", (False, True))
@pytest.mark.django_db
def test_application_post_single_profile_customer(
    api_client,
    elastic_single_project_with_apartments,
    already_existing_customer,
):
    profile = ProfileFactory()
    api_client.credentials(HTTP_AUTHORIZATION=f"Bearer {_create_token(profile)}")

    assert Profile.objects.count() == 1
    if already_existing_customer:
        apartment = ApartmentDocumentFactory()
        application = ApplicationFactory(
            customer=CustomerFactory(primary_profile=profile, has_children=True),
        )
        ApplicationApartmentFactory.create_application_with_apartments(
            [apartment.uuid], application
        )
        assert Customer.objects.count() == 1
    else:
        assert Customer.objects.count() == 0

    data = create_application_data(profile, num_applicants=1)

    response = api_client.post(
        reverse("application_form:application-list"), data, format="json"
    )
    assert response.status_code == 201, response.data
    application = Application.objects.get(external_uuid=data["application_uuid"])
    assert str(application.customer.primary_profile.id) == profile.id

    assert Profile.objects.count() == 1
    assert Customer.objects.count() == 1
    assert application.customer.secondary_profile is None


@pytest.mark.parametrize("already_existing_customer", (False, True, "wrong"))
@pytest.mark.django_db
def test_application_post_multi_profile_customer(
    api_client,
    elastic_single_project_with_apartments,
    already_existing_customer,
):
    profile = ProfileFactory()
    secondary_profile = ProfileFactory()
    api_client.credentials(HTTP_AUTHORIZATION=f"Bearer {_create_token(profile)}")

    application_end_time = timezone.now() + timedelta(days=10)
    if already_existing_customer:
        apartment = ApartmentDocumentFactory(
            project_application_end_time=application_end_time
        )
        if already_existing_customer is True:
            application = ApplicationFactory(
                customer=CustomerFactory(
                    primary_profile=profile,
                    secondary_profile=secondary_profile,
                    has_children=True,
                ),
            )
        else:
            application = ApplicationFactory(
                customer=CustomerFactory(
                    primary_profile=profile,
                    secondary_profile=ProfileFactory(),
                    has_children=True,
                ),
            )
        ApplicationApartmentFactory.create_application_with_apartments(
            [apartment.uuid], application
        )
        assert Customer.objects.count() == 1
    else:
        assert Customer.objects.count() == 0
    assert Profile.objects.count() == 3 if already_existing_customer == "wrong" else 2

    data = create_application_data(profile)
    if already_existing_customer is True:
        data["additional_applicant"][
            "date_of_birth"
        ] = f"{secondary_profile.date_of_birth:%Y-%m-%d}"
        data["additional_applicant"]["ssn_suffix"] = secondary_profile.ssn_suffix

    response = api_client.post(
        reverse("application_form:application-list"), data, format="json"
    )
    assert response.status_code == 201, response.data
    application = Application.objects.get(external_uuid=data["application_uuid"])
    assert str(application.customer.primary_profile.id) == profile.id
    if already_existing_customer is True:
        assert str(application.customer.secondary_profile_id) == secondary_profile.id
    else:
        assert application.customer.secondary_profile


@pytest.mark.django_db
def test_application_post_writes_audit_log(
    api_client, elastic_single_project_with_apartments
):
    profile = ProfileFactory()
    api_client.credentials(HTTP_AUTHORIZATION=f"Bearer {_create_token(profile)}")
    data = create_application_data(profile)
    api_client.post(reverse("application_form:application-list"), data, format="json")
    entry = ResilientLogEntry.objects.get()
    assert entry.context["actor"] == {"role": "USER", "profile_id": str(profile.pk)}
    assert entry.context["operation"] == "CREATE"
    assert entry.context["target"] == {
        "id": data["application_uuid"],
        "type": "Application",
    }
    assert entry.context["status"] == "SUCCESS"
    assert entry.message == "SUCCESS"


@pytest.mark.django_db
def test_application_post_fails_if_not_authenticated(
    api_client, elastic_single_project_with_apartments
):
    data = create_application_data(ProfileFactory())
    response = api_client.post(
        reverse("application_form:application-list"), data, format="json"
    )
    assert response.status_code == 401


@pytest.mark.django_db
def test_application_post_writes_audit_log_if_not_authenticated(
    api_client, elastic_single_project_with_apartments
):
    data = create_application_data(ProfileFactory())
    api_client.post(reverse("application_form:application-list"), data, format="json")
    entry = ResilientLogEntry.objects.get()
    assert entry.context["actor"] == {"role": "ANONYMOUS", "profile_id": None}
    assert entry.context["operation"] == "CREATE"
    assert entry.context["target"] == {"id": None, "type": "Application"}
    assert entry.context["status"] == "FORBIDDEN"
    assert entry.message == "FORBIDDEN"


@pytest.mark.django_db
def test_application_post_fails_if_incorrect_ssn_suffix(
    api_client, elastic_single_project_with_apartments
):
    profile = ProfileFactory()
    api_client.credentials(HTTP_AUTHORIZATION=f"Bearer {_create_token(profile)}")
    data = create_application_data(profile)
    data["applicant"]["ssn_suffix"] = "-000$"
    response = api_client.post(
        reverse("application_form:application-list"), data, format="json"
    )
    assert response.status_code == status.HTTP_400_BAD_REQUEST
    assert len(response.data["applicant"]["ssn_suffix"][0]["message"]) > 0
    assert (
        response.data["applicant"]["ssn_suffix"][0]["code"]
        == error_codes.E1000_SSN_SUFFIX_IS_NOT_VALID
    )


@pytest.mark.django_db
def test_application_post_fails_if_incorrect_ssn_suffix_additional_applicant(
    api_client, elastic_single_project_with_apartments
):
    profile = ProfileFactory()
    api_client.credentials(HTTP_AUTHORIZATION=f"Bearer {_create_token(profile)}")
    data = create_application_data(profile)
    data["additional_applicant"]["ssn_suffix"] = "-000$"
    response = api_client.post(
        reverse("application_form:application-list"), data, format="json"
    )
    assert response.status_code == status.HTTP_400_BAD_REQUEST
    assert len(response.data["additional_applicant"]["ssn_suffix"][0]["message"]) > 0
    assert (
        response.data["additional_applicant"]["ssn_suffix"][0]["code"]
        == error_codes.E1000_SSN_SUFFIX_IS_NOT_VALID
    )


@pytest.mark.django_db
def test_application_post_fails_if_applicant_have_already_applied_to_project(
    api_client, elastic_single_project_with_apartments
):
    """
    Tests that if single applicant tries to send multiple applications. Only
    one application is allowed per project.
    """
    profile = ProfileFactory()
    api_client.credentials(HTTP_AUTHORIZATION=f"Bearer {_create_token(profile)}")

    application_data = create_application_data(profile, num_applicants=1)
    response = api_client.post(
        reverse("application_form:application-list"), application_data, format="json"
    )
    assert response.status_code == status.HTTP_201_CREATED

    response = api_client.post(
        reverse("application_form:application-list"), application_data, format="json"
    )
    assert response.status_code == status.HTTP_403_FORBIDDEN
    assert response.data["code"] == error_codes.E1001_APPLICANT_HAS_ALREADY_APPLIED
    assert len(response.data["message"]) > 0


@pytest.mark.django_db
def test_application_post_fails_if_applicants_have_already_applied_to_project(
    api_client, elastic_single_project_with_apartments
):
    """
    Tests that if applicants tries to send multiple applications. Only one
    application is allowed per project.
    """
    profile = ProfileFactory()
    api_client.credentials(HTTP_AUTHORIZATION=f"Bearer {_create_token(profile)}")

    application_data = create_application_data(profile)
    response = api_client.post(
        reverse("application_form:application-list"), application_data, format="json"
    )
    assert response.status_code == status.HTTP_201_CREATED

    response = api_client.post(
        reverse("application_form:application-list"), application_data, format="json"
    )
    assert response.status_code == status.HTTP_403_FORBIDDEN
    assert response.data["code"] == error_codes.E1001_APPLICANT_HAS_ALREADY_APPLIED
    assert len(response.data["message"]) > 0


@pytest.mark.django_db
def test_application_post_fails_if_partner_applicant_have_already_applied_to_project(
    api_client, elastic_single_project_with_apartments
):
    """
    Tests that if same partner has set into two different applications. Only one
    application is allowed per project.
    """
    profile = ProfileFactory()
    application_data = create_application_data(profile)
    api_client.credentials(HTTP_AUTHORIZATION=f"Bearer {_create_token(profile)}")
    response = api_client.post(
        reverse("application_form:application-list"), application_data, format="json"
    )
    assert response.status_code == status.HTTP_201_CREATED

    second_profile = ProfileFactory()
    second_application_data = create_application_data(second_profile)
    second_application_data["additional_applicant"]["ssn_suffix"] = application_data[
        "additional_applicant"
    ]["ssn_suffix"]
    second_application_data["additional_applicant"]["date_of_birth"] = application_data[
        "additional_applicant"
    ]["date_of_birth"]
    api_client.credentials(HTTP_AUTHORIZATION=f"Bearer {_create_token(second_profile)}")
    response = api_client.post(
        reverse("application_form:application-list"),
        second_application_data,
        format="json",
    )
    assert response.status_code == status.HTTP_403_FORBIDDEN
    assert response.data["code"] == error_codes.E1001_APPLICANT_HAS_ALREADY_APPLIED
    assert len(response.data["message"]) > 0


@pytest.mark.django_db
def test_application_post_fails_if_partner_profile_have_already_applied_to_project(
    api_client, elastic_single_project_with_apartments
):
    """
    Tests that if partner tries to use own profile in another application. Only one
    application is allowed per project.
    """
    profile = ProfileFactory()
    application_data = create_application_data(profile)
    api_client.credentials(HTTP_AUTHORIZATION=f"Bearer {_create_token(profile)}")
    response = api_client.post(
        reverse("application_form:application-list"), application_data, format="json"
    )
    assert response.status_code == status.HTTP_201_CREATED

    partner_profile = ProfileFactory(
        date_of_birth=datetime.strptime(
            application_data["additional_applicant"]["date_of_birth"], "%Y-%m-%d"
        ).date(),
    )
    partner_application_data = create_application_data(partner_profile)
    partner_application_data["applicant"]["ssn_suffix"] = application_data[
        "additional_applicant"
    ]["ssn_suffix"]
    api_client.credentials(
        HTTP_AUTHORIZATION=f"Bearer {_create_token(partner_profile)}"
    )
    response = api_client.post(
        reverse("application_form:application-list"),
        partner_application_data,
        format="json",
    )
    assert response.status_code == status.HTTP_403_FORBIDDEN
    assert response.data["code"] == error_codes.E1001_APPLICANT_HAS_ALREADY_APPLIED
    assert len(response.data["message"]) > 0


@pytest.mark.parametrize(
    "application_type", (ApplicationType.HITAS, ApplicationType.HASO)
)
@pytest.mark.django_db
def test_application_post_generate_metadata(
    api_client,
    elastic_single_project_with_apartments,
    application_type,
):
    profile = ProfileFactory()
    secondary_profile = ProfileFactory()
    api_client.credentials(HTTP_AUTHORIZATION=f"Bearer {_create_token(profile)}")
    apartment = ApartmentDocumentFactory()
    application = ApplicationFactory(
        customer=CustomerFactory(
            primary_profile=profile, secondary_profile=secondary_profile
        ),
        type=application_type,
    )
    ApplicationApartmentFactory.create_application_with_apartments(
        [apartment.uuid], application
    )

    data = create_application_data(profile, application_type=application_type)
    data["additional_applicant"][
        "date_of_birth"
    ] = f"{secondary_profile.date_of_birth:%Y-%m-%d}"
    data["additional_applicant"]["ssn_suffix"] = secondary_profile.ssn_suffix
    data["additional_applicant"]["first_name"] = secondary_profile.first_name
    data["additional_applicant"]["last_name"] = secondary_profile.last_name

    response = api_client.post(
        reverse("application_form:application-list"), data, format="json"
    )
    assert response.status_code == 201, response.data
    application = Application.objects.get(external_uuid=data["application_uuid"])
    assert application.handler_information == METADATA_HANDLER_INFORMATION
    assert application.type == application_type
    assert (
        application.process_number == METADATA_HASO_PROCESS_NUMBER
        if application_type == ApplicationType.HASO
        else METADATA_HITAS_PROCESS_NUMBER
    )
    assert application.sender_names == "{}/ {}".format(
        profile.full_name, secondary_profile.full_name
    )
    assert application.method_of_arrival == ApplicationArrivalMethod.ELECTRONICAL_SYSTEM


@pytest.mark.parametrize(
    "application_type",
    (ApplicationType.HITAS, ApplicationType.PUOLIHITAS, ApplicationType.HASO),
)
@pytest.mark.django_db
def test_application_post_right_of_residence_auto_populating(
    api_client,
    elastic_single_project_with_apartments,
    application_type,
):
    profile = ProfileFactory()
    api_client.credentials(HTTP_AUTHORIZATION=f"Bearer {_create_token(profile)}")

    data = create_application_data(profile, application_type=application_type)
    if application_type == ApplicationType.HASO:
        data.pop("right_of_residence_is_old_batch", None)
    else:
        # this should be set to None because this is not a haso application
        data["right_of_residence_is_old_batch"] = True

    response = api_client.post(
        reverse("application_form:application-list"), data, format="json"
    )
    assert response.status_code == 201, response.data
    application = Application.objects.get(external_uuid=data["application_uuid"])

    if application_type == ApplicationType.HASO:
        # there was no value provided so this should contain the default value False
        assert application.right_of_residence_is_old_batch is False
    else:
        assert application.right_of_residence_is_old_batch is None


@pytest.mark.django_db
def test_haso_application_post_right_of_residence_can_be_set(
    api_client, elastic_single_project_with_apartments
):
    profile = ProfileFactory()
    api_client.credentials(HTTP_AUTHORIZATION=f"Bearer {_create_token(profile)}")

    data = create_application_data(profile, application_type=ApplicationType.HASO)
    data["right_of_residence_is_old_batch"] = True

    response = api_client.post(
        reverse("application_form:application-list"), data, format="json"
    )
    assert response.status_code == 201, response.data
    application = Application.objects.get(external_uuid=data["application_uuid"])

    assert application.right_of_residence_is_old_batch is True


@pytest.mark.parametrize("has_children", (False, True))
@pytest.mark.django_db
def test_application_post_single_profile_customer_has_children(
    api_client, elastic_single_project_with_apartments, has_children
):
    profile = ProfileFactory()
    api_client.credentials(HTTP_AUTHORIZATION=f"Bearer {_create_token(profile)}")

    assert Profile.objects.count() == 1
    assert Customer.objects.count() == 0

    data = create_application_data(profile, num_applicants=1)
    data["has_children"] = has_children

    response = api_client.post(
        reverse("application_form:application-list"), data, format="json"
    )
    assert response.status_code == 201, response.data
    application = Application.objects.get(external_uuid=data["application_uuid"])
    assert str(application.customer.primary_profile.id) == profile.id

    assert Profile.objects.count() == 1
    assert Customer.objects.count() == 1
    assert Customer.objects.first().has_children == has_children
    assert application.customer.secondary_profile is None


@pytest.mark.django_db
def test_get_apartment_states_unauthorized(
    api_client,
    user_api_client,
    profile_api_client,
    drupal_salesperson_api_client,
):
    response = api_client.get(reverse("application_form:apartment_states"))
    assert response.status_code == 403

    response = user_api_client.get(reverse("application_form:apartment_states"))
    assert response.status_code == 403

    response = profile_api_client.get(reverse("application_form:apartment_states"))
    assert response.status_code == 403

    response = drupal_salesperson_api_client.get(
        reverse("application_form:apartment_states")
    )
    assert response.status_code == 403


@pytest.mark.django_db
def test_get_apartment_states(
    drupal_server_api_client,
    elastic_haso_project_with_5_apartments,
    elastic_hitas_project_with_5_apartments,
):
    response = drupal_server_api_client.get(
        reverse("application_form:apartment_states")
    )
    assert response.status_code == 200
    assert response.data == {}
    haso_project_uuid, haso_apartments = elastic_haso_project_with_5_apartments
    hitas_project_uuid, hitas_apartments = elastic_hitas_project_with_5_apartments

    for apartment in haso_apartments[:4]:
        ApartmentReservationFactory(
            apartment_uuid=apartment.uuid,
            state=ApartmentReservationState.RESERVED,
            list_position=1,
        )
        LotteryEventFactory.create(apartment_uuid=apartment.uuid)

    for apartment in hitas_apartments[:4]:
        LotteryEventFactory.create(apartment_uuid=apartment.uuid)

    # These apartments haven't been distributed yet, so change events of these
    # reservations should not be returned
    ApartmentReservationFactory(
        apartment_uuid=haso_apartments[4].uuid,
        state=ApartmentReservationState.RESERVED,
        list_position=1,
    )
    ApartmentReservationFactory(
        apartment_uuid=hitas_apartments[4].uuid,
        state=ApartmentReservationState.RESERVED,
        list_position=1,
    )

    # Sold apartments
    sold_reservations = ApartmentReservation.objects.filter(
        apartment_uuid=haso_apartments[1].uuid
    )
    assert sold_reservations.count() == 1
    sold_reservations[0].set_state(ApartmentReservationState.SOLD)

    # Sold apartment but ends with a cancellation event
    sold_reservations = ApartmentReservation.objects.filter(
        apartment_uuid=haso_apartments[2].uuid
    )
    sold_reservations[0].set_state(ApartmentReservationState.SOLD)
    cancelled_reservation = ApartmentReservationFactory(
        apartment_uuid=haso_apartments[2].uuid,
        state=ApartmentReservationState.RESERVED,
        list_position=2,
    )
    cancelled_reservation.set_state(ApartmentReservationState.CANCELED)
    assert (
        ApartmentReservation.objects.filter(
            apartment_uuid=haso_apartments[2].uuid
        ).count()
        == 2
    )

    # Reserved hitas apartment
    ApartmentReservationFactory(
        apartment_uuid=hitas_apartments[0].uuid,
        state=ApartmentReservationState.RESERVED,
    )

    # Free apartment
    reserved_reservations = ApartmentReservation.objects.filter(
        apartment_uuid=haso_apartments[3].uuid
    )
    assert reserved_reservations.count() == 1
    reserved_reservations[0].set_state(ApartmentReservationState.CANCELED)

    response = drupal_server_api_client.get(
        reverse("application_form:apartment_states"),
        {"start_time": "2020-02-02", "end_time": "2020-01-02"},
    )
    assert response.status_code == 400
    assert "greater than end date" in response.data[0]["message"]

    response = drupal_server_api_client.get(
        reverse("application_form:apartment_states")
    )
    assert response.status_code == 200
    assert len(response.data.keys()) == 5
    assert response.data[haso_apartments[0].uuid] == ApartmentStateOfSale.RESERVED_HASO
    assert response.data[haso_apartments[1].uuid] == ApartmentStateOfSale.SOLD
    assert response.data[haso_apartments[2].uuid] == ApartmentStateOfSale.SOLD
    assert (
        response.data[haso_apartments[3].uuid]
        == ApartmentStateOfSale.FREE_FOR_RESERVATIONS
    )
    assert response.data[hitas_apartments[0].uuid] == ApartmentStateOfSale.RESERVED


@pytest.mark.django_db
def test_get_apartment_states_filter(
    drupal_server_api_client, elastic_single_project_with_apartments
):
    response = drupal_server_api_client.get(
        reverse("application_form:apartment_states")
    )
    assert response.status_code == 200
    assert response.data == {}
    apartments = elastic_single_project_with_apartments  # 10 apartments
    with freeze_time("2020-02-01"):
        for apartment in apartments:
            ApartmentReservationFactory(
                apartment_uuid=apartment.uuid, state=ApartmentReservationState.RESERVED
            )
            LotteryEventFactory(apartment_uuid=apartment.uuid)

    assert len(apartments) == 10
    sold_apartment_uuids_1 = [apt.uuid for apt in apartments[:5]]
    sold_apartment_uuids_2 = [apt.uuid for apt in apartments[5:]]
    sold_reservations_1 = ApartmentReservation.objects.filter(
        apartment_uuid__in=sold_apartment_uuids_1
    )
    sold_reservations_2 = ApartmentReservation.objects.filter(
        apartment_uuid__in=sold_apartment_uuids_2
    )

    # Sold some apartment in different date time
    with freeze_time("2020-02-02"):
        for sold_reservation in sold_reservations_1:
            sold_reservation.set_state(ApartmentReservationState.SOLD)
            sold_reservation.save()
    with freeze_time("2020-02-04"):
        for sold_reservation in sold_reservations_2:
            sold_reservation.set_state(ApartmentReservationState.SOLD)
            sold_reservation.save()
        response = drupal_server_api_client.get(
            reverse("application_form:apartment_states")
        )
        assert response.status_code == 200
        assert len(response.data.keys()) == 5
        assert sorted(response.data.keys()) == sorted(sold_apartment_uuids_2)

    response = drupal_server_api_client.get(
        reverse("application_form:apartment_states")
    )
    assert response.status_code == 200
    assert response.data == {}


@pytest.mark.django_db
def test_get_apartment_states_returns_sold_when_any_reservation_sold(
    drupal_server_api_client,
    elastic_haso_project_with_5_apartments,
):
    """
    Regression test for ASU-1832: Apartment with multiple reservations must return
    SOLD when any reservation is SOLD, even if the most recent event is from a
    different reservation (e.g. OFFERED).
    """
    haso_project_uuid, haso_apartments = elastic_haso_project_with_5_apartments
    apartment = haso_apartments[0]

    res1 = ApartmentReservationFactory(
        apartment_uuid=apartment.uuid,
        state=ApartmentReservationState.RESERVED,
        list_position=1,
    )
    res2 = ApartmentReservationFactory(
        apartment_uuid=apartment.uuid,
        state=ApartmentReservationState.RESERVED,
        list_position=2,
    )
    LotteryEventFactory.create(apartment_uuid=apartment.uuid)

    res1.set_state(ApartmentReservationState.SOLD)
    res2.set_state(ApartmentReservationState.OFFERED)

    response = drupal_server_api_client.get(
        reverse("application_form:apartment_states")
    )
    assert response.status_code == 200
    assert response.data[str(apartment.uuid)] == ApartmentStateOfSale.SOLD


@pytest.mark.django_db
def test_get_apartment_states_reserved_after_sale_canceled_and_new_offer(
    drupal_server_api_client,
    elastic_haso_project_with_5_apartments,
):
    """
    When a SOLD reservation is canceled and the next in queue gets an offer,
    the apartment should show as RESERVED (not SOLD) since no reservation
    is SOLD anymore.
    """
    haso_project_uuid, haso_apartments = elastic_haso_project_with_5_apartments
    apartment = haso_apartments[0]

    res1 = ApartmentReservationFactory(
        apartment_uuid=apartment.uuid,
        state=ApartmentReservationState.RESERVED,
        list_position=1,
    )
    res2 = ApartmentReservationFactory(
        apartment_uuid=apartment.uuid,
        state=ApartmentReservationState.RESERVED,
        list_position=2,
    )
    LotteryEventFactory.create(apartment_uuid=apartment.uuid)

    res1.set_state(ApartmentReservationState.SOLD)
    res1.set_state(ApartmentReservationState.CANCELED)
    res2.set_state(ApartmentReservationState.OFFERED)

    response = drupal_server_api_client.get(
        reverse("application_form:apartment_states")
    )
    assert response.status_code == 200
    assert response.data[str(apartment.uuid)] == ApartmentStateOfSale.RESERVED_HASO


@pytest.mark.django_db
def test_late_submit_application_post_existing_application_gets_canceled(
    api_client,
    elasticsearch,
):
    """
    Late submitting an application should cancel the existing application
    instead of deleting it.
    """

    apartments = generate_apartments(
        elasticsearch,
        2,
        {
            "project_can_apply_afterwards": True,
            "project_ownership_type": OwnershipType.HASO.value,
        },
    )
    first_application_apartment = apartments[0]
    second_application_apartment = apartments[1]
    profile = ProfileFactory()
    api_client.credentials(HTTP_AUTHORIZATION=f"Bearer {_create_token(profile)}")
    first_application_data = create_application_data(
        profile, apartments=[first_application_apartment]
    )

    response = api_client.post(
        reverse("application_form:application-list"),
        first_application_data,
        format="json",
    )
    first_application: Application = Application.objects.get(
        external_uuid=response.json()["application_uuid"]
    )

    second_application_data = create_application_data(
        profile, apartments=[second_application_apartment]
    )
    response = api_client.post(
        reverse("application_form:application-list"),
        second_application_data,
        format="json",
    )
    first_reservation = ApartmentReservation.objects.get(
        apartment_uuid=apartments[0].uuid,
        application_apartment=first_application.application_apartments.first(),
    )
    second_application: Application = Application.objects.get(
        external_uuid=response.json()["application_uuid"]
    )
    second_reservation = ApartmentReservation.objects.get(
        apartment_uuid=apartments[1].uuid,
        application_apartment=second_application.application_apartments.first(),
    )

    assert first_reservation.state == ApartmentReservationState.CANCELED
    assert second_reservation.state != ApartmentReservationState.CANCELED

    pass


@pytest.mark.parametrize(
    "application_type", (ApplicationType.HITAS, ApplicationType.HASO)
)
@pytest.mark.django_db
def test_deleting_application_doesnt_leave_empty_queue_positions(
    api_client,
    application_type,
    elasticsearch,
):
    """
    Deleting an application via `applications/delete/<uuid>`-endpoint shouldn't
    leave an empty position in the apartment queue.
    """

    # create a few applications+reservations
    application_count = 4
    apartment = ApartmentDocumentFactory(
        project_application_end_time=datetime.now().replace(
            tzinfo=timezone.get_default_timezone()
        )
        + timedelta(days=1)
    )

    application_uuids = []

    for idx in range(application_count):
        profile = ProfileFactory()

        api_client.credentials(HTTP_AUTHORIZATION=f"Bearer {_create_token(profile)}")
        data = create_application_data(
            profile,
            application_type=application_type,
            apartments=[apartment],
        )
        data["right_of_residence"] = idx + 1000
        response = api_client.post(
            reverse("application_form:application-list"), data, format="json"
        )
        application_uuids.append(response.json()["application_uuid"])

    # delete first and third application
    for idx in [0, 2]:
        application_uuid_to_delete = application_uuids[idx]

        deleter_profile = Application.objects.get(
            external_uuid=application_uuid_to_delete,
        ).customer.primary_profile

        api_client.credentials(
            HTTP_AUTHORIZATION=f"Bearer {_create_token(deleter_profile)}"
        )

        response = api_client.delete(
            reverse(
                "application_form:application-delete",
                kwargs={"application_uuid": application_uuid_to_delete},
            ),
        )

    reservation_queue_positions = ApartmentReservation.objects.filter(
        application_apartment__application__external_uuid__in=application_uuids
    ).values_list("queue_position", flat=True)

    # assert there are no gaps in queue positions
    last_idx = len(reservation_queue_positions) - 1

    for idx, qp in enumerate(reservation_queue_positions):
        if idx == last_idx:
            continue

        next_qp = reservation_queue_positions[idx + 1]
        assert next_qp == qp + 1


@pytest.mark.parametrize(
    "application_type", (ApplicationType.HITAS, ApplicationType.HASO)
)
@pytest.mark.django_db
def test_skipped_position_in_hitas_queue_doesnt_cause_error(
    api_client, elasticsearch, application_type
):
    """
    Corner cases where the queue for a HITAS apartment
    where `ApartmentReservation.queue_position` goes like
    `<empty>, 2., 3., 4.` can cause creating new reservation to crash.

    Make sure that it doesn't happen.
    (ASU-1814)
    """

    apartment_properties = {
        "apartment_state_of_sale": ApartmentStateOfSale.FOR_SALE.value,
        "_language": "fi",
        "project_ownership_type": application_type.value,
        "project_can_apply_afterwards": True,
        "project_application_end_time": (
            datetime.now().replace(tzinfo=timezone.get_default_timezone())
        )
        + timedelta(days=1),
    }

    apartments = generate_apartments(elasticsearch, 1, apartment_properties)

    profile = ProfileFactory()
    api_client.credentials(HTTP_AUTHORIZATION=f"Bearer {_create_token(profile)}")
    data = create_application_data(
        profile,
        application_type=application_type,
        apartments=apartments,
    )
    response = api_client.post(
        reverse("application_form:application-list"), data, format="json"
    )
    assert response.status_code == 201
    assert response.data == {"application_uuid": data["application_uuid"]}
    first_application = Application.objects.get(external_uuid=data["application_uuid"])
    first_reservation = ApartmentReservation.objects.get(
        application_apartment__application=first_application
    )

    first_reservation.set_state(state=first_reservation.state, queue_position=2)
    first_reservation.list_position = 2
    first_reservation.save()

    second_profile = ProfileFactory()
    api_client.credentials(HTTP_AUTHORIZATION=f"Bearer {_create_token(second_profile)}")
    data = create_application_data(
        second_profile, application_type=ApplicationType.HITAS, apartments=apartments
    )
    response = api_client.post(
        reverse("application_form:application-list"), data, format="json"
    )

    first_reservation = ApartmentReservation.objects.get(
        application_apartment__application__external_uuid=data["application_uuid"]
    )

    assert response.status_code == 201
    assert response.data == {"application_uuid": data["application_uuid"]}
    assert first_reservation.queue_position == 3
    assert first_reservation.list_position == 3

    pass


def _create_hitas_application_with_apartment(
    apartment_uuid: Union[str, UUID], *, has_children: bool = True
) -> Application:
    """Create and queue a HITAS application for the given apartment.

    Args:
        apartment_uuid: The UUID of the apartment to create the application for.
        has_children: Whether the application should have children.

    Returns:
        The created application.
    """
    application = ApplicationFactory(
        type=ApplicationType.HITAS,
        has_children=has_children,
    )
    ApplicationApartmentFactory.create_application_with_apartments(
        [apartment_uuid], application
    )
    add_application_to_queues(application)
    return application


@pytest.mark.django_db
@patch("application_form.services.lottery.hitas.secrets.randbelow", return_value=0)
def test_hitas_lottery_does_not_reassign_canceled_positions(_randbelow, elasticsearch):
    """Ensure canceled reservations keep no queue position after lottery rerun.

    Uses ``randbelow(return_value=0)`` so the shuffling is deterministic and
    easy to reason about: with two applications, one is canceled before the
    lottery, and we assert that the canceled reservation ends up with a
    ``queue_position`` of ``None`` and the remaining active reservation keeps
    a compact queue starting at 1.
    """
    apartment_properties = {
        "apartment_state_of_sale": ApartmentStateOfSale.FOR_SALE.value,
        "_language": "fi",
        "project_ownership_type": OwnershipType.HITAS.value,
        "project_application_end_time": (
            datetime.now().replace(tzinfo=timezone.get_default_timezone())
        )
        - timedelta(days=1),
    }
    apartments = generate_apartments(elasticsearch, 1, apartment_properties)
    apartment = apartments[0]

    first_application = _create_hitas_application_with_apartment(apartment.uuid)
    _create_hitas_application_with_apartment(apartment.uuid)

    canceled_reservation = ApartmentReservation.objects.get(
        application_apartment__application=first_application
    )
    cancel_reservation(canceled_reservation)

    distribute_apartments(apartment.project_uuid)

    canceled_reservation.refresh_from_db()
    active_queue_positions = list(
        ApartmentReservation.objects.active()
        .filter(apartment_uuid=apartment.uuid)
        .order_by("queue_position")
        .values_list("queue_position", flat=True)
    )

    assert canceled_reservation.queue_position is None
    assert active_queue_positions == [1]


@pytest.mark.django_db
@patch("application_form.services.lottery.hitas.secrets.randbelow", return_value=0)
def test_hitas_lottery_rerun_keeps_active_queue_compact(_randbelow, elasticsearch):
    """Ensure rerunning the lottery keeps active queue positions compact.

    Uses the same deterministic ``randbelow(return_value=0)`` so that with two
    applications we can cancel the first winner, rerun the lottery, and verify
    that the remaining active reservation's queue still starts at 1 without
    gaps created by the canceled reservation.
    """
    apartment_properties = {
        "apartment_state_of_sale": ApartmentStateOfSale.FOR_SALE.value,
        "_language": "fi",
        "project_ownership_type": OwnershipType.HITAS.value,
        "project_application_end_time": (
            datetime.now().replace(tzinfo=timezone.get_default_timezone())
        )
        - timedelta(days=1),
    }
    apartments = generate_apartments(elasticsearch, 1, apartment_properties)
    apartment = apartments[0]

    first_application = _create_hitas_application_with_apartment(apartment.uuid)
    _create_hitas_application_with_apartment(apartment.uuid)

    distribute_apartments(apartment.project_uuid)

    canceled_reservation = ApartmentReservation.objects.get(
        application_apartment__application=first_application
    )
    cancel_reservation(canceled_reservation)

    distribute_apartments(apartment.project_uuid)

    canceled_reservation.refresh_from_db()
    active_queue_positions = list(
        ApartmentReservation.objects.active()
        .filter(apartment_uuid=apartment.uuid)
        .order_by("queue_position")
        .values_list("queue_position", flat=True)
    )

    assert canceled_reservation.queue_position is None
    assert active_queue_positions == [1]


@pytest.mark.django_db
def test_hitas_children_priority_queue_ignores_canceled_children(elasticsearch):
    """Ensure child-priority lottery ignores canceled child applications.

    Creates one HITAS application with children and two without, cancels the
    child application before running the lottery and asserts that the active
    queue positions are ``[1, 2]``, proving that only active applications are
    considered when prioritizing families with children.
    """
    apartment_properties = {
        "apartment_state_of_sale": ApartmentStateOfSale.FOR_SALE.value,
        "_language": "fi",
        "project_ownership_type": OwnershipType.HITAS.value,
        "room_count": 3,
        "project_application_end_time": (
            datetime.now().replace(tzinfo=timezone.get_default_timezone())
        )
        - timedelta(days=1),
    }
    apartments = generate_apartments(elasticsearch, 1, apartment_properties)
    apartment = apartments[0]

    children_application = _create_hitas_application_with_apartment(
        apartment.uuid, has_children=True
    )
    canceled_reservation = ApartmentReservation.objects.get(
        application_apartment__application=children_application
    )
    cancel_reservation(canceled_reservation)

    _create_hitas_application_with_apartment(apartment.uuid, has_children=False)
    _create_hitas_application_with_apartment(apartment.uuid, has_children=False)

    distribute_apartments(apartment.project_uuid)

    active_queue_positions = list(
        ApartmentReservation.objects.active()
        .filter(apartment_uuid=apartment.uuid)
        .order_by("queue_position")
        .values_list("queue_position", flat=True)
    )

    assert active_queue_positions == [1, 2]


@pytest.mark.django_db
@patch(
    "application_form.services.lottery.hitas.secrets.randbelow",
    side_effect=[2, 1, 0],
)
def test_hitas_lottery_reverse_order_still_compact(_randbelow, elasticsearch):
    """Exercise a non-trivial but deterministic shuffle order.

    With three HITAS applications and ``randbelow(side_effect=[2, 1, 0])``,
    the lottery will pick the last, then middle, then first remaining position.
    The test asserts that even with this \"reverse\" selection order the final
    active queue positions are ``[1, 2, 3]``, i.e. the queue remains compact.
    """
    apartment_properties = {
        "apartment_state_of_sale": ApartmentStateOfSale.FOR_SALE.value,
        "_language": "fi",
        "project_ownership_type": OwnershipType.HITAS.value,
        "project_application_end_time": (
            datetime.now().replace(tzinfo=timezone.get_default_timezone())
        )
        - timedelta(days=1),
    }
    apartments = generate_apartments(elasticsearch, 1, apartment_properties)
    apartment = apartments[0]

    _create_hitas_application_with_apartment(apartment.uuid)
    _create_hitas_application_with_apartment(apartment.uuid)
    _create_hitas_application_with_apartment(apartment.uuid)

    distribute_apartments(apartment.project_uuid)

    active_queue_positions = list(
        ApartmentReservation.objects.active()
        .filter(apartment_uuid=apartment.uuid)
        .order_by("queue_position")
        .values_list("queue_position", flat=True)
    )

    assert active_queue_positions == [1, 2, 3]


@pytest.mark.django_db
@patch(
    "application_form.services.lottery.hitas._shuffle_queue_segment",
    side_effect=RuntimeError("forced failure in shuffle"),
)
def test_hitas_lottery_is_atomic_on_failure(_shuffle_segment, elasticsearch):
    """Verify HITAS lottery shuffle is atomic.

    - Create two HITAS applications and cancel the first to get one active and
      one canceled reservation for the same apartment.
    - Force ``_shuffle_queue_segment`` to raise ``RuntimeError`` during the
      lottery run to simulate a failure inside the shuffle.
    - Assert that ``list_position`` and ``queue_position`` tuples for all
      reservations are identical before and after the failure, proving the
      outer transaction rolls back any partial updates.
    """
    apartment_properties = {
        "apartment_state_of_sale": ApartmentStateOfSale.FOR_SALE.value,
        "_language": "fi",
        "project_ownership_type": OwnershipType.HITAS.value,
        "project_application_end_time": (
            datetime.now().replace(tzinfo=timezone.get_default_timezone())
        )
        - timedelta(days=1),
    }
    apartments = generate_apartments(elasticsearch, 1, apartment_properties)
    apartment = apartments[0]

    first_application = _create_hitas_application_with_apartment(apartment.uuid)
    _create_hitas_application_with_apartment(apartment.uuid)

    canceled_reservation = ApartmentReservation.objects.get(
        application_apartment__application=first_application
    )
    cancel_reservation(canceled_reservation)

    reservations_before = list(
        ApartmentReservation.objects.filter(apartment_uuid=apartment.uuid)
        .order_by("pk")
        .values_list("pk", "list_position", "queue_position", "state")
    )

    with pytest.raises(RuntimeError):
        distribute_apartments(apartment.project_uuid)

    reservations_after = list(
        ApartmentReservation.objects.filter(apartment_uuid=apartment.uuid)
        .order_by("pk")
        .values_list("pk", "list_position", "queue_position", "state")
    )

    assert reservations_after == reservations_before


@pytest.mark.django_db
def test_application_post_haso_submitted_late_end_of_queue(
    # add_application_to_queues_mock, api_client, elasticsearch
    drupal_server_api_client,
    elasticsearch,
):
    """
    HASO Applications added late should be at the end of the queue regardless of
    the applicant's right of residence number
    """
    profile = ProfileFactory()

    drupal_server_api_client.credentials(
        HTTP_AUTHORIZATION=f"Bearer {_create_token(profile)}"
    )

    late_customer_profile = ProfileFactory()

    drupal_server_api_client.credentials(
        HTTP_AUTHORIZATION=f"Bearer {_create_token(profile)}"
    )

    application_start_time = (datetime.now() - timedelta(days=10)).replace(
        tzinfo=timezone.get_default_timezone()
    )
    application_end_time = application_start_time + timedelta(days=20)

    apartment_properties = {
        "apartment_state_of_sale": ApartmentStateOfSale.FOR_SALE.value,
        "_language": "fi",
        "project_application_start_time": application_start_time,
        "project_application_end_time": application_end_time,
        "project_ownership_type": OwnershipType.HASO.value,
        "project_can_apply_afterwards": True,
    }

    apartments = generate_apartments(elasticsearch, 2, apartment_properties)

    on_time_applications = []
    for idx in range(5):
        on_time_customer_profile = ProfileFactory()

        on_time_application_data = create_application_data(
            on_time_customer_profile, ApplicationType.HASO, 1, apartments
        )
        on_time_application_data["profile"] = on_time_customer_profile.id
        on_time_application_data["right_of_residence"] = 1000 + idx

        response = drupal_server_api_client.post(
            reverse("application_form:application-list"),
            on_time_application_data,
            format="json",
        )
        assert response.status_code == 201
        on_time_application = Application.objects.get(
            external_uuid=response.json()["application_uuid"]
        )
        on_time_applications.append(on_time_application)

    # create late applications
    late_applications = []
    for idx in range(5):
        late_customer_profile = ProfileFactory()
        late_application_data = create_application_data(
            late_customer_profile, ApplicationType.HASO, 1, apartments
        )
        late_application_data["profile"] = late_customer_profile.id
        late_application_data["right_of_residence"] = 1 + idx

        with freeze_time(application_end_time + timedelta(days=2)):
            drupal_server_api_client.credentials(
                HTTP_AUTHORIZATION=f"Bearer {_create_token(late_customer_profile)}"
            )

            response = drupal_server_api_client.post(
                reverse("application_form:application-list"),
                late_application_data,
                format="json",
            )

            assert response.status_code == 201
            late_application = Application.objects.get(
                external_uuid=response.json()["application_uuid"]
            )

        late_applications.append(late_application)

    on_time_customer_profile = ProfileFactory()

    drupal_server_api_client.credentials(
        HTTP_AUTHORIZATION=f"Bearer {_create_token(on_time_customer_profile)}"
    )
    on_time_application_data = create_application_data(
        on_time_customer_profile, ApplicationType.HASO, 1, apartments
    )

    on_time_reservations = ApartmentReservation.objects.filter(
        application_apartment__application__in=on_time_applications
    )
    late_reservations = ApartmentReservation.objects.filter(
        application_apartment__application__in=late_applications,
        # submitted_late=True
    )

    highest_on_time_queue_pos = max(
        on_time_reservations.values_list("queue_position", flat=True)
    )
    lowest_late_time_queue_pos = max(
        late_reservations.values_list("queue_position", flat=True)
    )

    # Reservations for late applications should be marked with submitted_late = True
    assert [*late_reservations.values_list("submitted_late", flat=True).distinct()] == [
        True
    ]

    # Applications submitted on time should be higher in queue than late submitted ones
    assert highest_on_time_queue_pos < lowest_late_time_queue_pos

    pass


@pytest.mark.django_db
@patch("application_form.services.application.EmailMessage")
def test_application_post_haso_submitted_late(
    EmailMessageMock: MagicMock, drupal_server_api_client, elasticsearch
):
    profile = ProfileFactory(
        first_name="Heikki",
        last_name="Hakija",
        email="heikki.hakija@mail.com",
    )
    drupal_server_api_client.credentials(
        HTTP_AUTHORIZATION=f"Bearer {_create_token(profile)}"
    )
    application_start_time = (datetime.now() - timedelta(days=20)).replace(
        tzinfo=timezone.get_default_timezone()
    )
    application_end_time = application_start_time - timedelta(days=10)

    late_submit_haso_apartment_properties = {
        "apartment_state_of_sale": ApartmentStateOfSale.FOR_SALE.value,
        "_language": "fi",
        "project_application_start_time": application_start_time,
        "project_application_end_time": application_end_time,
        "project_ownership_type": OwnershipType.HASO.value,
        "project_can_apply_afterwards": True,
        "project_housing_company": "Testikatu 321",
        "project_estate_agent_email": "markku.myyja@mail.com",
    }

    apartments_late_submit: List[ApartmentDocument] = generate_apartments(
        elasticsearch, 5, late_submit_haso_apartment_properties
    )
    late_submit_data = create_application_data(
        profile, num_applicants=1, apartments=apartments_late_submit
    )

    late_submit_data["profile"] = profile.id

    with TestCase.captureOnCommitCallbacks(execute=True):
        response = drupal_server_api_client.post(
            reverse("application_form:application-list"),
            late_submit_data,
            format="json",
        )
    assert response.status_code == 201
    application = Application.objects.get(
        external_uuid=response.json()["application_uuid"]
    )
    assert application.submitted_late is True

    late_submit_reservation_count = ApartmentReservation.objects.filter(
        apartment_uuid__in=[ap.uuid for ap in apartments_late_submit],
        submitted_late=True,
    ).count()
    assert late_submit_reservation_count == len(apartments_late_submit)

    # ugly indentation to avoid text being unnecessarily indented in the email
    expected_body = f"""Kohteelle Testikatu 321 on tehty jälkihakemus.

Hakijan tiedot:
{profile.full_name}
{profile.email}

Haetut asunnot:\n"""

    for idx, apt in enumerate(apartments_late_submit):
        expected_body += f"{idx+1}. {apt.apartment_address}\n"

    # make sure email notification is sent to salesperson
    EmailMessageMock.assert_called_with(
        to=["markku.myyja@mail.com"],
        subject="Jälkihakemus Testikatu 321",
        body=expected_body,
    )

    assert EmailMessageMock().send.call_count == 1

    # make sure reservations are created
    assert ApartmentReservation.objects.filter(
        apartment_uuid__in=[apt.uuid for apt in apartments_late_submit],
    ).count() == len(apartments_late_submit)

    #  setting submitted_late to False manually in POST shouldnt be allowed
    customer_profile_2 = ProfileFactory()

    apartments_late_submit_manual = generate_apartments(
        elasticsearch, 5, late_submit_haso_apartment_properties
    )

    late_submit_manual_data = create_application_data(
        customer_profile_2, num_applicants=2, apartments=apartments_late_submit_manual
    )

    late_submit_manual_data["profile"] = customer_profile_2.id
    late_submit_manual_data["submitted_late"] = False

    response = drupal_server_api_client.post(
        reverse("application_form:application-list"),
        late_submit_manual_data,
        format="json",
    )
    assert response.status_code == 201
    second_application = Application.objects.get(
        external_uuid=response.json()["application_uuid"]
    )
    assert second_application.submitted_late is True

    # HITAS late submit is rejected when project_can_apply_afterwards is False
    apartments_late_submit_hitas = generate_apartments(
        elasticsearch,
        5,
        {
            "apartment_state_of_sale": ApartmentStateOfSale.FOR_SALE.value,
            "_language": "fi",
            "project_application_start_time": application_start_time,
            "project_application_end_time": application_end_time,
            "project_ownership_type": OwnershipType.HITAS.value,
            "project_can_apply_afterwards": False,
        },
    )

    customer_profile_3 = ProfileFactory()

    data = create_application_data(
        customer_profile_3, num_applicants=2, apartments=apartments_late_submit_hitas
    )
    data["profile"] = customer_profile_3.id
    response = drupal_server_api_client.post(
        reverse("application_form:application-list"), data, format="json"
    )
    assert response.status_code != 201

    # Test that ApartmentDocument.project_can_apply_afterwards is respected
    apartment_cant_apply_afterwards = generate_apartments(
        elasticsearch,
        10,
        {
            "apartment_state_of_sale": ApartmentStateOfSale.FOR_SALE.value,
            "_language": "fi",
            "project_application_start_time": application_start_time,
            "project_application_end_time": application_end_time,
            "project_can_apply_afterwards": False,
        },
    )
    customer_profile_4 = ProfileFactory()
    data = create_application_data(
        customer_profile_4,
        num_applicants=2,
        apartments=apartment_cant_apply_afterwards,
    )
    data["profile"] = customer_profile_4.id

    response = drupal_server_api_client.post(
        reverse("application_form:sales-application-list"), data, format="json"
    )
    assert response.status_code != 201


@pytest.mark.parametrize(
    "application_type", (ApplicationType.HITAS, ApplicationType.HASO)
)
@pytest.mark.django_db
def test_drupal_user_can_only_delete_own_application(
    elastic_single_project_with_apartments, api_client, application_type
):
    application_owner_profile = ProfileFactory()
    apartment = ApartmentDocumentFactory()

    application_deleter_profile = ProfileFactory()
    api_client.credentials(
        HTTP_AUTHORIZATION=f"Bearer {_create_token(application_deleter_profile)}"
    )
    application = ApplicationFactory(
        customer=CustomerFactory(primary_profile=application_owner_profile),
        type=application_type,
    )
    ApplicationApartmentFactory.create_application_with_apartments(
        [apartment.uuid], application
    )

    response = api_client.delete(
        reverse(
            "application_form:application-delete",
            kwargs={"application_uuid": application.external_uuid},
        ),
    )

    assert response.status_code == 403
    api_client.credentials(
        HTTP_AUTHORIZATION=f"Bearer {_create_token(application_owner_profile)}"
    )
    response = api_client.delete(
        reverse(
            "application_form:application-delete",
            kwargs={"application_uuid": application.external_uuid},
        ),
    )
    assert response.status_code == 204


@pytest.mark.django_db
@pytest.mark.parametrize(
    "reservation_state",
    (
        ApartmentReservationState.OFFERED,
        ApartmentReservationState.OFFER_ACCEPTED,
        ApartmentReservationState.ACCEPTED_BY_MUNICIPALITY,
        ApartmentReservationState.SOLD,
    ),
)
def test_application_to_already_reserved_project(
    api_client, elastic_single_project_with_apartments, reservation_state
):
    """
    Users who have a reservation that is committed to an apartment in a project
    shouldn't be allowed to create further applications to it.
    """
    apartment: ApartmentDocument = elastic_single_project_with_apartments[0]

    profile: Profile = ProfileFactory()
    customer = CustomerFactory(primary_profile=profile)
    ApartmentReservationFactory(
        apartment_uuid=apartment.uuid,
        customer=customer,
        state=reservation_state,
        application_apartment=ApplicationApartmentFactory(
            apartment_uuid=apartment.uuid,
            application=ApplicationFactory(customer=customer, applicants_count=1),
        ),
    )

    data = create_application_data(profile, apartments=[apartment])
    api_client.credentials(HTTP_AUTHORIZATION=f"Bearer {_create_token(profile)}")

    response = api_client.post(
        reverse("application_form:application-list"), data, format="json"
    )

    assert response.status_code == 400


@pytest.mark.django_db
def test_application_to_project_with_expired_offer_is_allowed(
    api_client, elastic_single_project_with_apartments
):
    """
    An expired offer must not block the customer from applying again.

    - Customer's only reservation in the project is OFFER_EXPIRED
    - Creating a new application to the project succeeds
    """
    apartment: ApartmentDocument = elastic_single_project_with_apartments[0]

    profile: Profile = ProfileFactory()
    customer = CustomerFactory(primary_profile=profile)
    ApartmentReservationFactory(
        apartment_uuid=apartment.uuid,
        customer=customer,
        state=ApartmentReservationState.OFFER_EXPIRED,
        application_apartment=ApplicationApartmentFactory(
            apartment_uuid=apartment.uuid,
            application=ApplicationFactory(customer=customer, applicants_count=1),
        ),
    )

    data = create_application_data(profile, apartments=[apartment])
    api_client.credentials(HTTP_AUTHORIZATION=f"Bearer {_create_token(profile)}")

    response = api_client.post(
        reverse("application_form:application-list"), data, format="json"
    )

    assert response.status_code == 201
