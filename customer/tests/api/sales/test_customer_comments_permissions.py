"""
Access control tests for the sales customer comments endpoint.

Sales endpoints authenticate with an OIDC token or a Django session. Any user
authenticated that way but lacking the Django salesperson role must not read
or write internal sales comments of any customer.
"""

import pytest
from django.urls import reverse
from rest_framework import status

from customer.models import CustomerComment
from customer.tests.factories import CustomerFactory
from users.tests.conftest import drupal_salesperson_api_client  # noqa: F401

NON_SALESPERSON_CLIENTS = ["user_api_client", "drupal_salesperson_api_client"]


@pytest.fixture
def victim_customer_with_comment():
    """Return a customer and an internal sales comment attached to them."""
    customer = CustomerFactory()
    comment = CustomerComment.objects.create(
        customer=customer, content="internal sales note"
    )
    return customer, comment


@pytest.mark.django_db
@pytest.mark.parametrize("client_fixture", NON_SALESPERSON_CLIENTS)
def test_non_salesperson_cannot_list_customer_comments(
    request, client_fixture, victim_customer_with_comment
):
    """An authenticated user without the salesperson role cannot list comments."""
    client = request.getfixturevalue(client_fixture)
    customer, _comment = victim_customer_with_comment

    response = client.get(
        reverse("customer:customer-comments", kwargs={"customer_pk": customer.pk}),
        format="json",
    )

    assert response.status_code == status.HTTP_403_FORBIDDEN, response.data


@pytest.mark.django_db
@pytest.mark.parametrize("client_fixture", NON_SALESPERSON_CLIENTS)
def test_non_salesperson_cannot_create_customer_comment(
    request, client_fixture, victim_customer_with_comment
):
    """An authenticated user without the salesperson role cannot add comments."""
    client = request.getfixturevalue(client_fixture)
    customer, _comment = victim_customer_with_comment

    response = client.post(
        reverse("customer:customer-comments", kwargs={"customer_pk": customer.pk}),
        data={"content": "injected by non-salesperson"},
        format="json",
    )

    assert response.status_code == status.HTTP_403_FORBIDDEN, response.data
    assert not CustomerComment.objects.filter(
        content="injected by non-salesperson"
    ).exists()


@pytest.mark.django_db
def test_salesperson_can_still_list_customer_comments(
    sales_ui_salesperson_api_client, victim_customer_with_comment
):
    """A Django salesperson keeps access to customer comments."""
    customer, comment = victim_customer_with_comment

    response = sales_ui_salesperson_api_client.get(
        reverse("customer:customer-comments", kwargs={"customer_pk": customer.pk}),
        format="json",
    )

    assert response.status_code == status.HTTP_200_OK
    assert [item["id"] for item in response.data] == [comment.id]
