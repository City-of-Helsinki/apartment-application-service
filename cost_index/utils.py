from datetime import date
from decimal import Decimal, ROUND_HALF_UP

from django.core.exceptions import ObjectDoesNotExist

from cost_index.models import ApartmentRevaluation, CostIndex
from invoicing.enums import InstallmentType
from invoicing.models import ApartmentInstallment


def calculate_end_value(start_value: Decimal, start_date: date, end_date: date):
    start_index = determine_date_index(start_date)
    if start_index is None:
        raise ValueError("Start date is before the first CostIndex definition")

    end_index = determine_date_index(end_date)
    if end_index is None:
        raise ValueError("End date is before the first CostIndex definition")

    return adjust_value(start_value, start_index, end_index)


def determine_date_index(dt: date):
    index = CostIndex.objects.filter(valid_from__lte=dt).order_by("-valid_from").first()

    if index:
        return index.value
    return None


def adjust_value(value: Decimal, start_index: Decimal, end_index: Decimal):

    # don't adjust value downwards
    if end_index < start_index:
        end_index = start_index

    adjusted_value = value / start_index * end_index
    return Decimal(adjusted_value).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)


def current_right_of_occupancy_payment(
    apartment_uuid, original_right_of_occupancy_payment, not_after: date = None
):
    """
    Return current right of occupancy payment in cents
    """
    revaluation_qs = ApartmentRevaluation.objects.filter(
        apartment_reservation__apartment_uuid=apartment_uuid
    ).order_by("-end_date", "-id")

    if not_after:
        revaluation_qs = revaluation_qs.filter(end_date__lte=not_after)

    return _payment_from_revaluation(
        revaluation_qs.first(), original_right_of_occupancy_payment
    )


def _payment_from_revaluation(revaluation, original_right_of_occupancy_payment):
    """
    Return the right of occupancy payment in cents after a revaluation.

            Parameters:
                    revaluation (ApartmentRevaluation | None): Latest applicable
                    original_right_of_occupancy_payment (int): Cents, used when
                        there is no revaluation

            Returns:
                    payment (int): Right of occupancy payment in cents
    """
    if revaluation:
        return int(
            (revaluation.end_right_of_occupancy_payment + revaluation.alteration_work)
            * 100
        )
    return original_right_of_occupancy_payment


def preloaded_reservation_right_of_occupancy_payment(
    reservation, apartment_revaluations, original_right_of_occupancy_payment
):
    """
    Return reservation_right_of_occupancy_payment from preloaded data.

    Runs no queries when reservation has select_related("revaluation") and
    prefetch_related("apartment_installments").

            Parameters:
                    reservation (ApartmentReservation): Reservation with the
                        relations above loaded
                    apartment_revaluations (list[ApartmentRevaluation]): The
                        apartment's revaluations ordered by -end_date
                    original_right_of_occupancy_payment (int): Cents

            Returns:
                    payment (int): Right of occupancy payment in cents
    """
    try:
        return int(reservation.revaluation.start_right_of_occupancy_payment * 100)
    except ObjectDoesNotExist:
        pass

    payment_1 = next(
        (
            installment
            for installment in reservation.apartment_installments.all()
            if installment.type == InstallmentType.PAYMENT_1
        ),
        None,
    )
    not_after = payment_1.due_date if payment_1 else None
    latest = next(
        (r for r in apartment_revaluations if not not_after or r.end_date <= not_after),
        None,
    )
    return _payment_from_revaluation(latest, original_right_of_occupancy_payment)


def reservation_right_of_occupancy_payment(
    reservation_id,
    apartment_uuid,
    original_right_of_occupancy_payment,
):
    """
    Three ways to calculate

    1) From matching revaluation (start_right_of_occupancy_payment)
    2) From previous revaluation
    3) From original price

    """
    try:
        reservation_revaluation = ApartmentRevaluation.objects.get(
            apartment_reservation_id=reservation_id
        )
        return int(reservation_revaluation.start_right_of_occupancy_payment * 100)

    except ApartmentRevaluation.DoesNotExist:
        pass

    try:
        reservation_payment1 = ApartmentInstallment.objects.get(
            apartment_reservation_id=reservation_id,
            type=InstallmentType.PAYMENT_1,
        )
        return current_right_of_occupancy_payment(
            apartment_uuid,
            original_right_of_occupancy_payment,
            not_after=reservation_payment1.due_date,
        )
    except ApartmentInstallment.DoesNotExist:
        return current_right_of_occupancy_payment(
            apartment_uuid, original_right_of_occupancy_payment
        )
