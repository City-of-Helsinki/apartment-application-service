"""
Customer group cache invalidation on cache outages and bulk writes.
"""

import logging
from unittest.mock import patch

import pytest
from django.core.cache import cache
from django.db import transaction

from customer.api.sales.views import (
    _GROUP_CACHE_VERSION_KEY,
    _resolve_customer_group_customer_ids,
)
from customer.models import Customer, CustomerComment
from customer.tests.factories import CustomerFactory
from users.models import Profile
from users.tests.factories import ProfileFactory

VIEWS_LOGGER = "customer.api.sales.views"
SHARED_HETU = "311299A1234"
OTHER_HETU = "010101A111A"
INITIAL_VERSION = 1


def _create_solo_customer(hetu: str) -> Customer:
    """
    Create a customer with only a primary profile carrying the given hetu.

            Parameters:
                    hetu (str): National identification number of the profile

            Returns:
                    customer (Customer): Saved customer without secondary profile
    """
    return CustomerFactory(
        primary_profile=ProfileFactory(national_identification_number=hetu),
        secondary_profile=None,
    )


def _set_known_version() -> None:
    """
    Store a fixed group cache version so a later bump can be detected.
    """
    cache.set(_GROUP_CACHE_VERSION_KEY, INITIAL_VERSION, None)


def _version_changed() -> bool:
    """
    Return whether the group cache version differs from INITIAL_VERSION.

            Returns:
                    changed (bool): True when the version was bumped
    """
    return cache.get(_GROUP_CACHE_VERSION_KEY) != INITIAL_VERSION


def _broken_cache_set():
    """
    Patch the views module cache set() so every call raises ConnectionError.

            Returns:
                    patcher (unittest.mock._patch): Patch context manager
    """
    return patch(
        "customer.api.sales.views.django_cache.set",
        side_effect=ConnectionError("cache down"),
    )


def _has_views_warning(caplog) -> bool:
    """
    Return whether the views logger emitted a WARNING or higher record.

            Parameters:
                    caplog (pytest.LogCaptureFixture): Captured log records

            Returns:
                    logged (bool): True when such a record exists
    """
    return any(
        record.name == VIEWS_LOGGER and record.levelno >= logging.WARNING
        for record in caplog.records
    )


# Cache outage must not break writes


@pytest.mark.django_db
def test_profile_save_with_working_cache_bumps_version():
    """
    Profile save bumps the group cache version when the cache works.

    - Version is set to a known value.
    - A profile is saved.
    - Stored version differs from the known value.
    """
    profile = ProfileFactory()
    _set_known_version()

    profile.first_name = "Changed"
    profile.save()

    assert _version_changed()


@pytest.mark.django_db
def test_profile_save_survives_cache_outage(caplog):
    """
    Profile save succeeds and logs when the cache raises.

    - Cache set() raises ConnectionError.
    - Profile save does not raise and the change persists.
    - A WARNING or higher record is logged by the views logger.
    """
    profile = ProfileFactory()

    with caplog.at_level(logging.WARNING, logger=VIEWS_LOGGER), _broken_cache_set():
        profile.first_name = "Persisted"
        profile.save()

    assert Profile.objects.filter(pk=profile.pk, first_name="Persisted").exists()
    assert _has_views_warning(caplog)


@pytest.mark.django_db
def test_customer_save_survives_cache_outage(caplog):
    """
    Customer save succeeds and logs when the cache raises.

    - Cache set() raises ConnectionError.
    - Customer save does not raise and the change persists.
    - A WARNING or higher record is logged by the views logger.
    """
    customer = CustomerFactory()

    with caplog.at_level(logging.WARNING, logger=VIEWS_LOGGER), _broken_cache_set():
        customer.additional_information = "persisted"
        customer.save()

    assert Customer.objects.filter(
        pk=customer.pk, additional_information="persisted"
    ).exists()
    assert _has_views_warning(caplog)


@pytest.mark.django_db
def test_customer_delete_survives_cache_outage(caplog):
    """
    Customer delete succeeds and logs when the cache raises.

    - Cache set() raises ConnectionError.
    - Customer delete does not raise and the row is gone.
    - A WARNING or higher record is logged by the views logger.
    """
    customer = CustomerFactory()
    customer_id = customer.pk

    with caplog.at_level(logging.WARNING, logger=VIEWS_LOGGER), _broken_cache_set():
        customer.delete()

    assert not Customer.objects.filter(pk=customer_id).exists()
    assert _has_views_warning(caplog)


@pytest.mark.django_db
def test_save_in_atomic_survives_cache_outage_on_commit(
    caplog, django_capture_on_commit_callbacks
):
    """
    Save inside a transaction succeeds when the on-commit bump also fails.

    - Cache set() raises ConnectionError for the immediate and on-commit bump.
    - Profile save in transaction.atomic() with executed on-commit callbacks
      does not raise and the change persists.
    - A WARNING or higher record is logged by the views logger.
    """
    profile = ProfileFactory()

    with caplog.at_level(logging.WARNING, logger=VIEWS_LOGGER), _broken_cache_set():
        with django_capture_on_commit_callbacks(execute=True):
            with transaction.atomic():
                profile.first_name = "Committed"
                profile.save()

    assert Profile.objects.filter(pk=profile.pk, first_name="Committed").exists()
    assert _has_views_warning(caplog)


# Bulk writes must invalidate the cache


@pytest.mark.django_db
def test_customer_queryset_update_splits_cached_group():
    """
    Customer QuerySet.update() makes a cached safe-solo group split visible.

    - Safe-solo group A,B is resolved and cached.
    - A gets a secondary profile with another hetu via QuerySet.update().
    - B resolves to [B] instead of the stale cached group.
    """
    customer_a = _create_solo_customer(SHARED_HETU)
    customer_b = _create_solo_customer(SHARED_HETU)
    new_profile = ProfileFactory(national_identification_number=OTHER_HETU)
    assert _resolve_customer_group_customer_ids(customer_b) == sorted(
        [customer_a.id, customer_b.id]
    )

    Customer.objects.filter(pk=customer_a.pk).update(secondary_profile=new_profile)

    assert _resolve_customer_group_customer_ids(customer_b) == [customer_b.id]


@pytest.mark.django_db
def test_profile_queryset_update_splits_cached_group():
    """
    Profile QuerySet.update() of the encrypted hetu splits a cached group.

    - Safe-solo group A,B is resolved and cached.
    - A's primary profile hetu is changed via QuerySet.update().
    - The updated hetu decrypts to the new value.
    - B resolves to [B] instead of the stale cached group.
    """
    customer_a = _create_solo_customer(SHARED_HETU)
    customer_b = _create_solo_customer(SHARED_HETU)
    assert _resolve_customer_group_customer_ids(customer_b) == sorted(
        [customer_a.id, customer_b.id]
    )

    Profile.objects.filter(pk=customer_a.primary_profile.pk).update(
        national_identification_number=OTHER_HETU
    )

    updated = Profile.objects.get(pk=customer_a.primary_profile.pk)
    assert updated.national_identification_number == OTHER_HETU
    assert _resolve_customer_group_customer_ids(customer_b) == [customer_b.id]


@pytest.mark.django_db
def test_customer_queryset_update_bumps_version():
    """
    Customer QuerySet.update() bumps the group cache version.

    - Version is set to a known value.
    - Customer.objects.filter().update() runs.
    - Stored version differs from the known value.
    """
    customer = CustomerFactory()
    _set_known_version()

    Customer.objects.filter(pk=customer.pk).update(additional_information="bulk")

    assert _version_changed()


@pytest.mark.django_db
def test_profile_queryset_update_bumps_version():
    """
    Profile QuerySet.update() bumps the group cache version.

    - Version is set to a known value.
    - Profile.objects.filter().update() runs.
    - Stored version differs from the known value.
    """
    profile = ProfileFactory()
    _set_known_version()

    Profile.objects.filter(pk=profile.pk).update(first_name="Bulk")

    assert _version_changed()


@pytest.mark.django_db
def test_customer_bulk_create_bumps_version():
    """
    Customer bulk_create() bumps the group cache version.

    - Version is set to a known value after the profile exists.
    - Customer.objects.bulk_create() inserts one customer.
    - Stored version differs from the known value.
    """
    profile = ProfileFactory()
    _set_known_version()

    Customer.objects.bulk_create(
        [CustomerFactory.build(primary_profile=profile, secondary_profile=None)]
    )

    assert _version_changed()


@pytest.mark.django_db
def test_profile_bulk_update_bumps_version():
    """
    Profile bulk_update() bumps the group cache version.

    - Version is set to a known value.
    - Profile.objects.bulk_update() changes first_name.
    - Stored version differs from the known value.
    """
    profile = ProfileFactory()
    _set_known_version()

    profile.first_name = "Bulk"
    Profile.objects.bulk_update([profile], ["first_name"])

    assert _version_changed()


@pytest.mark.django_db
def test_bulk_write_signal_sent_once_for_profile_update():
    """
    bulk_write is sent once with sender=Profile after QuerySet.update().

    - A receiver is connected to bulk_write.
    - Profile.objects.filter().update() runs.
    - Receiver is called exactly once with sender Profile.
    """
    from apartment_application_service.models import bulk_write

    profile = ProfileFactory()
    senders = []

    def receiver(sender, **kwargs):
        """
        Record the sender of each bulk_write signal.
        """
        senders.append(sender)

    bulk_write.connect(receiver, weak=False)
    try:
        Profile.objects.filter(pk=profile.pk).update(first_name="Signal")
    finally:
        bulk_write.disconnect(receiver)

    assert senders == [Profile]


@pytest.mark.django_db
def test_model_querysets_use_bulk_write_signal_queryset():
    """
    Customer and Profile managers return BulkWriteSignalQuerySet.

    - Customer.objects.all() is a BulkWriteSignalQuerySet.
    - Profile.objects.all() is a BulkWriteSignalQuerySet.
    """
    from apartment_application_service.models import BulkWriteSignalQuerySet

    assert isinstance(Customer.objects.all(), BulkWriteSignalQuerySet)
    assert isinstance(Profile.objects.all(), BulkWriteSignalQuerySet)


@pytest.mark.django_db
def test_profile_save_does_not_send_bulk_write():
    """
    Model.save() does not send bulk_write.

    - A receiver is connected to bulk_write.
    - An existing profile is saved.
    - Receiver is never called.
    """
    from apartment_application_service.models import bulk_write

    profile = ProfileFactory()
    senders = []

    def receiver(sender, **kwargs):
        """
        Record the sender of each bulk_write signal.
        """
        senders.append(sender)

    bulk_write.connect(receiver, weak=False)
    try:
        profile.first_name = "Saved"
        profile.save()
    finally:
        bulk_write.disconnect(receiver)

    assert senders == []


@pytest.mark.django_db
def test_unrelated_model_update_keeps_version():
    """
    QuerySet.update() on an unrelated model leaves the version unchanged.

    - A customer comment exists.
    - Version is set to a known value.
    - CustomerComment.objects.filter().update() runs.
    - Stored version still equals the known value.
    """
    comment = CustomerComment.objects.create(
        customer=CustomerFactory(), content="original"
    )
    _set_known_version()

    CustomerComment.objects.filter(pk=comment.pk).update(content="x")

    assert cache.get(_GROUP_CACHE_VERSION_KEY) == INITIAL_VERSION


@pytest.mark.django_db
def test_customer_queryset_update_survives_cache_outage(caplog):
    """
    Customer QuerySet.update() succeeds and logs when the cache raises.

    - Cache set() raises ConnectionError.
    - Customer.objects.filter().update() does not raise and persists.
    - A WARNING or higher record is logged by the views logger.
    """
    customer = CustomerFactory()

    with caplog.at_level(logging.WARNING, logger=VIEWS_LOGGER), _broken_cache_set():
        Customer.objects.filter(pk=customer.pk).update(
            additional_information="persisted"
        )

    assert Customer.objects.filter(
        pk=customer.pk, additional_information="persisted"
    ).exists()
    assert _has_views_warning(caplog)
