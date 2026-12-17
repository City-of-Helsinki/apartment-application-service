import logging
import time
from collections import defaultdict
from datetime import datetime

from django.core.cache import cache as django_cache
from django.db import transaction
from django.db.models import Case, F, IntegerField, Prefetch, Q, Value, When
from django.shortcuts import get_object_or_404
from rest_framework import mixins, viewsets
from rest_framework.decorators import action
from rest_framework.pagination import PageNumberPagination
from rest_framework.response import Response

from apartment.elastic.queries import get_apartments_for_uuids
from application_form.enums import ApartmentReservationState
from application_form.models import (
    ApartmentReservation,
    ApartmentReservationStateChangeEvent,
    LotteryEvent,
)
from audit_log.viewsets import AuditLoggingModelViewSet
from cost_index.models import ApartmentRevaluation
from customer.api.sales.serializers import (
    CustomerApartmentReservationSerializer,
    CustomerCommentSerializer,
    CustomerListSerializer,
    CustomerSerializer,
)
from customer.models import Customer, CustomerComment
from invoicing.models import ApartmentInstallment

logger = logging.getLogger(__name__)

_ALONE_PARTNER_SENTINEL = "<ALONE>"
_GROUP_CACHE_KEY = "customer_group_ids:v2:{}:{}"  # version, customer id
_GROUP_CACHE_VERSION_KEY = "customer_group_ids:version"
# shortcut: short because the default locmem cache is per worker process and
# other workers miss invalidations; raise it once CACHE_URL is a shared cache.
GROUP_CACHE_TTL_SECONDS = 60


def _normalize_hetu(value):
    """Return a normalized hetu-like string with surrounding whitespace removed."""
    return (value or "").strip()


def _has_meaningful_value(value) -> bool:
    """Return whether value should overwrite merged list attributes."""
    if value is None:
        return False
    if isinstance(value, str):
        normalized_value = value.strip()
        return bool(normalized_value and normalized_value != "-")
    return True


def _merge_customer_list_row_from_latest(
    *,
    canonical_customer: Customer,
    latest_customer: Customer,
) -> Customer:
    """Merge list-visible attributes from latest customer into canonical customer."""
    if canonical_customer.id == latest_customer.id:
        return canonical_customer

    primary_profile_fields = [
        "first_name",
        "last_name",
        "email",
        "phone_number",
    ]
    for field_name in primary_profile_fields:
        latest_value = getattr(latest_customer.primary_profile, field_name)
        if _has_meaningful_value(latest_value):
            setattr(canonical_customer.primary_profile, field_name, latest_value)

    if canonical_customer.secondary_profile and latest_customer.secondary_profile:
        secondary_profile_fields = ["first_name", "last_name"]
        for field_name in secondary_profile_fields:
            latest_value = getattr(latest_customer.secondary_profile, field_name)
            if _has_meaningful_value(latest_value):
                setattr(canonical_customer.secondary_profile, field_name, latest_value)

    if _has_meaningful_value(latest_customer.right_of_residence):
        canonical_customer.right_of_residence = latest_customer.right_of_residence

    return canonical_customer


def _get_customer_hetu_candidates(customer: Customer) -> list[str]:
    """Return normalized primary and secondary hetu candidates for customer."""
    return [
        _normalize_hetu(
            getattr(customer.primary_profile, "national_identification_number", None)
        ),
        _normalize_hetu(
            getattr(customer.secondary_profile, "national_identification_number", None)
        ),
    ]


def _get_hetu_group_candidates(hetus: list[str]) -> list[Customer]:
    """
    Return customers having any of the given hetus as primary or secondary.

    Every encrypted hetu filter decrypts each scanned row, so each profile
    side gets one IN filter: two decrypts per customer row, whatever the
    number of hetus. Scanning customers rather than profiles skips profiles
    that belong to no customer.

            Parameters:
                    hetus (list[str]): Non-empty normalized hetu values

            Returns:
                    candidates (list[Customer]): Matching customers ordered by id
    """
    return list(
        Customer.objects.select_related("primary_profile", "secondary_profile")
        .filter(
            Q(primary_profile__national_identification_number__in=hetus)
            | Q(secondary_profile__national_identification_number__in=hetus)
        )
        .order_by("id")
    )


def _build_hetu_participation(
    *,
    candidates: list[Customer],
    hetu: str,
) -> tuple[set, set]:
    """Return participant customer IDs and partner hetu set for one hetu."""
    participant_customer_ids = set()
    participant_partners = set()

    for candidate in candidates:
        candidate_primary_hetu = _normalize_hetu(
            getattr(candidate.primary_profile, "national_identification_number", None)
        )
        candidate_secondary_hetu = _normalize_hetu(
            getattr(candidate.secondary_profile, "national_identification_number", None)
        )

        if candidate_primary_hetu == hetu:
            participant_customer_ids.add(candidate.id)
            participant_partners.add(
                candidate_secondary_hetu or _ALONE_PARTNER_SENTINEL
            )
        if candidate_secondary_hetu == hetu:
            participant_customer_ids.add(candidate.id)
            participant_partners.add(candidate_primary_hetu or _ALONE_PARTNER_SENTINEL)

    return participant_customer_ids, participant_partners


def _find_customer_group_ids(
    customer: Customer,
    candidates: list[Customer],
) -> list[int]:
    """
    Return the customer's strict safe-solo or safe-pair group IDs.

            Parameters:
                    customer (Customer): Customer to group
                    candidates (list[Customer]): Every customer sharing a hetu
                        with customer, from _get_hetu_group_candidates

            Returns:
                    grouped_ids (list[int]): Sorted group IDs, or [customer.id]
    """
    hetus = [hetu for hetu in _get_customer_hetu_candidates(customer) if hetu]
    # Raw stored values, matching what the database hetu filter compared.
    raw_hetus = {
        c.id: (
            getattr(c.primary_profile, "national_identification_number", None),
            getattr(c.secondary_profile, "national_identification_number", None),
        )
        for c in candidates
    }
    participation = {
        hetu: _build_hetu_participation(
            candidates=[c for c in candidates if hetu in raw_hetus[c.id]],
            hetu=hetu,
        )
        for hetu in hetus
    }

    # Safe solo: every customer with this hetu has it alone.
    for hetu in hetus:
        participant_ids, partners = participation[hetu]
        if (
            len(participant_ids) > 1
            and partners == {_ALONE_PARTNER_SENTINEL}
            and customer.id in participant_ids
        ):
            return sorted(participant_ids)

    # Strict safe pair: both hetus only ever appear together.
    if len(hetus) == 2:
        primary_hetu, secondary_hetu = hetus
        pair_ids = [
            c.id
            for c in candidates
            if raw_hetus[c.id]
            in ((primary_hetu, secondary_hetu), (secondary_hetu, primary_hetu))
        ]
        if (
            len(pair_ids) > 1
            and customer.id in pair_ids
            and participation[primary_hetu][1] == {secondary_hetu}
            and participation[secondary_hetu][1] == {primary_hetu}
        ):
            return sorted(pair_ids)

    return [customer.id]


def _bump_group_cache_version() -> None:
    """
    Start a new customer group cache version, logging instead of raising.

    A cache outage must not fail the database write that triggered this;
    entries cached under the old version expire within the cache TTL.
    """
    try:
        django_cache.set(_GROUP_CACHE_VERSION_KEY, time.time_ns(), None)
    except Exception:
        logger.exception("Customer group cache invalidation failed")


def invalidate_customer_groups(**kwargs) -> None:
    """
    Invalidate every cached customer group by starting a new cache version.

    Connected in customer.apps to Customer and Profile post_save/post_delete
    and bulk_write; accepts and ignores the signal arguments. Bumps again on
    commit: a request between the write and the commit could otherwise cache
    the old rows under the new version.
    """
    _bump_group_cache_version()
    transaction.on_commit(_bump_group_cache_version)


def _group_cache_version() -> int:
    """
    Return the current customer group cache version, creating one if missing.

            Returns:
                    version (int): Version included in group cache keys
    """
    version = django_cache.get(_GROUP_CACHE_VERSION_KEY)
    if version is None:
        # A fresh version: entries cached under an evicted one are ignored.
        new_version = time.time_ns()
        django_cache.add(_GROUP_CACHE_VERSION_KEY, new_version, None)
        version = django_cache.get(_GROUP_CACHE_VERSION_KEY) or new_version
    return version


def _resolve_customer_groups(
    customers: list[Customer],
    *,
    use_cache: bool = True,
) -> dict[int, list[int]]:
    """
    Return grouping IDs for each customer by strict safe-solo/safe-pair rules.

    Customers missing from the Django cache are grouped together with one
    hetu lookup in total. Results are cached for every group member under
    the current cache version, which every Customer or Profile change bumps.

            Parameters:
                    customers (list[Customer]): Customers with profiles loaded
                    use_cache (bool): False skips reading the Django cache,
                        for writes that must not use a stale group

            Returns:
                    groups (dict[int, list[int]]): Customer id to sorted group IDs
    """
    version = _group_cache_version()
    keys = {c.id: _GROUP_CACHE_KEY.format(version, c.id) for c in customers}
    cached = django_cache.get_many(list(keys.values())) if use_cache else {}
    groups = {c.id: cached[keys[c.id]] for c in customers if keys[c.id] in cached}

    missing = [c for c in customers if c.id not in groups]
    hetus = {h for c in missing for h in _get_customer_hetu_candidates(c) if h}
    candidates = _get_hetu_group_candidates(sorted(hetus)) if hetus else []
    new_entries = {}
    for customer in missing:
        grouped_ids = _find_customer_group_ids(customer, candidates)
        groups[customer.id] = grouped_ids
        new_entries.update(
            {_GROUP_CACHE_KEY.format(version, i): grouped_ids for i in grouped_ids}
        )
    django_cache.set_many(new_entries, GROUP_CACHE_TTL_SECONDS)
    return groups


def _resolve_customer_group_customer_ids(
    customer: Customer,
    *,
    use_cache: bool = True,
) -> list[int]:
    """
    Return grouping IDs for one customer, see _resolve_customer_groups.

            Parameters:
                    customer (Customer): Customer with profiles loaded
                    use_cache (bool): False skips reading the Django cache

            Returns:
                    grouped_ids (list[int]): Sorted group IDs, or [customer.id]
    """
    return _resolve_customer_groups([customer], use_cache=use_cache)[customer.id]


class CustomerReservationsPagination(PageNumberPagination):
    """Pagination for the customer's apartment reservations sub-resource."""

    page_size = 5
    page_size_query_param = "page_size"
    max_page_size = 50


class CustomerViewSet(AuditLoggingModelViewSet):
    SEARCH_VALUE_MIN_LENGTH = 2

    queryset = Customer.objects.all().order_by(
        "primary_profile__last_name", "primary_profile__first_name"
    )
    serializer_class = CustomerSerializer
    http_method_names = ["get", "post", "put", "head"]  # disable PATCH

    def get_queryset(self):
        if self.get_serializer_class() is CustomerListSerializer:
            first_name = self.request.query_params.get("first_name", "")
            last_name = self.request.query_params.get("last_name", "")
            phone_number = self.request.query_params.get("phone_number", "")
            email = self.request.query_params.get("email", "")
            hetu = self.request.query_params.get("hetu", "")
            date_of_birth_raw = self.request.query_params.get("date_of_birth", "")
            search_values_less_than_min_length = all(
                len(value) < self.SEARCH_VALUE_MIN_LENGTH
                for value in [
                    first_name,
                    last_name,
                    phone_number,
                    email,
                    hetu,
                    date_of_birth_raw,
                ]
            )
            if search_values_less_than_min_length:
                return Customer.objects.none()

            queryset = Customer.objects.all().order_by(
                "primary_profile__last_name",
                "primary_profile__first_name",
                "secondary_profile__last_name",
                "secondary_profile__first_name",
            )
            if first_name:
                queryset = queryset.filter(
                    Q(primary_profile__first_name__icontains=first_name)
                    | Q(secondary_profile__first_name__icontains=first_name)
                )
            if last_name:
                queryset = queryset.filter(
                    Q(primary_profile__last_name__icontains=last_name)
                    | Q(secondary_profile__last_name__icontains=last_name)
                )
            if phone_number:
                queryset = queryset.filter(
                    Q(primary_profile__phone_number__icontains=phone_number)
                    | Q(secondary_profile__phone_number__icontains=phone_number)
                )
            if email:
                queryset = queryset.filter(
                    Q(primary_profile__email__icontains=email)
                    | Q(secondary_profile__email__icontains=email)
                )
            if hetu:
                queryset = queryset.filter(
                    Q(primary_profile__national_identification_number=hetu)
                    | Q(secondary_profile__national_identification_number=hetu)
                )
            if date_of_birth_raw:
                date_of_birth = self._parse_finnish_date(date_of_birth_raw)
                if date_of_birth is None:
                    return Customer.objects.none()
                queryset = queryset.filter(
                    Q(primary_profile__date_of_birth=date_of_birth)
                    | Q(secondary_profile__date_of_birth=date_of_birth)
                )
            return queryset
        return super().get_queryset()

    @staticmethod
    def _parse_finnish_date(value):
        """
        Parse a date string in Finnish format (d.m.Y) into a date object.

                Parameters:
                        value (str): A date string in format d.m.Y, e.g. "3.9.1978"

                Returns:
                        date | None: Parsed date, or None if the format is invalid
        """
        try:
            return datetime.strptime(value, "%d.%m.%Y").date()
        except ValueError:
            return None

    def get_serializer_class(self):
        if self.action == "list":
            return CustomerListSerializer
        if self.action == "apartment_reservations":
            return CustomerApartmentReservationSerializer
        return super().get_serializer_class()

    def list(self, request, *args, **kwargs):
        queryset = self.filter_queryset(self.get_queryset())

        if self.get_serializer_class() is not CustomerListSerializer:
            serializer = self.get_serializer(queryset, many=True)
            return Response(serializer.data)

        customers = list(
            queryset.select_related("primary_profile", "secondary_profile")
        )
        grouped_ids_by_customer_id = _resolve_customer_groups(customers)
        all_grouped_customer_ids = {
            i for ids in grouped_ids_by_customer_id.values() for i in ids
        }

        group_customers_by_id = {
            customer.id: customer
            for customer in Customer.objects.select_related(
                "primary_profile", "secondary_profile"
            ).filter(id__in=all_grouped_customer_ids)
        }

        deduplicated_customers = []
        seen_canonical_ids = set()
        for customer in customers:
            grouped_ids = grouped_ids_by_customer_id[customer.id]
            canonical_id = min(grouped_ids)
            if canonical_id in seen_canonical_ids:
                continue

            group_customers = [
                group_customers_by_id[customer_id]
                for customer_id in sorted(grouped_ids)
                if customer_id in group_customers_by_id
            ]
            if not group_customers:
                continue

            canonical_customer = group_customers[0]
            latest_customer = group_customers[-1]
            seen_canonical_ids.add(canonical_id)
            deduplicated_customers.append(
                _merge_customer_list_row_from_latest(
                    canonical_customer=canonical_customer,
                    latest_customer=latest_customer,
                )
            )

        serializer = self.get_serializer(deduplicated_customers, many=True)
        return Response(serializer.data)

    @action(
        detail=True,
        methods=["get"],
        url_path="apartment_reservations",
        pagination_class=CustomerReservationsPagination,
    )
    def apartment_reservations(self, request, pk=None):
        """
        Return the customer's apartment reservations as a paginated list.

        Apartment metadata is loaded from the Drupal Search API in parallel for
        the distinct apartment UUIDs on the current page (with short-lived
        per-UUID caching). Pagination keeps work bounded regardless of how many
        reservations the customer has overall.

        Ordering (DB-side, stable across pages):
          1. non-canceled reservations first
          2. queue_position ascending, nulls last
          3. id ascending
        """
        customer = self.get_object()
        grouped_customer_ids = _resolve_customer_group_customer_ids(customer)
        queryset = (
            ApartmentReservation.objects.filter(customer_id__in=grouped_customer_ids)
            .annotate(
                _is_canceled=Case(
                    When(
                        state=ApartmentReservationState.CANCELED.value,
                        then=Value(1),
                    ),
                    default=Value(0),
                    output_field=IntegerField(),
                )
            )
            .order_by(
                "_is_canceled",
                F("queue_position").asc(nulls_last=True),
                "id",
            )
            .related_fields()
            .prefetch_related(
                Prefetch(
                    "state_change_events",
                    queryset=ApartmentReservationStateChangeEvent.objects.order_by(
                        "id"
                    ).select_related("user", "user__profile"),
                ),
                Prefetch(
                    "apartment_installments",
                    queryset=ApartmentInstallment.objects.order_by(
                        "id"
                    ).prefetch_related("payments"),
                ),
            )
        )

        paginator = CustomerReservationsPagination()
        page = paginator.paginate_queryset(queryset, request, view=self)
        page_list = list(page) if page is not None else []
        apartment_uuids = [r.apartment_uuid for r in page_list]
        apartment_map = get_apartments_for_uuids(
            apartment_uuids, include_project_fields=True
        )
        distinct_uuids = {str(u) for u in apartment_uuids}
        lottery_completed_apartment_uuids = set(
            LotteryEvent.objects.filter(apartment_uuid__in=distinct_uuids).values_list(
                "apartment_uuid", flat=True
            )
        )
        lottery_completed_apartment_uuids = {
            str(u) for u in lottery_completed_apartment_uuids
        }
        # One query for the page instead of one per row in the serializer.
        apartment_revaluations = defaultdict(list)
        for revaluation in (
            ApartmentRevaluation.objects.filter(
                apartment_reservation__apartment_uuid__in=distinct_uuids
            )
            .annotate(apartment_uuid=F("apartment_reservation__apartment_uuid"))
            .order_by("-end_date", "-id")
        ):
            apartment_revaluations[str(revaluation.apartment_uuid)].append(revaluation)
        serializer = CustomerApartmentReservationSerializer(
            page_list,
            many=True,
            context={
                **self.get_serializer_context(),
                "apartment_map": apartment_map,
                "apartment_revaluations": apartment_revaluations,
                "lottery_completed_apartment_uuids": lottery_completed_apartment_uuids,
            },
        )
        return paginator.get_paginated_response(serializer.data)


class CustomerCommentViewSet(
    mixins.ListModelMixin,
    mixins.CreateModelMixin,
    viewsets.GenericViewSet,
):
    serializer_class = CustomerCommentSerializer

    def get_queryset(self):
        customer_id = self.kwargs["customer_pk"]
        customer = get_object_or_404(Customer, pk=customer_id)
        grouped_customer_ids = _resolve_customer_group_customer_ids(customer)
        return CustomerComment.objects.filter(
            customer_id__in=grouped_customer_ids
        ).select_related("author_user", "customer")

    def perform_create(self, serializer):
        customer = get_object_or_404(Customer, pk=self.kwargs["customer_pk"])
        # Uncached: a stale group would attach the comment to the wrong customer.
        grouped_customer_ids = _resolve_customer_group_customer_ids(
            customer, use_cache=False
        )
        canonical_customer = Customer.objects.get(pk=min(grouped_customer_ids))
        user = self.request.user
        serializer.save(customer=canonical_customer, author_user=user)
