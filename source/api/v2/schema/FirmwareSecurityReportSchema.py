# -*- coding: utf-8 -*-
# This file is part of FirmwareDroid - https://github.com/FirmwareDroid/FirmwareDroid/blob/main/LICENSE.md
# See the file 'LICENSE' for copying permission.
import django_rq
import graphene
from graphene.relay import Node
from graphene_mongo import MongoengineObjectType
from graphql_jwt.decorators import superuser_required

from api.v2.schema.RqJobsSchema import ONE_DAY_TIMEOUT
from api.v2.types.GenericFilter import generate_filter, get_filtered_queryset
from api.v2.validators.validation import (
    sanitize_and_validate,
    validate_object_id_list,
    validate_queue_name,
)
from firmware_security.pipeline import ANALYZER_REGISTRY, start_firmware_security_scan
from model.FirmwareSecurityReport import FirmwareSecurityFinding, FirmwareSecurityReport
from webserver.settings import RQ_QUEUES

ModelFilter = generate_filter(FirmwareSecurityReport)


class FirmwareSecurityFindingType(MongoengineObjectType):
    class Meta:
        model = FirmwareSecurityFinding


class FirmwareSecurityReportType(MongoengineObjectType):
    pk = graphene.String(source="pk")
    summary = graphene.JSONString()

    class Meta:
        model = FirmwareSecurityReport
        interfaces = (Node,)


class FirmwareSecurityReportQuery(graphene.ObjectType):
    firmware_security_report_list = graphene.List(
        FirmwareSecurityReportType,
        object_id_list=graphene.List(graphene.String),
        field_filter=graphene.Argument(ModelFilter),
        name="firmware_security_report_list",
    )
    firmware_security_analyzer_names = graphene.List(
        graphene.String,
        name="firmware_security_analyzer_names",
    )

    @superuser_required
    def resolve_firmware_security_report_list(
        self, info, object_id_list=None, field_filter=None
    ):
        return get_filtered_queryset(
            FirmwareSecurityReport, object_id_list, field_filter, no_dereference=True
        )

    @superuser_required
    def resolve_firmware_security_analyzer_names(self, info):
        return list(ANALYZER_REGISTRY.keys())


class CreateFirmwareSecurityScanJob(graphene.Mutation):
    """Enqueues a background job to run firmware-level security posture analyzers."""

    job_id = graphene.String()

    class Arguments:
        firmware_id_list = graphene.List(graphene.NonNull(graphene.String), required=True)
        analyzer_names = graphene.List(graphene.NonNull(graphene.String), required=False)
        queue_name = graphene.String(required=True, default_value=list(RQ_QUEUES.keys())[1])

    @classmethod
    @superuser_required
    @sanitize_and_validate(
        validators={
            "firmware_id_list": validate_object_id_list,
            "queue_name": validate_queue_name,
        },
        sanitizers={},
    )
    def mutate(cls, root, info, firmware_id_list, queue_name, analyzer_names=None):
        if analyzer_names:
            invalid = [a for a in analyzer_names if a not in ANALYZER_REGISTRY]
            if invalid:
                raise ValueError(
                    f"Invalid firmware security analyzer(s): {invalid}. "
                    f"Valid options: {list(ANALYZER_REGISTRY.keys())}"
                )
        queue = django_rq.get_queue(queue_name)
        job = queue.enqueue(
            start_firmware_security_scan,
            firmware_id_list,
            analyzer_names,
            job_timeout=ONE_DAY_TIMEOUT,
        )
        return cls(job_id=job.id)


class FirmwareSecurityReportMutation(graphene.ObjectType):
    create_firmware_security_scan_job = CreateFirmwareSecurityScanJob.Field()
