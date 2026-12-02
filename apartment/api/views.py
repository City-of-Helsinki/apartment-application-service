import itertools
import logging
from urllib.parse import quote

from dateutil import parser
from django.core.exceptions import ObjectDoesNotExist
from django.http import Http404, HttpResponse
from django.utils import timezone
from django.utils.text import format_lazy
from django.utils.translation import gettext_lazy as _
from rest_framework import serializers
from rest_framework.exceptions import NotFound, ValidationError
from rest_framework.generics import RetrieveUpdateAPIView
from rest_framework.pagination import PageNumberPagination
from rest_framework.response import Response
from rest_framework.views import APIView

from apartment.api.serializers import (
    ApartmentDocumentSerializer,
    ProjectDocumentDetailSerializer,
    ProjectDocumentListSerializer,
)
from apartment.elastic.queries import (
    get_apartment_uuids,
    get_apartments,
    get_project,
    get_project_apartment_sale_state_counts,
    get_projects,
)
from apartment.models import ProjectExtraData
from application_form.api.sales.serializers import (
    ProjectExtraDataSerializer,
    SalesApartmentReservationSerializer,
)
from application_form.api.serializers import (
    QueuePreviewInputSerializer,
    QueuePreviewReservationSerializer,
)
from application_form.enums import ApartmentReservationState
from application_form.models import (
    ApartmentReservation,
    ApartmentReservationStateChangeEvent,
    LotteryEvent,
)
from application_form.services.export import (
    ApplicantExportService,
    ApplicantMailingListExportService,
    ProjectLotteryResultExportService,
    UnsoldApartmentsExportService,
    XlsxSalesReportExportService,
)
from application_form.services.queue import preview_queue_change
from users.enums import UserKeyValueKeys
from users.models import UserKeyValue

_logger = logging.getLogger(__name__)


class ProjectListPagination(PageNumberPagination):
    page_size = 10
    page_size_query_param = "page_size"
    max_page_size = 50


class ProjectListQueryParamsSerializer(serializers.Serializer):
    include_archived = serializers.BooleanField(required=False, default=False)
    archived_only = serializers.BooleanField(required=False, default=False)


class ApartmentAPIView(APIView):
    http_method_names = ["get"]

    def get(self, request):
        project_uuid = request.GET.get("project_uuid", None)
        apartments = get_apartments(project_uuid)
        serializer = ApartmentDocumentSerializer(apartments, many=True)
        return Response(serializer.data)


class ApartmentReservationsAPIView(APIView):
    http_method_names = ["get"]

    def get(self, request, apartment_uuid):
        serializer = SalesApartmentReservationSerializer(
            ApartmentReservation.objects.related_fields()
            .filter(apartment_uuid=apartment_uuid)
            .order_by("list_position"),
            many=True,
        )
        return Response(serializer.data)


class ApartmentQueuePreviewAPIView(APIView):
    http_method_names = ["post"]

    def post(self, request, apartment_uuid):
        serializer = QueuePreviewInputSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)

        reservations = preview_queue_change(
            apartment_uuid=apartment_uuid,
            reservation_id=serializer.validated_data.get("reservation_id"),
            customer_id=serializer.validated_data.get("customer_id"),
            queue_position=serializer.validated_data.get("queue_position"),
            submitted_late=serializer.validated_data.get("submitted_late"),
            state=serializer.validated_data.get("state"),
        )
        return Response(QueuePreviewReservationSerializer(reservations, many=True).data)


class ProjectAPIView(APIView):
    http_method_names = ["get"]
    pagination_class = ProjectListPagination

    @staticmethod
    def _sort_projects_for_list(project_data):
        """Return projects ordered with published entries first."""
        return sorted(
            project_data,
            key=lambda project: not bool(getattr(project, "project_published", False)),
        )

    def get(self, request, project_uuid=None):
        try:
            if project_uuid is not None:
                project_data = get_project(project_uuid)
                return self._get_single(project_data)

            serializer = ProjectListQueryParamsSerializer(data=request.query_params)
            serializer.is_valid(raise_exception=True)
            project_filters = {}
            if serializer.validated_data["archived_only"]:
                project_filters["archived_only"] = True
            elif serializer.validated_data["include_archived"]:
                project_filters["include_archived"] = True
            else:
                project_filters["project_archived"] = False
            project_data = self._sort_projects_for_list(get_projects(**project_filters))
            return self._get_list(request, project_data)
        except ObjectDoesNotExist:
            raise NotFound()

    def _get_list(self, request, project_data):
        paginator = self.pagination_class()
        page = paginator.paginate_queryset(project_data, request, view=self)
        page_uuids = [str(project.project_uuid) for project in page]
        apartment_sale_state_counts = get_project_apartment_sale_state_counts(
            page_uuids
        )
        serializer = ProjectDocumentListSerializer(
            page,
            many=True,
            context={
                "apartment_sale_state_counts": apartment_sale_state_counts,
            },
        )
        return paginator.get_paginated_response(serializer.data)

    def _get_single(self, project_data):
        project_uuids = [str(project_data.project_uuid)]
        apartment_sale_state_counts = get_project_apartment_sale_state_counts(
            project_uuids
        )
        serializer = ProjectDocumentDetailSerializer(
            project_data,
            many=False,
            context={
                "apartment_sale_state_counts": apartment_sale_state_counts,
            },
        )
        return Response(serializer.data)


class ProjectExportApplicantsAPIView(APIView):
    http_method_names = ["get"]

    def get(self, request, project_uuid):
        try:
            apartment_uuids = get_apartment_uuids(project_uuid)
            project = get_project(project_uuid)
        except ObjectDoesNotExist:
            raise NotFound()
        reservations = ApartmentReservation.objects.filter(
            apartment_uuid__in=apartment_uuids
        )
        export_services = ApplicantExportService(reservations)
        csv_file = export_services.get_csv_string()
        project_address = project.project_street_address

        file_name = quote(
            format_lazy(
                _("[Project {title}] Applicants information"),
                title=project_address,
            ).replace(" ", "_")
        )
        response = HttpResponse(csv_file, content_type="text/csv; charset=utf-8-sig")
        response["Content-Disposition"] = "attachment; filename={file_name}.csv".format(
            file_name=file_name
        )
        return response


class ProjectExportApplicantsMailingListAPIView(APIView):
    export_first_in_queue = "first_in_queue"

    allowed_apartment_export_types = [
        ApartmentReservationState.RESERVED.value,  # export all reservers
        ApartmentReservationState.SOLD.value,  # export all who have bought
        export_first_in_queue,  # export reservers who are first in queue
    ]

    http_method_names = ["get"]

    def get(self, request, project_uuid, export_type):
        try:
            apartment_uuids = get_apartment_uuids(project_uuid)
            project = get_project(project_uuid)
        except ObjectDoesNotExist:
            raise NotFound()

        reservations = ApartmentReservation.objects.filter(
            apartment_uuid__in=apartment_uuids,
        )

        list_type = request.query_params.get(
            "list_type", ApplicantMailingListExportService.list_type_full
        )

        try:
            export_services = ApplicantMailingListExportService(
                reservations,
                export_type,
                list_type=list_type,
            )
        except ValueError as error:
            raise ValidationError(str(error)) from error

        csv_file = export_services.get_csv_string()
        file_name = quote(
            format_lazy(
                _("[Project {title}] Applicants information"),
                title=project.project_street_address,
            ).replace(" ", "_")
        )
        response = HttpResponse(csv_file, content_type="text/csv; charset=utf-8-sig")
        response["Content-Disposition"] = "attachment; filename={file_name}.csv".format(
            file_name=file_name
        )
        response["X-Mailing-List-Type"] = export_services.list_type
        return response


class ProjectExportLotteryResultsAPIView(APIView):
    http_method_names = ["get"]

    def get(self, request, project_uuid):
        try:
            apartment_uuids = get_apartment_uuids(project_uuid)
            project = get_project(project_uuid)
        except ObjectDoesNotExist:
            raise NotFound()
        if LotteryEvent.objects.filter(apartment_uuid__in=apartment_uuids).count() == 0:
            raise ValidationError("Project lottery has not happened yet")
        export_services = ProjectLotteryResultExportService(project)
        csv_file = export_services.get_csv_string()
        file_name = quote(
            format_lazy(
                _("[Project {title}] Lottery result"),
                title=project.project_street_address,
            ).replace(" ", "_")
        )
        response = HttpResponse(csv_file, content_type="text/csv; charset=utf-8-sig")
        response["Content-Disposition"] = "attachment; filename={file_name}.csv".format(
            file_name=file_name
        )
        return response


class ProjectExportUnsoldApartmentsAPIView(APIView):
    http_method_names = ["get"]

    def get(self, request, project_uuid):
        """Export unsold apartments of a project as CSV."""
        try:
            project = get_project(project_uuid)
            apartments = get_apartments(project_uuid, include_project_fields=True)
            export_service = UnsoldApartmentsExportService(project, apartments)
        except ObjectDoesNotExist:
            raise NotFound()
        except ValueError as error:
            raise ValidationError(str(error)) from error
        except Exception as error:
            _logger.exception(
                "Unexpected error during unsold apartments export for project %s",
                project_uuid,
            )
            raise error

        file_date = timezone.localdate().isoformat()
        file_name = f"myymattomat_asunnot_{project_uuid}_{file_date}.csv"
        response = HttpResponse(
            export_service.get_csv_bytes(),
            content_type="text/csv; charset=utf-8",
        )
        response["Content-Disposition"] = f"attachment; filename={file_name}"
        return response


class SaleReportSelectedProjectsAPIView(APIView):
    http_method_names = ["get"]

    def get(self, request):
        # get included projects
        included_project_uuids = UserKeyValue.objects.user_key_values(
            user=request.user,
            key=UserKeyValueKeys.INCLUDE_SALES_REPORT_PROJECT_UUID.value,
        ).values_list("value", flat=True)

        # filter projects
        project_data = [
            project
            for project in get_projects()
            if project.project_uuid in included_project_uuids
        ]

        apartment_sale_state_counts = get_project_apartment_sale_state_counts(
            [str(project.project_uuid) for project in project_data]
        )
        serializer = ProjectDocumentListSerializer(
            project_data,
            many=True,
            context={
                "apartment_sale_state_counts": apartment_sale_state_counts,
            },
        )
        return Response(serializer.data)


class SaleReportAPIView(APIView):
    http_method_names = ["get"]

    def get(self, request):
        start_date = request.query_params.get("start_date")
        end_date = request.query_params.get("end_date")
        project_uuids = request.query_params.get("project_uuids")

        if start_date is None or end_date is None:
            raise ValidationError("Missing start date or end date")
        try:
            start_date_obj = parser.isoparse(start_date)
            end_date_obj = parser.isoparse(end_date)
        except ValueError:
            raise ValidationError(
                "Invalid datetime format, "
                "the correct format is - `YYYY-MM-DD` or `YYYYMMDD`"
            )

        if start_date_obj > end_date_obj:
            raise ValidationError("Start date cannot be greater than end date")
        tz = timezone.get_default_timezone()
        if not start_date_obj.tzinfo:
            start_date_obj = start_date_obj.replace(tzinfo=tz)
        if not end_date_obj.tzinfo:
            end_date_obj = end_date_obj.replace(tzinfo=tz)

        state_events = ApartmentReservationStateChangeEvent.objects.filter(
            timestamp__date__range=[
                start_date_obj,
                end_date_obj,
            ],
            state__in=[
                ApartmentReservationState.SOLD,
                ApartmentReservationState.CANCELED,
            ],
        )

        if project_uuids:
            project_uuids = set(project_uuids.split(","))

            # not the most efficient way, but good enough for the low user counts
            # use itertools to flatten the list of lists to a single one
            apartment_uuids = itertools.chain.from_iterable(
                get_apartment_uuids(uuid) for uuid in project_uuids
            )
            state_events = state_events.filter(
                reservation__apartment_uuid__in=apartment_uuids
            )

            # update list of sales report project uuids
            key_values = [
                UserKeyValue(
                    user=request.user,
                    key=UserKeyValueKeys.INCLUDE_SALES_REPORT_PROJECT_UUID.value,
                    value=project_uuid,
                )
                for project_uuid in project_uuids
            ]

            # use ignore_conflicts to "filter out" duplicate project_uuids when creating
            UserKeyValue.objects.bulk_create(key_values, ignore_conflicts=True)

            to_delete = set(p.project_uuid for p in get_projects()).difference(
                project_uuids
            )

            # delete project uuids that werent selected
            UserKeyValue.objects.user_key_values(
                user=request.user,
                key=UserKeyValueKeys.INCLUDE_SALES_REPORT_PROJECT_UUID.value,
            ).filter(value__in=to_delete).delete()

        _logger.info(
            "User %s creating salesreport with params %s. Found %s state events",
            request.user,
            request.query_params,
            state_events.count(),
        )

        export_services = XlsxSalesReportExportService(state_events, project_uuids)
        xlsx_file = export_services.write_xlsx_file()
        file_name = format_lazy(
            _("Sale report {start_date} - {end_date}"),
            start_date=start_date,
            end_date=end_date,
        ).replace(" ", "_")

        response_content = xlsx_file.read()
        response = HttpResponse(
            response_content,
            content_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",  # noqa:E501
        )
        response["Content-Disposition"] = (
            "attachment; filename={file_name}.xlsx".format(file_name=file_name)
        )

        return response


class ProjectExtraDataAPIView(RetrieveUpdateAPIView):
    queryset = ProjectExtraData.objects.all()
    serializer_class = ProjectExtraDataSerializer
    lookup_field = "project_uuid"

    def get_object(self):
        try:
            get_project(self.kwargs["project_uuid"])
        except ObjectDoesNotExist as e:
            raise NotFound(e)
        try:
            return super().get_object()
        except Http404:
            # When the ProjectExtraData instance does not exist already, this works for
            # both retrieve and update:
            #   * when retrieving, we want to return the object same kind of object with
            #     fields empty rather than 404
            #   * when updating, we want to create the ProjectExtraData instance if it
            #     doesn't exist already.
            return ProjectExtraData(project_uuid=self.kwargs["project_uuid"])
