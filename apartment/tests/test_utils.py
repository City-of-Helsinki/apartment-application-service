import pytest

from apartment.elastic import queries
from apartment.elastic.documents import ApartmentDocument
from apartment.enums import ApartmentState
from apartment.tests.factories import add_to_store, ApartmentDocumentFactory
from apartment.tests.utils import TestDrupalSearchClient
from apartment.utils import get_apartment_state_from_apartment_uuid
from application_form.enums import ApartmentReservationState
from application_form.tests.factories import ApartmentReservationFactory


class TestQueries:
    def test_to_results(self):
        """Tests apartment.elastic.queries._to_results with source dicts."""
        add_to_store(ApartmentDocumentFactory.create_batch(2))
        client = TestDrupalSearchClient()
        hits = client.get("apartments", params={"limit": 2, "offset": 0})["hits"][
            "hits"
        ]
        sources = [h.get("_source", {}) for h in hits]
        results = queries._to_results(sources, include_project_fields=True)

        assert all(
            isinstance(result, ApartmentDocument) for result in results
        ), "Should return ApartmentDocument objects"


def test_test_drupal_search_client_archived_only_filters_projects():
    """
    Verify archived_only filtering in the test Drupal client.

    - archived_only=True returns only archived projects.
    - active projects are excluded from the result.
    """
    archived = ApartmentDocumentFactory(project_archived=True)
    active = ApartmentDocumentFactory(project_archived=False)
    add_to_store([archived, active])

    client = TestDrupalSearchClient()
    hits = client.get("projects", params={"archived_only": True})["hits"]["hits"]
    project_uuids = {str(hit["_source"]["project_uuid"]) for hit in hits}

    assert str(archived.project_uuid) in project_uuids
    assert str(active.project_uuid) not in project_uuids
