# -*- coding: utf-8 -*-
# This file is part of FirmwareDroid - https://github.com/FirmwareDroid/FirmwareDroid/blob/main/LICENSE.md
# See the file 'LICENSE' for copying permission.
import datetime
from mongoengine import (
    CASCADE,
    DateTimeField,
    DictField,
    Document,
    EmbeddedDocument,
    EmbeddedDocumentListField,
    LazyReferenceField,
    StringField,
)


SEVERITY_LEVELS = ("critical", "high", "medium", "low", "info")


class FirmwareSecurityFinding(EmbeddedDocument):
    """Represents a single OS- or firmware-level security finding."""

    finding_id = StringField(required=True, max_length=256)
    title = StringField(required=True, max_length=512)
    description = StringField(required=True, max_length=4096)
    severity = StringField(required=True, choices=SEVERITY_LEVELS, default="info")
    category = StringField(required=True, max_length=128, default="m8-security-misconfiguration")
    cwe = StringField(required=False, max_length=64)
    partition_name = StringField(required=False, max_length=128)
    file_path = StringField(required=False, max_length=2048)
    snippet = StringField(required=False, max_length=2048)
    remediation = StringField(required=False, max_length=2048)
    metadata = DictField(required=False, default=dict)


class FirmwareSecurityReport(Document):
    """
    Stores the output of a single firmware-level security analyzer run for an
    ``AndroidFirmware`` sample. Mirrors ``ApkScannerReport`` at the OS/firmware layer.
    """

    meta = {
        "allow_inheritance": True,
        "indexes": [
            "firmware_id_reference",
            "analyzer_name",
            ("firmware_id_reference", "analyzer_name"),
        ],
    }

    firmware_id_reference = LazyReferenceField(
        "AndroidFirmware", reverse_delete_rule=CASCADE, required=True
    )
    analyzer_name = StringField(required=True, max_length=128)
    analyzer_version = StringField(required=True, max_length=64, default="1.0.0")
    report_date = DateTimeField(required=True, default=datetime.datetime.now)
    scan_status = StringField(required=True, default="completed", max_length=64)
    error_message = StringField(required=False, max_length=2048)
    summary = DictField(required=False, default=dict)
    findings = EmbeddedDocumentListField(FirmwareSecurityFinding, default=list)
