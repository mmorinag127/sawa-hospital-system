"""Compatibility entry point for the hospital order service.

Implementations live in services.orders. Keep the legacy imports available for
callers and tests that patch these bindings through this module.
"""

from src.staging_data import order_runtime_setting as _runtime_setting

from typing import Any, Optional
from contextvars import ContextVar, copy_context
from contextlib import contextmanager, nullcontext
from pathlib import Path
from copy import deepcopy
import base64
import io
import json
import os
import hashlib
import math
import re
import time
import threading
import unicodedata
import tempfile
import socket
from functools import wraps
import urllib.error
import urllib.request
from concurrent.futures import TimeoutError
from urllib.parse import urlparse
from difflib import SequenceMatcher
from src.workers.ingest_mail_adapter import IngestEmailPayload, parse_ingest_payload
from loguru import logger
from uuid import uuid4
from datetime import date, datetime, timedelta, timezone
from sqlalchemy import select, delete, func, or_, update

from src.db import session_scope, current_database_uri
from src.models.order import Order, OrderLine, OrderMenuSnapshot
from src.models.document import OrderDocument
from src.models.order_version import OrderVersion
from src.models.order_ocr_cache import OrderOcrCache
from src.models.order_ocr_revision import OrderOcrRevision  # noqa: F401
from src.models.order_ocr_evidence_run import OrderOcrEvidenceRun  # noqa: F401
from src.models.order_sheet_draft import OrderSheetDraft  # noqa: F401
from src.models.order_sheet_patch_candidate import OrderSheetPatchCandidate  # noqa: F401
from src.models.order_workflow_state import OrderWorkflowState  # noqa: F401
from src.models.order_current_state import OrderCurrentState  # noqa: F401
from src.models.order_critical_decision import OrderCriticalDecision  # noqa: F401
from src.models.order_confirmed_snapshot import OrderConfirmedSnapshot  # noqa: F401
from src.models.ocr_job import OcrJob
from src.models.output import (
    Bag,
    LabelRow,
    DeliveryNote,
    ManufacturingAggregateRow,
    DailyOutputPortionOverride,
)
from src.models.ingest_job import IngestJob  # noqa: F401
from src.models.uploaded_pdf import UploadedPdf, UploadedPdfAttempt  # noqa: F401
from src.models.user import AuditLog
from src.models.facility import FacilityConfig
from src.services.notification_service import record_event
from src.services.order_list_contract import (
    normalize_limit as _normalize_order_list_limit,
    parse_cursor_received_at as _parse_order_list_cursor_received_at,
    normalize_cursor_id as _normalize_order_list_cursor_id,
)
from src.services.ocr_audit_contract import (
    parse_audit_int as _parse_audit_int,
    parse_audit_confidence as _parse_audit_confidence,
    normalize_issue_code as _normalize_audit_issue_code,
    parse_issues as _parse_llm_reparse_audit_issues,
)
from src.services import (
    config_service,
    menu_service,
    fax_extractor,
    daily_output_override_service,
    week_candidate_service,
)
from src.services import hakodate_physical_menu_row_service
from src.services.menu_vocabulary import bucket_diet_type_for_aggregation
from src.services import ocr_llm_review_service, ocr_sheet_revision_service
from src.services import ocr_revision_store
from src.services import (
    apply_gate_service,
    evidence_manifest_service,
    template_resolution_service,
    ocr_evidence_service,
    position_column_mapping_service,
    hakodate_assignment_service,
    hakodate_ocr_evidence_service,
    draft_sheet_service,
    order_current_state_service,
    ocr_patch_candidate_service as patch_candidate_service,
)
from src.services import workflow_state_service, candidate_resolution_service, critical_decision_service
from src.services import master_order_form_template_service
from src.services.fax_extractor import (
    extract_fax_data,
    filter_tokens_by_box,
    rows_from_markdown,
    rows_from_pipeline_payload,
    rows_from_structured_payload,
    structured_cell_issues_from_payload,
)
from src.services.fax_parser import parse_order_lines
from src.services.ingest_policy import parse_date_string, month_id_from_dates, require_explicit_ingest_week
from src.services import sheet_week_service
from src.services.template_field_schema_service import (
    authored_quantity_identity,
    resolve_quantity_field_identities,
    quantity_field_identities_for_fields,
    QuantitySchemaError,
    build_template_field_schema_contract,
    classify_aux_header_semantic,
    normalize_aux_semantic_display_value,
)
from src.services.storage_service import load_bytes_from_uri, get_default_output_bucket as get_default_output_bucket, save_artifact_bytes_to_gcs
from src.services.storage_service import generate_signed_url_from_uri, sign_published_figure_references
from src.services.grid_detector import GridDetectionResult, detect_table_grid, detect_table_grid_image
from src.services.pdf_render import render_pdf_to_png_bytes
from src.services.workbook_pdf_renderer import render_workbook_path_to_pdf
from src.services.ocr_job_service import (
    create_job,
    update_job,
    get_job as get_ocr_job,
    get_recorded_order_job,
    get_recorded_order_job_bindings,
    recorded_order_job_fields,
    get_job_request_mode,
    describe_job_state as describe_ocr_job_state,
    get_stale_minutes as get_ocr_job_stale_minutes,
    update_job_for_workflow_attempt,
    merge_own_job_metrics_patch,
    capture_own_reparse_request, REPARSE_REQUEST_FIELDS, own_pipeline_delivery_matches,
    validate_own_pipeline_result,
    OwnPipelineLineageError,
)
from src.services.recorded_hospital_job_status import _recorded_hospital_job_status
from src.services.ocr_pipeline_service import (
    OCRPipelineOutputPendingError,
    is_ocr_pipeline_output_pending,
    run_ocr_pipeline,
)
from src.services.order_serialization_service import (
    serialize_order, serialize_order_summary,
    _serialize_order_version, _list_order_versions, _list_order_versions_for_serialization,
)
from src.services.workflow_attempt_guard_service import (
    lock_actual_write_ownership,
    lock_order_execution_input,
    captured_evidence_source,
    lock_current_synchronous_cache_write,
    synchronous_input_versions,
    capture_nonworkflow_execution, nonworkflow_execution_context,
    current_nonworkflow_execution, lock_nonworkflow_execution_job,
    advance_nonworkflow_order_input,
    workflow_execution_context,
    capture_selected_pdf_receipt, processing_start_pdf_receipt,
    processing_start_configured_input, processing_start_read_input,
    is_selected_pdf_failure,
    _json_snapshot, canonical_snapshot_json, snapshots_equal,
)

from src.services._compat_facade import install_compat_facade
from src.services.orders import (
    primitives,
    sheet_review,
    order_config,
    sheet_cells,
    menu_position,
    geometry,
    runtime,
    hakodate,
    pipeline_payload,
    revisions,
    projection,
    repository,
    daily_outputs,
    drafts,
    ingest,
    current_sheet,
    hakodate_assignment,
    reparse_quality,
    selection,
    reparse_prompts,
    workflow,
    confirmation,
    llm_review,
    previews,
    review_apply,
    reparse,
)

_SUBMODULES = (
    primitives,
    sheet_review,
    order_config,
    sheet_cells,
    menu_position,
    geometry,
    runtime,
    hakodate,
    pipeline_payload,
    revisions,
    projection,
    repository,
    daily_outputs,
    drafts,
    ingest,
    current_sheet,
    hakodate_assignment,
    reparse_quality,
    selection,
    reparse_prompts,
    workflow,
    confirmation,
    llm_review,
    previews,
    review_apply,
    reparse,
)

# Submodules use their own imports. Publishing the bindings here preserves
# the former service API and gives the compatibility module its patch targets.
for _submodule in _SUBMODULES:
    globals().update(
        (name, value)
        for name, value in vars(_submodule).items()
        if not name.startswith("__")
    )
del _submodule

install_compat_facade(
    __name__,
    _SUBMODULES,
    live_attrs={"_daily_override_boundary": (runtime, "_daily_override_boundary")},
)
