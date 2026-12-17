import pytest

from apartment.tests.factories import clear_apartment_store


def pytest_addoption(parser):
    parser.addoption(
        "--integration-tests",
        action="store_true",
        default=False,
        help="Run integration tests (skipped by default)",
    )
    parser.addoption(
        "--benchmark",
        action="store_true",
        default=False,
        help="Run benchmark tests (skipped by default)",
    )


def pytest_configure(config):
    config.addinivalue_line(
        "markers",
        "integration: mark test as integration test (use --integration-tests)",
    )
    config.addinivalue_line(
        "markers",
        "benchmark: mark test as benchmark (use --benchmark)",
    )


def pytest_collection_modifyitems(config, items):
    """Skip integration and benchmark tests unless their option is given."""
    for marker, option in (
        ("integration", "--integration-tests"),
        ("benchmark", "--benchmark"),
    ):
        if config.getoption(option, default=False):
            continue
        skip = pytest.mark.skip(reason=f"needs {option} to run")
        for item in items:
            if marker in item.keywords:
                item.add_marker(skip)


integration_test = pytest.mark.integration


@pytest.fixture(autouse=True, scope="session")
def disable_sentry():
    """
    Replace the Sentry client with one without a DSN so tests send no events.

    The dev container sets SENTRY_DSN, so settings.py initializes a live client.
    An empty string is required: dsn=None falls back to the SENTRY_DSN env var.
    """
    import sentry_sdk

    sentry_sdk.init(dsn="")


@pytest.fixture(autouse=True)
def clear_store_between_tests():
    clear_apartment_store()
    yield
    clear_apartment_store()


@pytest.fixture(autouse=True)
def mock_search_api(request, monkeypatch):
    if request.node.get_closest_marker("integration"):
        return
    from apartment.elastic import queries, rest_client
    from apartment.tests.utils import TestDrupalSearchClient

    monkeypatch.setattr(
        rest_client, "DrupalSearchClient", TestDrupalSearchClient, raising=True
    )
    monkeypatch.setattr(
        queries, "DrupalSearchClient", TestDrupalSearchClient, raising=True
    )
    queries._client = None
