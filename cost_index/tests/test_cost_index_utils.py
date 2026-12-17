import itertools
from datetime import date, timedelta
from decimal import Decimal

import pytest
from django.utils import timezone
from freezegun import freeze_time
from pytest import mark

from application_form.enums import ApartmentReservationState
from application_form.models import ApartmentReservation
from application_form.tests.factories import ApartmentReservationFactory
from cost_index.models import ApartmentRevaluation, CostIndex
from cost_index.tests.factories import ApartmentRevaluationFactory
from cost_index.utils import (
    adjust_value,
    calculate_end_value,
    reservation_right_of_occupancy_payment,
)
from invoicing.enums import InstallmentType
from invoicing.tests.factories import ApartmentInstallmentFactory

ORIGINAL_RIGHT_OF_OCCUPANCY_PAYMENT = 1_234_500
# Unique list positions avoid the deferred apartment/list_position constraint.
_LIST_POSITIONS = itertools.count(1)


@mark.django_db
def test_cost_index_no_price_decrease():
    """
    Assert that the price of an apartment doesn't go down if the price index has
    gone down from original purchase date.

    e.g. Cost index at 7.3.2024 is 100.0 and on 7.3.2025 its 90
    """
    original_value = 10_000
    assert (
        adjust_value(
            original_value,
            start_index=Decimal("100.00"),
            end_index=Decimal("90.00"),
        )
        >= original_value
    )
    assert (
        adjust_value(
            original_value,
            start_index=Decimal("100.00"),
            end_index=Decimal("110.00"),
        )
        == 11_000
    )

    pass


@mark.django_db
def test_cost_index_utils_correct():
    cost_index_data = [
        {"value": Decimal("99.998"), "valid_from": date(2022, 11, 23)},
        {"value": Decimal("50.00"), "valid_from": date(2022, 11, 24)},
        {"value": Decimal("200.00"), "valid_from": date(2022, 11, 25)},
        {"value": Decimal("200.998"), "valid_from": date(2022, 11, 26)},
    ]
    cost_index_objs = [CostIndex(**data) for data in cost_index_data]
    CostIndex.objects.bulk_create(cost_index_objs)

    # Test the very basics
    assert calculate_end_value(
        Decimal("99.989"), date(2022, 11, 23), date(2022, 11, 23)
    ) == Decimal("99.99")
    assert calculate_end_value(
        Decimal("100.00"), date(2022, 11, 23), date(2022, 11, 24)
    ) == Decimal(
        "100.00"
    )  # value shouldn't be adjusted downwards
    assert calculate_end_value(
        Decimal("100.00"), date(2022, 11, 23), date(2022, 11, 25)
    ) == Decimal("200.00")
    assert calculate_end_value(
        Decimal("100.00"), date(2022, 11, 24), date(2022, 11, 25)
    ) == Decimal("400.00")

    # Test rounding behaviour
    assert calculate_end_value(
        Decimal("100.01"), date(2022, 11, 23), date(2022, 11, 26)
    ) == Decimal("201.02")

    with pytest.raises(ValueError):
        calculate_end_value(Decimal("100.00"), date(1988, 11, 22), date(2022, 11, 23))

    with pytest.raises(ValueError):
        calculate_end_value(Decimal("100.00"), date(1988, 11, 23), date(2022, 11, 22))


@pytest.mark.django_db
def test_apartment_revaluation_effect_on_apartment_document(
    drupal_server_api_client, elastic_haso_project_with_5_apartments
):
    _, haso_apartments = elastic_haso_project_with_5_apartments

    haso_0 = haso_apartments[0]
    haso_0_reservation_0 = ApartmentReservationFactory(
        apartment_uuid=haso_0.uuid,
        state=ApartmentReservationState.CANCELED,
        list_position=1,
    )
    assert (
        haso_0.right_of_occupancy_payment == haso_0.current_right_of_occupancy_payment
    )

    now = timezone.now()
    with freeze_time(now - timedelta(hours=2000)):
        ApartmentRevaluationFactory(
            apartment_reservation=haso_0_reservation_0,
        )

    assert (
        haso_0.right_of_occupancy_payment != haso_0.current_right_of_occupancy_payment
    )


def _create_revaluation(
    apartment_uuid,
    end_date: date,
    start_payment: str,
    end_payment: str,
    alteration_work: str,
    reservation: ApartmentReservation = None,
) -> ApartmentRevaluation:
    """
    Create a revaluation with explicit values for the given apartment.

            Parameters:
                    apartment_uuid (UUID): Apartment the revaluation belongs to
                    end_date (date): Revaluation end date
                    start_payment (str): start_right_of_occupancy_payment
                    end_payment (str): end_right_of_occupancy_payment
                    alteration_work (str): Alteration work amount
                    reservation (ApartmentReservation): Owning reservation;
                    a new one on the apartment is created when omitted

            Returns:
                    revaluation (ApartmentRevaluation): Created revaluation
    """
    if reservation is None:
        reservation = ApartmentReservationFactory(
            apartment_uuid=apartment_uuid, list_position=next(_LIST_POSITIONS)
        )
    return ApartmentRevaluationFactory(
        apartment_reservation=reservation,
        start_date=end_date - timedelta(days=365),
        end_date=end_date,
        start_cost_index_value=Decimal("100.00"),
        end_cost_index_value=Decimal("110.00"),
        start_right_of_occupancy_payment=Decimal(start_payment),
        end_right_of_occupancy_payment=Decimal(end_payment),
        alteration_work=Decimal(alteration_work),
    )


def _create_apartment_revaluations(apartment_uuid) -> dict:
    """
    Create three revaluations on other reservations of the apartment.

            Parameters:
                    apartment_uuid (UUID): Apartment the revaluations belong to

            Returns:
                    revaluations (dict): Revaluations keyed "old", "middle", "new"
    """
    return {
        "old": _create_revaluation(
            apartment_uuid, date(2021, 1, 1), "1000.00", "1100.00", "10.00"
        ),
        "middle": _create_revaluation(
            apartment_uuid, date(2022, 3, 1), "2000.00", "2200.00", "20.00"
        ),
        "new": _create_revaluation(
            apartment_uuid, date(2023, 1, 1), "3000.00", "3300.00", "30.00"
        ),
    }


def _load_preloaded_inputs(reservation_id: int) -> tuple:
    """
    Load a reservation and its apartment revaluations as the view preloads them.

            Parameters:
                    reservation_id (int): Reservation primary key

            Returns:
                    inputs (tuple): Reservation with revaluation and installments
                    loaded, and the apartment revaluations ordered by -end_date
    """
    reservation = (
        ApartmentReservation.objects.select_related("revaluation")
        .prefetch_related("apartment_installments")
        .get(pk=reservation_id)
    )
    apartment_revaluations = list(
        ApartmentRevaluation.objects.filter(
            apartment_reservation__apartment_uuid=reservation.apartment_uuid
        ).order_by("-end_date")
    )
    return reservation, apartment_revaluations


def _assert_preloaded_matches(
    reservation: ApartmentReservation, django_assert_num_queries
) -> int:
    """
    Assert the preloaded function equals the query-based one without queries.

            Parameters:
                    reservation (ApartmentReservation): Reservation to evaluate
                    django_assert_num_queries: pytest-django query count fixture

            Returns:
                    value (int): Right of occupancy payment in cents
    """
    # Imported lazily so a missing function fails these tests, not collection.
    from cost_index.utils import preloaded_reservation_right_of_occupancy_payment

    expected = reservation_right_of_occupancy_payment(
        reservation.id,
        reservation.apartment_uuid,
        ORIGINAL_RIGHT_OF_OCCUPANCY_PAYMENT,
    )
    loaded_reservation, apartment_revaluations = _load_preloaded_inputs(reservation.id)

    with django_assert_num_queries(0):
        actual = preloaded_reservation_right_of_occupancy_payment(
            loaded_reservation,
            apartment_revaluations,
            ORIGINAL_RIGHT_OF_OCCUPANCY_PAYMENT,
        )

    assert actual == expected
    return actual


@pytest.mark.django_db
def test_preloaded_payment_uses_reservation_own_revaluation(
    django_assert_num_queries,
):
    """
    - Reservation has its own revaluation and a PAYMENT_1 installment
    - Apartment has other revaluations
    - Expects start_right_of_occupancy_payment of the own revaluation, no queries
    """
    reservation = ApartmentReservationFactory(list_position=next(_LIST_POSITIONS))
    _create_apartment_revaluations(reservation.apartment_uuid)
    ApartmentInstallmentFactory(
        apartment_reservation=reservation,
        type=InstallmentType.PAYMENT_1,
        due_date=date(2022, 6, 1),
    )
    _create_revaluation(
        reservation.apartment_uuid,
        date(2020, 1, 1),
        "4000.00",
        "4400.00",
        "40.00",
        reservation=reservation,
    )

    value = _assert_preloaded_matches(reservation, django_assert_num_queries)

    assert value == 400_000


@pytest.mark.django_db
def test_preloaded_payment_uses_latest_revaluation_before_payment_1_due_date(
    django_assert_num_queries,
):
    """
    - Reservation has no own revaluation and a PAYMENT_1 due on 2022-06-01
    - Apartment revaluations end 2021-01-01, 2022-03-01 and 2023-01-01
    - Expects the 2022-03-01 revaluation (end payment + alteration), no queries
    """
    reservation = ApartmentReservationFactory(list_position=next(_LIST_POSITIONS))
    _create_apartment_revaluations(reservation.apartment_uuid)
    ApartmentInstallmentFactory(
        apartment_reservation=reservation,
        type=InstallmentType.PAYMENT_1,
        due_date=date(2022, 6, 1),
    )

    value = _assert_preloaded_matches(reservation, django_assert_num_queries)

    assert value == 222_000


@pytest.mark.django_db
def test_preloaded_payment_includes_revaluation_ending_on_due_date(
    django_assert_num_queries,
):
    """
    - PAYMENT_1 due date equals the end date of the middle revaluation
    - Expects the middle revaluation to be used (end_date <= due_date)
    """
    reservation = ApartmentReservationFactory(list_position=next(_LIST_POSITIONS))
    _create_apartment_revaluations(reservation.apartment_uuid)
    ApartmentInstallmentFactory(
        apartment_reservation=reservation,
        type=InstallmentType.PAYMENT_1,
        due_date=date(2022, 3, 1),
    )

    value = _assert_preloaded_matches(reservation, django_assert_num_queries)

    assert value == 222_000


@pytest.mark.django_db
def test_preloaded_payment_with_payment_1_without_due_date_uses_latest(
    django_assert_num_queries,
):
    """
    - Reservation has a PAYMENT_1 installment with due_date None
    - Expects the latest apartment revaluation (no date filter), no queries
    """
    reservation = ApartmentReservationFactory(list_position=next(_LIST_POSITIONS))
    _create_apartment_revaluations(reservation.apartment_uuid)
    ApartmentInstallmentFactory(
        apartment_reservation=reservation,
        type=InstallmentType.PAYMENT_1,
        due_date=None,
    )

    value = _assert_preloaded_matches(reservation, django_assert_num_queries)

    assert value == 333_000


@pytest.mark.django_db
def test_preloaded_payment_without_payment_1_uses_latest(
    django_assert_num_queries,
):
    """
    - Reservation has only a PAYMENT_2 installment dated before all revaluations
    - Expects the latest apartment revaluation, no queries
    """
    reservation = ApartmentReservationFactory(list_position=next(_LIST_POSITIONS))
    _create_apartment_revaluations(reservation.apartment_uuid)
    ApartmentInstallmentFactory(
        apartment_reservation=reservation,
        type=InstallmentType.PAYMENT_2,
        due_date=date(2020, 1, 1),
    )

    value = _assert_preloaded_matches(reservation, django_assert_num_queries)

    assert value == 333_000


@pytest.mark.django_db
def test_preloaded_payment_without_revaluations_returns_original(
    django_assert_num_queries,
):
    """
    - Apartment has no revaluations; reservation has a PAYMENT_1 installment
    - Expects the original right of occupancy payment, no queries
    """
    reservation = ApartmentReservationFactory(list_position=next(_LIST_POSITIONS))
    ApartmentInstallmentFactory(
        apartment_reservation=reservation,
        type=InstallmentType.PAYMENT_1,
        due_date=date(2022, 6, 1),
    )

    value = _assert_preloaded_matches(reservation, django_assert_num_queries)

    assert value == ORIGINAL_RIGHT_OF_OCCUPANCY_PAYMENT


@pytest.mark.django_db
def test_preloaded_payment_with_payment_1_before_all_revaluations_returns_original(
    django_assert_num_queries,
):
    """
    - PAYMENT_1 is due before every apartment revaluation end date
    - Expects the original right of occupancy payment, no queries
    """
    reservation = ApartmentReservationFactory(list_position=next(_LIST_POSITIONS))
    _create_apartment_revaluations(reservation.apartment_uuid)
    ApartmentInstallmentFactory(
        apartment_reservation=reservation,
        type=InstallmentType.PAYMENT_1,
        due_date=date(2020, 1, 1),
    )

    value = _assert_preloaded_matches(reservation, django_assert_num_queries)

    assert value == ORIGINAL_RIGHT_OF_OCCUPANCY_PAYMENT
