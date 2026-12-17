import pytest
from django.core.cache import cache

from users.tests.conftest import (  # noqa: F401
    api_client,
    sales_ui_salesperson_api_client,
    user_api_client,
)


@pytest.fixture(autouse=True)
def clear_django_cache():
    """
    Clear the Django cache before each test so cached customer groups never leak.
    """
    cache.clear()
