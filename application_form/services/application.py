import logging
import uuid
from datetime import date
from typing import Iterable, List, Optional, Union

import sentry_sdk
from django.conf import settings
from django.contrib.auth import get_user_model
from django.core.mail import EmailMessage
from django.db import transaction
from django.db.models import QuerySet
from django.template.loader import render_to_string

from apartment.elastic.documents import ApartmentDocument
from apartment.elastic.queries import get_apartment
from apartment.enums import OwnershipType
from application_form.enums import (
    ApartmentQueueChangeEventType,
    ApartmentReservationCancellationReason,
    ApartmentReservationState,
    ApplicationType,
)
from application_form.models import (
    ApartmentReservation,
    ApartmentReservationStateChangeEvent,
    Applicant,
    Application,
    ApplicationApartment,
    Offer,
)
from application_form.services.queue import (
    add_application_to_queues,
    remove_queue_gaps,
    remove_reservation_from_queue,
)
from application_form.services.reservation import get_reservation_state
from audit_log import audit_logging
from audit_log.enums import Operation
from customer.services import get_or_create_customer_from_profiles
from users.models import Profile

_logger = logging.getLogger(__name__)

User = get_user_model()


# Reservation states that represent an irrevocable sale. Automatic winner
# recalculation (`_reserve_apartment`, `_reserve_haso_apartment`,
# `_update_reservation_state`) must never downgrade a reservation in one of these
# states - doing so corrupts the audit trail and silently un-sells apartments.
# Manual state changes via the sales UI remain allowed because they go through
# `ApartmentReservation.set_state` directly.
LOCKED_RESERVATION_STATES = frozenset({ApartmentReservationState.SOLD})


def _apartment_has_locked_winner(apartment_uuid: uuid.UUID) -> bool:
    """
    Return True when the apartment already has a sold reservation. In that case
    automatic winner recalculation must be skipped to avoid downgrading the
    committed winner.
    """
    return ApartmentReservation.objects.filter(
        apartment_uuid=apartment_uuid,
        state__in=LOCKED_RESERVATION_STATES,
    ).exists()


def get_sold_apartment_uuids(
    apartment_uuids: Iterable[uuid.UUID],
) -> List[uuid.UUID]:
    """
    Return apartment UUIDs that already have a sold reservation.

    Parameters:
        apartment_uuids (Iterable[uuid.UUID]): Target apartments in an application.

    Returns:
        List[uuid.UUID]: Subset of apartments that are already sold.
    """
    return [
        apartment_uuid
        for apartment_uuid in apartment_uuids
        if _apartment_has_locked_winner(apartment_uuid)
    ]


def _report_late_application_to_sold_apartments(
    apartment_uuids: Iterable[uuid.UUID],
    application_external_uuid: uuid.UUID,
) -> None:
    """
    Notify Sentry when a late application targets an apartment that is sold.

    Parameters:
        apartment_uuids (Iterable[uuid.UUID]): Apartments included in the application.
        application_external_uuid (uuid.UUID): Drupal application identifier.
    """
    sold_apartment_uuids = [
        str(apt_uuid)
        for apt_uuid in apartment_uuids
        if _apartment_has_locked_winner(apt_uuid)
    ]
    if not sold_apartment_uuids:
        return

    _logger.warning(
        "Late application %s submitted to sold apartment(s): %s",
        application_external_uuid,
        ", ".join(sold_apartment_uuids),
    )
    with sentry_sdk.push_scope() as scope:
        scope.set_context(
            "late_application_to_sold_apartment",
            {
                "application_external_uuid": str(application_external_uuid),
                "sold_apartment_uuids": sold_apartment_uuids,
            },
        )
        sentry_sdk.capture_message(
            "Late application submitted to sold apartment",
            level="warning",
        )


@transaction.atomic
def cancel_reservation(
    apartment_reservation: ApartmentReservation,
    user: User = None,
    comment: str = None,
    cancellation_reason: ApartmentReservationCancellationReason = None,
) -> ApartmentReservationStateChangeEvent:
    """
    Mark the reservation as canceled and remove it from the apartment queue.

    If the reservation has already won the apartment, then the winner for the apartment
    will be recalculated.
    """

    was_reserved = (
        apartment_reservation.state is not ApartmentReservationState.SUBMITTED
    )
    apartment_uuid = apartment_reservation.apartment_uuid
    apartment = get_apartment(apartment_uuid, include_project_fields=True)

    if (ownership_type := apartment.project_ownership_type.upper()) not in (
        "HASO",
        "HITAS",
        "PUOLIHITAS",
    ):
        raise ValueError(
            f"Apartment {apartment_reservation.apartment_uuid} has an invalid "
            f"project_ownership_type {ownership_type}"
        )

    state_change_event = remove_reservation_from_queue(
        apartment_reservation,
        user=user,
        comment=comment,
        cancellation_reason=cancellation_reason,
    )

    if was_reserved:
        if ownership_type == "HASO":
            _reserve_haso_apartment(apartment_uuid)
        else:
            _reserve_apartments([apartment_uuid], False)

    # Audit logging
    audit_logging.log(user, Operation.UPDATE, apartment_reservation)
    return state_change_event


def cancel_reservations_replaced_by_late_application(
    application: Application,
    project_apartment_uuids: Iterable[uuid.UUID],
    profile: Profile,
) -> None:
    """
    Cancel the customer's earlier reservations in a project after a resubmit.

    A HASO late application replaces the customer's previous reservations in the
    same project, so those are canceled and the new ones take over. Only the
    customer's own reservations are touched.

    Parameters:
        application (Application): Newly created late HASO application.
        project_apartment_uuids (Iterable[uuid.UUID]): Apartments in the project.
        profile (Profile): Primary profile of the applying customer.
    """
    application_apartments = application.application_apartments.all()
    new_reservation = (
        ApartmentReservation.objects.filter(
            application_apartment__in=application_apartments
        )
        .order_by("application_apartment__priority_number", "pk")
        .first()
    )
    if new_reservation is None:
        _logger.warning(
            "Late application %s has no reservation, skipping cancellation of "
            "replaced reservations",
            application.external_uuid,
        )
        return

    reservations_to_cancel = ApartmentReservation.objects.filter(
        apartment_uuid__in=project_apartment_uuids,
        application_apartment__application__customer__primary_profile__id=profile.id,
    ).exclude(application_apartment__in=application_apartments)

    for reservation in reservations_to_cancel:
        cancel_reservation(
            reservation,
            comment=(
                "Peruttu ja korvattu jälkihakemuksella, "
                f"varaus id: {new_reservation.pk}"
            ),
            cancellation_reason=ApartmentReservationCancellationReason.CANCELED,
        )


@transaction.atomic
def create_application(
    application_data: dict,
    user: Optional[User] = None,
    submitted_late: bool = False,
) -> Application:
    _logger.debug(
        "Creating a new application with external UUID %s",
        application_data["external_uuid"],
    )
    data = application_data.copy()
    profile = data.pop("profile")
    applicant_data = data.pop("applicant")
    additional_applicant_data = data.pop("additional_applicant", None)
    drupal_application_id = data.pop("drupal_application_id", None)
    customer = get_or_create_customer_from_profiles(
        profile, additional_applicant_data, data.get("has_children")
    )
    update_profile_from_application_data(profile, application_data)
    application = Application.objects.create(
        external_uuid=data.pop("external_uuid"),
        drupal_application_id=drupal_application_id,
        applicants_count=2 if additional_applicant_data else 1,
        type=data.pop("type"),
        has_children=data.pop("has_children"),
        right_of_residence=data.pop("right_of_residence"),
        right_of_residence_is_old_batch=data.pop(
            "right_of_residence_is_old_batch", None
        ),
        has_hitas_ownership=data.pop("has_hitas_ownership"),
        is_right_of_occupancy_housing_changer=data.pop(
            "is_right_of_occupancy_housing_changer"
        ),
        customer=customer,
        process_number=data.pop("process_number"),
        handler_information=data.pop("handler_information"),
        method_of_arrival=data.pop("method_of_arrival"),
        sender_names=data.pop("sender_names"),
        submitted_late=submitted_late,
    )

    Applicant.objects.create(
        first_name=applicant_data["first_name"],
        last_name=applicant_data["last_name"],
        email=applicant_data["email"],
        phone_number=applicant_data["phone_number"],
        street_address=applicant_data["street_address"],
        city=applicant_data["city"],
        postal_code=applicant_data["postal_code"],
        age=_calculate_age(applicant_data["date_of_birth"]),
        date_of_birth=applicant_data["date_of_birth"],
        ssn_suffix=applicant_data["ssn_suffix"],
        contact_language=applicant_data.get(
            "contact_language", profile.contact_language
        ),
        is_primary_applicant=True,
        application=application,
    )
    if additional_applicant_data:
        Applicant.objects.create(
            first_name=additional_applicant_data["first_name"],
            last_name=additional_applicant_data["last_name"],
            email=additional_applicant_data["email"],
            phone_number=additional_applicant_data["phone_number"],
            street_address=additional_applicant_data["street_address"],
            city=additional_applicant_data["city"],
            postal_code=additional_applicant_data["postal_code"],
            age=_calculate_age(additional_applicant_data["date_of_birth"]),
            date_of_birth=additional_applicant_data["date_of_birth"],
            ssn_suffix=additional_applicant_data["ssn_suffix"],
            application=application,
        )
    apartment_data = data.pop("apartments")
    apartment_uuids = []
    for apartment_item in apartment_data:
        apartment_uuid = apartment_item["identifier"]
        apartment_uuids.append(apartment_uuid)
        ApplicationApartment.objects.create(
            application=application,
            apartment_uuid=apartment_uuid,
            priority_number=apartment_item["priority"],
        )

    _logger.debug(
        "Application created with external UUID %s", application_data["external_uuid"]
    )

    add_application_to_queues(application, user=user)

    if submitted_late:
        _report_late_application_to_sold_apartments(
            apartment_uuids,
            application.external_uuid,
        )
        if application.type in (ApplicationType.HITAS, ApplicationType.PUOLIHITAS):
            _reserve_hitas_post_period_application(application, user)

    return application


def _reserve_hitas_post_period_application(
    application: Application, user: Optional[User] = None
) -> None:
    """
    Mark HITAS/puolihitas post-period reservations as reserved.

    A post-period reservation occupies a free apartment immediately, matching
    salesperson-created late reservations. If another reserved reservation
    already exists, the new one stays submitted.

    Parameters:
        application: Late HITAS or puolihitas application.
        user: Optional user recorded on the state-change event.
    """
    for application_apartment in application.application_apartments.select_related(
        "apartment_reservation"
    ):
        reservation = application_apartment.apartment_reservation
        existing_reservations = ApartmentReservation.objects.filter(
            apartment_uuid=reservation.apartment_uuid
        )
        state = get_reservation_state(existing_reservations)
        if reservation.state != state:
            reservation.set_state(state, user=user)


def update_profile_from_application_data(profile: Profile, data: dict) -> None:
    """
    Update Profile from application data.

    Fills ssn_suffix and email from the applicant data if they are empty in
    the profile. Existing values are never overwritten. Changes are saved
    once, bumping updated_at.
    """
    changed = []
    # Offer emails are sent only to Profile.email.
    email = (data.get("applicant", {}).get("email") or "").strip()
    if not (profile.email or "").strip() and email:
        profile.email = email
        changed.append("email")

    ssn_suffix = data.get("applicant", {}).get("ssn_suffix")
    if not profile.ssn_suffix and ssn_suffix:
        profile.ssn_suffix = ssn_suffix
        changed.append("ssn_suffix")
    elif profile.ssn_suffix != ssn_suffix:
        _logger.warning(
            "Profile %s has a different ssn_suffix than the application data",
            profile.pk,
        )

    if changed:
        profile.save(update_fields=[*changed, "updated_at"])


def get_ordered_applications(apartment_uuid: uuid.UUID) -> QuerySet:
    """
    Returns a list of all applications for the given apartment, ordered by their
    position in the queue.
    """
    return Application.objects.filter(
        application_apartments__in=ApplicationApartment.objects.filter(
            apartment_uuid=apartment_uuid
        ).exclude(
            apartment_reservation__queue_change_events__type=ApartmentQueueChangeEventType.REMOVED  # noqa: E501
        )
    ).order_by("application_apartments__apartment_reservation__queue_position")


def _cancel_lower_priority_apartments(
    application_apartment: ApplicationApartment,
    cancel_reserved: bool = True,
) -> List[ApplicationApartment]:
    """
    Given the winning apartment application, cancel each apartment application for the
    same project that has a lower priority than the reserved apartment, no matter what
    position they are in the queue. The canceled application is removed from the queue
    of the corresponding apartment.

    An applicant can only have one apartment reserved at a time. If the applicant has,
    for example, priority 2 apartment reserved, then the lower priority apartments will
    be given to other applicants. However, the applicant will still be queuing for the
    first-priority apartment.
    """
    states_to_cancel = [ApartmentReservationState.SUBMITTED]
    if cancel_reserved:
        states_to_cancel.append(ApartmentReservationState.RESERVED)
    app_apartments = application_apartment.application.application_apartments.all()
    lower_priority_app_apartments = app_apartments.filter(
        priority_number__gt=application_apartment.priority_number,
        apartment_reservation__state__in=states_to_cancel,
    )
    canceled_winners = []
    for app_apartment in lower_priority_app_apartments:
        if app_apartment.apartment_reservation.queue_position == 1:
            canceled_winners.append(app_apartment)
        cancel_reservation(
            app_apartment.apartment_reservation,
            cancellation_reason=ApartmentReservationCancellationReason.LOWER_PRIORITY,
        )
    return canceled_winners


def _calculate_age(dob: date) -> int:
    today = date.today()
    return today.year - dob.year - ((today.month, today.day) < (dob.month, dob.day))


def _reserve_apartments(
    apartment_uuids: Iterable[uuid.UUID],
    cancel_lower_priority_reserved: bool = True,
) -> None:
    apartments_to_process = set(list(apartment_uuids))
    while apartments_to_process:
        for apartment_uuid in apartments_to_process.copy():
            apartments_to_process.remove(apartment_uuid)
            # Mark the winner as "RESERVED"
            winner = _reserve_apartment(apartment_uuid)
            if winner is None:
                continue
            # If the winner has lower priority applications, we should cancel them.
            # This will modify the queues of other apartments, and if the apartment's
            # winner gets canceled, that apartment must be processed again.
            canceled_winners = _cancel_lower_priority_apartments(
                winner, cancel_lower_priority_reserved
            )
            apartments_to_process.update(app.apartment_uuid for app in canceled_winners)


def _reserve_haso_apartment(apartment_uuid: uuid.UUID) -> None:
    """
    Declare a winner for the given apartment.

    The application with the smallest right of residence number will be the winner.
    If there is a single winner, the state of that application will be changed to
    "RESERVED". If there are multiple winner candidates with the same right of residence
    number, their state will be changed to "REVIEW".

    If a winner has applied to other apartments in the same project with lower priority,
    then the applications with lower priority will be canceled and removed from their
    respective queues, unless their state is already "RESERVED".

    If the apartment already has a sold reservation, the winner has been
    irrevocably committed and this function returns without making any changes.
    Without this guard, a cancel cascade from a late HASO application would
    downgrade SOLD reservations back to RESERVED (ASU regression).
    """
    if _apartment_has_locked_winner(apartment_uuid):
        _logger.info(
            "Skipping _reserve_haso_apartment for apartment %s: apartment already "
            "has a sold reservation",
            apartment_uuid,
        )
        return

    # Get the applications in the queue, ordered by their queue position
    applications = get_ordered_applications(apartment_uuid)

    # There can be a single winner, or multiple winners if there are several
    # winning candidates with the same right of residence number.
    winning_applications = _find_winning_candidates(applications)

    if winning_applications.exists():
        # Set the reservation state to either "RESERVED" or "REVIEW"
        _update_reservation_state(winning_applications, apartment_uuid)

        # At this point the winner has been decided, but the winner may have outstanding
        # applications to other apartments. If they are lower priority, they should be
        # marked as "CANCELED" and deleted from the respective queues.
        _cancel_lower_priority_haso_applications(winning_applications, apartment_uuid)
    else:
        # There are no applications so the winning reservation is the one that is first
        # in the queue.
        winning_reservation = ApartmentReservation.objects.first_in_queue(
            apartment_uuid
        )
        if winning_reservation:
            winning_reservation.set_state(ApartmentReservationState.RESERVED)


def _update_reservation_state(
    applications: QuerySet, apartment_uuid: uuid.UUID
) -> None:
    """
    Update the state of the apartment application to either "RESERVED" or "REVIEW",
    depending on whether there is one or more winning candidates.

    Defensive guard: sold reservations are skipped so a sold reservation is
    never downgraded by automatic winner recalculation.
    """
    application_state = ApartmentReservationState.RESERVED
    if applications.count() > 1:
        application_state = ApartmentReservationState.REVIEW
    for application in applications:
        application_apartment = application.application_apartments.get(
            apartment_uuid=apartment_uuid
        )
        reservation = application_apartment.apartment_reservation
        if reservation.state in LOCKED_RESERVATION_STATES:
            _logger.warning(
                "Refusing to downgrade sold reservation %s (apartment=%s) to %s "
                "during winner recalculation",
                reservation.pk,
                apartment_uuid,
                application_state,
            )
            continue
        reservation.set_state(application_state)


def _reserve_apartment(apartment_uuid: uuid.UUID) -> Optional[ApplicationApartment]:
    """
    HITAS winner declaration. Mirrors `_reserve_haso_apartment`'s sold-state
    guard so a sold reservation is never downgraded by a cancel cascade or
    lottery re-run.
    """
    if _apartment_has_locked_winner(apartment_uuid):
        _logger.info(
            "Skipping _reserve_apartment for apartment %s: apartment already "
            "has a sold reservation",
            apartment_uuid,
        )
        return None

    # The winning application is whoever is at first position in the queue
    winning_application = get_ordered_applications(apartment_uuid).first()

    if winning_application:
        winning_reservation = winning_application.application_apartments.get(
            apartment_uuid=apartment_uuid
        ).apartment_reservation
    else:
        # There are no applications so the winning reservation is the first reservation
        # in the queue
        winning_reservation = (
            ApartmentReservation.objects.exclude(
                state=ApartmentReservationState.CANCELED
            )
            .filter(apartment_uuid=apartment_uuid)
            .order_by("queue_position")
            .first()
        )

        if not winning_reservation:
            return None

    winning_reservation.set_state(ApartmentReservationState.RESERVED)

    return winning_reservation.application_apartment


def _cancel_lower_priority_haso_applications(
    winning_applications: QuerySet,
    reserved_apartment_uuid: uuid.UUID,
) -> None:
    """
    Go through the given winning applications, and cancel each application made for
    an apartment that has a lower priority than the reserved apartment.
    Only cancel RESERVED or SUBMITTED reservations.
    The canceled application is removed from the queue of the corresponding apartment.
    """
    for app in winning_applications:
        app_apartments = app.application_apartments.all()
        priority = app_apartments.get(
            apartment_uuid=reserved_apartment_uuid
        ).priority_number
        low_priority_app_apartments = app_apartments.filter(
            priority_number__gt=priority,
            apartment_reservation__state__in=[
                ApartmentReservationState.SUBMITTED,
                ApartmentReservationState.RESERVED,
            ],
        )
        for app_apartment in low_priority_app_apartments:
            cancel_reservation(
                app_apartment.apartment_reservation,
                cancellation_reason=ApartmentReservationCancellationReason.LOWER_PRIORITY,  # noqa: E501
            )


def _find_winning_candidates(applications: QuerySet) -> QuerySet:
    """Return all applications that have the smallest right of residence number."""
    if not applications.exists():
        return applications.none()

    first_app = applications.first()
    first_app_right_of_residence = first_app.right_of_residence
    first_app_right_of_residence_is_old_batch = (
        first_app.right_of_residence_is_old_batch
    )
    return applications.filter(
        right_of_residence=first_app_right_of_residence,
        right_of_residence_is_old_batch=first_app_right_of_residence_is_old_batch,
    )


def delete_application(application: Application):

    for application_apartment in application.application_apartments.all():
        ApartmentReservation.objects.filter(
            application_apartment=application_apartment
        ).delete()
        application_apartment.delete()

    application.applicants.all().delete()

    application.delete()
    remove_queue_gaps(get_apartment(application_apartment.apartment_uuid))


def _is_hitas_project(project: ApartmentDocument) -> bool:
    """
    Tell whether the project is a HITAS project.

    Parameters:
        project (ApartmentDocument): Elastic project document.

    Returns:
        bool: True for HITAS ownership type (case-insensitive).
    """
    ownership_type = project.project_ownership_type or ""
    return ownership_type.lower() == OwnershipType.HITAS.value


def get_sales_notification_recipients(project: ApartmentDocument) -> List[str]:
    """
    Resolve the recipients of a late-application sales notification.

    The project estate agent is always notified. HITAS projects also notify the
    general sales mailbox. Empty addresses and duplicates are dropped.

    Parameters:
        project (ApartmentDocument): Elastic project document.

    Returns:
        recipients (List[str]): Email addresses in notification order.
    """
    candidates = [project.project_estate_agent_email]
    if _is_hitas_project(project):
        candidates.append(settings.SALES_NOTIFICATION_EMAIL)
    return list(dict.fromkeys(email for email in candidates if email))


def send_sales_notification_email(
    application: Application,
    project: ApartmentDocument,
    application_apartment_uuids: List[Union[uuid.UUID, str]],
):
    """
    Notify sales of a late application.

    HITAS late reservations use a template that includes the created offer.
    Nothing is sent when no recipient can be resolved.

    Parameters:
        application (Application): The late application.
        project (ApartmentDocument): Elastic project document.
        application_apartment_uuids (List): Apartments in the application.
    """
    recipients = get_sales_notification_recipients(project)
    if not recipients:
        _logger.warning(
            "Late application %s sales notification not sent: no recipients",
            application.external_uuid,
        )
        return

    primary_profile = application.customer.primary_profile
    apartments = [get_apartment(uuid) for uuid in application_apartment_uuids]

    if _is_hitas_project(project):
        email_subject = f"Jälkihakemus ja tarjous {project.project_housing_company}"
        offers_by_apartment_uuid = {
            str(offer.apartment_reservation.apartment_uuid): offer
            for offer in Offer.objects.filter(
                apartment_reservation__application_apartment__application=application
            ).select_related("apartment_reservation")
        }
        template_name = "email_hitas_late_reservation.html"
        context = {
            "project": project,
            "primary_profile": primary_profile,
            "reserved_apartments": [
                {
                    "apartment": apartment,
                    "offer": offers_by_apartment_uuid.get(str(apartment.uuid)),
                }
                for apartment in apartments
            ],
        }
    else:
        email_subject = f"Jälkihakemus {project.project_housing_company}"
        template_name = "email_late_application.html"
        context = {
            "project": project,
            "applied_apartments": apartments,
            "primary_profile": primary_profile,
        }

    # render body with Django's template engine for cleaner code
    email_body = render_to_string(template_name, context=context)

    msg = EmailMessage(
        subject=email_subject,
        body=email_body,
        to=recipients,
    )

    msg.send()
