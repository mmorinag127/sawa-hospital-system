"""Bundles implementation for output_builder."""
from .state import Dict
from .state import Path
from .state import dt_date

from src.services.processing_rules import ProcessingRules, zero_as_empty as quantity_zero_as_empty
from . import state as state
from .state import (
    Any,
    Bag,
    DeliveryNote,
    LabelRow,
    ManufacturingAggregateRow,
    csv,
    daily_output_override_service,
    datetime,
    local_directory,
    nullcontext,
    order_service,
    session_scope,
    time,
    uuid4,
    zipfile,
)
from .normalization import (
    _authored_quantity_signature,
    _ensure_date,
    _normalize_area_id,
    _safe_qty,
    _serialize_for_json,
)
from .menu_projection import (
    build_order_lines_for_outputs,
)
from .accepted_inputs import (
    _capture_output_adoption,
    _owned_output_paths,
    _require_output_adoption,
)
from .bagging import (
    _serialize_bag_payload_rows,
    build_bag_rows_for_materialization,
)
from .delivery import (
    _build_delivery_rows,
    _build_delivery_rows_for_bundle,
    _delivery_menu_entry_date,
    _format_delivery_preview_value,
    _merge_delivery_bundle_rows,
    _resolve_delivery_cell,
    _write_delivery_note,
)
from .labels import (
    _append_zero_quantity_label_bags,
    _build_label_rows,
    _create_daily_label_csv_bytes,
    _create_daily_label_workbook_bytes,
    _daily_label_group_sort_key,
    _label_payload_jp,
    _label_payload_legacy,
    _merge_label_rows,
    _prepare_output_context,
    _resolve_label_fields,
    _safe_output_filename,
    _write_label_csv,
)
from .weekly_weight import (
    _prepare_output_context_for_bundle,
)


def _build_total_rows(
    order_lines: list[dict],
    label_profile: dict,
    facility_name: str | None,
    quantity_rules: dict,
) -> tuple[list[dict], list[str], str]:
    label_fields, label_format = _resolve_label_fields(label_profile)
    zero_as_empty = quantity_zero_as_empty(quantity_rules)
    grouped: dict[tuple, dict] = {}
    for line in order_lines:
        line_date = _ensure_date(line.get("date"))
        qty = _safe_qty(line, zero_as_empty)
        if qty is None:
            continue
        key = (
            line_date,
            line.get("daypart"),
            line.get("menu_category"),
            line.get("menu_name"),
            line.get("menu_temp_type"),
            line.get("menu_qty_per_serving"),
            line.get("menu_unit_type"),
        )
        row = grouped.setdefault(
            key,
            {
                "date": line_date,
                "daypart": line.get("daypart"),
                "menu_category": line.get("menu_category"),
                "menu_name": line.get("menu_name"),
                "menu_temp_type": line.get("menu_temp_type"),
                "menu_qty_per_serving": line.get("menu_qty_per_serving"),
                "menu_unit_type": line.get("menu_unit_type"),
                "quantity": 0.0,
            },
        )
        row["quantity"] += float(qty)
    if label_format == "legacy":
        labels = [
            _label_payload_legacy(row, label_profile, facility_name) for row in grouped.values()
        ]
        return labels, label_fields, label_format
    labels = [_label_payload_jp(row, label_profile) for row in grouped.values()]
    merged = _merge_label_rows(labels, label_fields)
    for row in merged:
        row["発行枚数"] = ""
    return merged, label_fields, label_format



def _write_aggregate_csv(path: Path, rows: list[dict], label_fields: list[str]) -> None:
    _write_label_csv(path, rows, label_fields)



def _invoice_quantity_signature(column: dict, area_aliases: dict[str, str]) -> tuple[str | None, str | None] | None:
    if not isinstance(column, dict) or column.get("source") != "quantity":
        return None
    return _authored_quantity_signature(column, area_aliases)



def _fax_quantity_signature(column: dict, area_aliases: dict[str, str]) -> tuple[str | None, str | None] | None:
    if not isinstance(column, dict) or str(column.get("role") or "").strip().lower() != "quantity":
        return None
    if column.get("delivery_enabled") is False:
        return None
    return _authored_quantity_signature(column, area_aliases)



def _daily_bundle_status_counts(manifest_items: list[dict]) -> dict[str, int]:
    return {
        "empty_orders": sum(1 for item in manifest_items if item.get("status") == "empty"),
        "error_orders": sum(1 for item in manifest_items if item.get("status") == "error"),
    }



class DailyBundleSettingsMismatch(ValueError):
    pass



def _daily_bundle_settings(ctx: dict) -> dict:
    return {key: ctx[key] for key in (
        "facility_config", "invoice_template", "label_profile", "quantity_rules",
    )}



def build_daily_output_bundle(
    target_date: dt_date,
    *,
    bundle_type: str = "both",
    status: str | None = None,
    order_ids: set[str] | None = None,
) -> tuple[Path, dict]:
    normalized_type = str(bundle_type or "").strip().lower()
    if normalized_type not in {"labels", "labels_csv", "delivery", "both"}:
        raise ValueError("bundle_type must be labels, labels_csv, delivery, or both")

    orders = order_service.list_orders_by_line_date(target_date, status=status)
    if order_ids is not None:
        orders = [row for row in orders if row["id"] in order_ids]
    stamp = datetime.utcnow().strftime("%Y%m%d_%H%M%S")
    request_dir = local_directory(state.OUTPUT_DIR) / uuid4().hex

    manifest_items: list[dict] = []
    grouped_outputs: dict[str, dict[str, Any]] = {}

    for order_summary in orders:
        order_id = str(order_summary.get("id") or "").strip()
        if not order_id:
            continue
        facility_code = str(order_summary.get("facility") or "").strip()
        facility_name = ""
        try:
            ctx = _prepare_output_context_for_bundle(
                order_id,
                require_invoice=normalized_type in {"delivery", "both"},
                include_bags=normalized_type in {"labels", "labels_csv", "both"},
                include_ocr_menu_meta=normalized_type != "delivery",
                include_expanded_copy=normalized_type != "delivery",
            )
            facility_config = ctx.get("facility_config") or {}
            facility_name = str(facility_config.get("facility_name") or facility_name or "").strip()
            facility_code = str(ctx.get("order_for_outputs", {}).get("facility") or facility_code or "").strip()
            group_key = facility_code or facility_name or order_id
            sheet_seed = facility_name or facility_code or order_id
            group = grouped_outputs.get(group_key)
            if group is not None:
                from src.services.workflow_attempt_guard_service import snapshots_equal
                if not snapshots_equal(group["accepted_settings"], _daily_bundle_settings(ctx)):
                    raise DailyBundleSettingsMismatch(
                        f"daily_bundle_accepted_settings_mismatch: {group['order_ids']} / {order_id}"
                    )
            if not group:
                group = {
                    "accepted_settings": _daily_bundle_settings(ctx),
                    "facility_code": facility_code or None,
                    "facility_name": facility_name or None,
                    "sheet_seed": sheet_seed,
                    "order_ids": [],
                    "label_profile": ctx["label_profile"],
                    "invoice_template": ctx["invoice_template"],
                    "quantity_rules": ctx["quantity_rules"],
                    "facility_config": facility_config,
                    "ocr_menu_meta": ctx.get("ocr_menu_meta"),
                    "contexts": [],
                    "bags": [],
                    "delivery_rows": [],
                }
                grouped_outputs[group_key] = group

            group["order_ids"].append(order_id)
            group["contexts"].append(ctx)
            if normalized_type in {"labels", "labels_csv", "both"}:
                filtered_bags = [
                    bag for bag in ctx["bags"] if _ensure_date(bag.get("date")) == target_date
                ]
                group["bags"].extend(filtered_bags)
                if normalized_type in {"labels", "labels_csv"}:
                    _append_zero_quantity_label_bags(group, ctx, target_date)
            if normalized_type in {"delivery", "both"}:
                delivery_rows = _build_delivery_rows_for_bundle(
                    ctx["order_for_outputs"],
                    ctx["invoice_template"],
                    ctx["quantity_rules"],
                    facility_config,
                    ctx.get("ocr_menu_meta"),
                    allow_ocr_menu_meta=normalized_type != "delivery",
                )
                filtered_delivery_rows = [
                    row for row in delivery_rows if _ensure_date(row.get("date")) == target_date
                ]
                group["delivery_rows"].extend(filtered_delivery_rows)
        except (DailyBundleSettingsMismatch, TypeError):
            raise
        except Exception as exc:  # noqa: BLE001
            manifest_items.append(
                {
                    "order_id": order_id,
                    "facility_code": facility_code or None,
                    "facility_name": facility_name or None,
                    "status": "error",
                    "error": str(exc),
                    "files": [],
                }
            )

    request_dir.mkdir(parents=True, exist_ok=False)
    if normalized_type in {"labels", "labels_csv"}:
        zip_path = request_dir / f"daily_outputs_{target_date.isoformat()}_{normalized_type}_{stamp}.zip"
        success_count = 0
        with zipfile.ZipFile(zip_path, "w", compression=zipfile.ZIP_DEFLATED) as archive:
            for group in sorted(grouped_outputs.values(), key=_daily_label_group_sort_key):
                item_payload: dict[str, object] = {
                    "order_ids": list(group["order_ids"]),
                    "facility_code": group["facility_code"],
                    "facility_name": group["facility_name"],
                    "status": "ok",
                    "files": [],
                }
                try:
                    if not group.get("bags"):
                        item_payload["status"] = "empty"
                        item_payload["error"] = "label rows not found for target date"
                        manifest_items.append(item_payload)
                        continue
                    if normalized_type == "labels_csv":
                        file_bytes, filename = _create_daily_label_csv_bytes(
                            target_date=target_date,
                            group=group,
                        )
                    else:
                        file_bytes, filename = _create_daily_label_workbook_bytes(
                            target_date=target_date,
                            group=group,
                        )
                    archive.writestr(filename, file_bytes)
                    item_payload["files"].append(filename)
                    success_count += 1
                except Exception as exc:  # noqa: BLE001
                    item_payload["status"] = "error"
                    item_payload["error"] = str(exc)
                manifest_items.append(item_payload)
        if success_count == 0:
            raise ValueError("対象日の出力対象がありません")
        manifest = {
            "date": target_date.isoformat(),
            "bundle_type": normalized_type,
            "status_filter": status,
            "created_at": datetime.utcnow().isoformat(),
            "total_orders": len(manifest_items),
            "success_orders": success_count,
            **_daily_bundle_status_counts(manifest_items),
            "items": manifest_items,
            "file_format": "zip",
        }
        return zip_path, manifest

    bundle_path = request_dir / f"daily_outputs_{target_date.isoformat()}_{normalized_type}_{stamp}.zip"
    success_count = 0
    with zipfile.ZipFile(bundle_path, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        for index, group in enumerate(grouped_outputs.values(), start=1):
            item_payload = {
                "order_ids": list(group["order_ids"]),
                "facility_code": group["facility_code"],
                "facility_name": group["facility_name"],
                "status": "ok", "files": [],
            }
            try:
                rows = _merge_delivery_bundle_rows(group["delivery_rows"], group["invoice_template"])
                members = []
                if rows:
                    template = group["invoice_template"]
                    filename = _safe_output_filename(
                        f"{index}_{target_date.isoformat()}_{group['sheet_seed']}_delivery.xlsx",
                        f"{index}_delivery.xlsx",
                    )
                    path = request_dir / filename
                    _write_delivery_note(
                        path, rows, template["columns"], template["template_uri"],
                        bool(template.get("include_menu_name", False)), template.get("sheet_name"),
                        group["facility_config"].get("facility_name"),
                    )
                    members.append((filename, path.read_bytes()))
                if normalized_type == "both" and group["bags"]:
                    label_bytes, label_name = _create_daily_label_workbook_bytes(
                        target_date=target_date, group=group,
                    )
                    members.append((f"{index}_{label_name}", label_bytes))
                if not members:
                    item_payload["status"] = "empty"
                    item_payload["error"] = "no bundle rows found for target date"
                else:
                    # Render the entire group before publishing any of its files.
                    for filename, content in members:
                        archive.writestr(filename, content)
                        item_payload["files"].append(filename)
                    success_count += 1
            except Exception as exc:  # noqa: BLE001
                item_payload["status"] = "error"
                item_payload["error"] = str(exc)
            manifest_items.append(item_payload)
    if success_count == 0:
        raise ValueError("対象日の出力対象がありません")
    manifest = {
        "date": target_date.isoformat(),
        "bundle_type": normalized_type,
        "status_filter": status,
        "created_at": datetime.utcnow().isoformat(),
        "total_orders": len(manifest_items),
        "success_orders": success_count,
        **_daily_bundle_status_counts(manifest_items),
        "items": manifest_items,
        "file_format": "zip",
    }

    return bundle_path, manifest



def _cached_file(operation, order_id, path, dependencies, render):
    from tempfile import TemporaryDirectory
    from src.services import computation_cache as cache
    from src.db import session_scope

    def build():
        with TemporaryDirectory() as folder:
            target = Path(folder) / path.name
            render(target)
            return target.read_bytes()

    with session_scope() as derived:
        content = cache.compute(derived, cache.identity(operation, order_id, dependencies), build)
    path.write_bytes(content)


def build_output_preview(order_id: str, output_type: str) -> Dict[str, Any]:
    ctx = _prepare_output_context(order_id, include_bags=output_type in {"labels", "aggregate"}, require_invoice=output_type == "delivery")
    label_profile = ctx["label_profile"]
    invoice_template = ctx["invoice_template"]
    quantity_rules = ctx["quantity_rules"]
    facility_name = ctx["facility_config"].get("facility_name")
    bags = ctx["bags"]

    label_path, delivery_path, agg_path = _owned_output_paths(order_id)

    if output_type == "labels":
        labels, label_fields, _ = _build_label_rows(bags, label_profile, facility_name)
        _write_label_csv(label_path, labels, label_fields)
        return {"labels": str(label_path)}
    if output_type == "delivery":
        delivery_rows = _build_delivery_rows(
            ctx["order_for_outputs"],
            invoice_template,
            quantity_rules,
            ctx["facility_config"],
            ctx.get("ocr_menu_meta"),
        )
        include_menu_name = bool(invoice_template.get("include_menu_name", False))
        from src.services.output.delivery import load_bytes_from_uri, _render_delivery_note
        from hashlib import sha256
        uri = invoice_template.get("template_uri")
        if not uri:
            raise ValueError("delivery_template_uri_required")
        try:
            template = load_bytes_from_uri(uri)
        except Exception as exc:
            raise ValueError("delivery_template_load_failed") from exc
        columns = invoice_template.get("columns", [])
        sheet_name = invoice_template.get("sheet_name")
        _cached_file("delivery/v1", order_id, delivery_path,
                     [delivery_rows, columns, sha256(template).hexdigest(), include_menu_name, sheet_name, facility_name],
                     lambda path: _render_delivery_note(path, delivery_rows, columns, template,
                                                        include_menu_name, sheet_name, facility_name))
        return {"delivery_note": str(delivery_path)}
    if output_type == "aggregate":
        total_rows, total_fields, _ = _build_total_rows(
            ctx["order_lines"], label_profile, facility_name, quantity_rules
        )
        _cached_file("aggregate/v1", order_id, agg_path, [total_rows, total_fields],
                     lambda path: _write_aggregate_csv(path, total_rows, total_fields))
        return {"aggregate": str(agg_path)}
    raise ValueError(f"invalid output type: {output_type}")



def _captured_delivery_facility_name(facility_config: dict) -> str:
    key = "delivery_note_facility_name" if "delivery_note_facility_name" in facility_config else "facility_name"
    value = facility_config.get(key)
    if not isinstance(value, str) or not value.strip():
        raise ValueError("accepted_" + key + "_invalid")
    return value.strip()



def build_delivery_preview(
    order_id: str,
    *,
    include_diagnostics: bool = True,
    target_date: dt_date | None = None,
) -> dict:
    total_started = time.perf_counter()
    timings: dict[str, float] = {}
    context_started = time.perf_counter()
    ctx = _prepare_output_context(
        order_id,
        include_bags=False,
        include_expanded_copy=False,
        timings=timings,
        require_invoice=True,
    )
    timings["prepare_context_ms"] = round((time.perf_counter() - context_started) * 1000, 1)
    facility_name = _captured_delivery_facility_name(ctx["facility_config"])
    if target_date is not None:
        filtered_lines = [
            line
            for line in ctx["order_for_outputs"].get("lines", [])
            if _ensure_date(line.get("date")) == target_date
        ]
        ctx["order_for_outputs"] = {**ctx["order_for_outputs"], "lines": filtered_lines}
        timings["target_date_filtered_lines"] = float(len(filtered_lines))
        order = ctx["order"]
        week_value = (
            str(order.get("stored_week_value") or "").strip()
            or str(order.get("week_value") or "").strip()
            or str(order.get("persisted_week_value") or "").strip()
            or str(order.get("week") or "").strip()
            or str(order.get("week_code") or "").strip()
        )
        menu_entries = [
            entry
            for entry in ctx["accepted_candidate"]["output_menu_entries"]
            if _delivery_menu_entry_date(entry) == target_date
        ]
        if menu_entries:
            menu_meta = dict(ctx.get("ocr_menu_meta") or {})
            existing_entries = menu_meta.get("entries") if isinstance(menu_meta.get("entries"), list) else []
            menu_meta["entries"] = [*existing_entries, *menu_entries]
            ctx["ocr_menu_meta"] = menu_meta
        timings["target_date_menu_entries"] = float(len(menu_entries))
    invoice_template = ctx["invoice_template"]
    quantity_rules = ctx["quantity_rules"]
    include_menu_name = bool(invoice_template.get("include_menu_name", False))
    area_names = {
        _normalize_area_id(area.get("area_id", area.get("id"))): area["name"]
        for area in ctx["facility_config"].get("areas") or []
        if isinstance(area, dict) and isinstance(area.get("name"), str) and area["name"].strip()
    }
    columns = [
        {**column, "area_name": area_names.get(_normalize_area_id(column.get("area_id")))}
        if column.get("source") == "quantity" else dict(column)
        for column in invoice_template.get("columns", [])
    ]
    display_headers = []
    for col in columns:
        name = col.get("name")
        if not name:
            continue
        display_headers.append(col.get("header") or name)
    rows_started = time.perf_counter()
    rows = _build_delivery_rows(
        ctx["order_for_outputs"],
        invoice_template,
        quantity_rules,
        ctx["facility_config"],
        ctx.get("ocr_menu_meta"),
        allow_ocr_menu_meta=False,
        timings=timings,
    )
    timings["build_rows_ms"] = round((time.perf_counter() - rows_started) * 1000, 1)
    render_started = time.perf_counter()
    raw_rows = [dict(row) for row in rows]
    preview_rows = []
    for row in rows:
        rendered = []
        for col in columns:
            if not col.get("name"):
                continue
            if not include_menu_name and col.get("source") == "menu_name":
                rendered.append("")
                continue
            rendered.append(_format_delivery_preview_value(_resolve_delivery_cell(row, col)))
        preview_rows.append(rendered)
    timings["render_rows_ms"] = round((time.perf_counter() - render_started) * 1000, 1)
    ocr_entries = ctx.get("ocr_menu_meta", {}).get("entries", []) if isinstance(ctx.get("ocr_menu_meta"), dict) else []
    table_raw_len = None
    if include_diagnostics:
        diagnostics_started = time.perf_counter()
        parsed, _ = order_service.get_ocr_output(order_id)
        table_raw = parsed.get("table_raw") if isinstance(parsed, dict) else None
        table_raw_len = len(table_raw) if isinstance(table_raw, str) else None
        timings["diagnostics_ms"] = round((time.perf_counter() - diagnostics_started) * 1000, 1)
    timings["total_ms"] = round((time.perf_counter() - total_started) * 1000, 1)
    return {
        "headers": display_headers,
        "rows": preview_rows,
        "columns": columns,
        "raw_rows": raw_rows,
        "facility_name": facility_name,
        "timings": timings,
        "ocr_entry_count": len(ocr_entries),
        "ocr_table_raw_len": table_raw_len,
    }



def build_outputs(order_id: str, *, write_session=None, original_adoption: dict | None = None) -> Dict[str, Any]:
    if write_session is None:
        with session_scope() as session:
            original = original_adoption if original_adoption is not None else _capture_output_adoption(order_id, session)
            return build_outputs(order_id, write_session=session, original_adoption=original)
    if original_adoption is None or original_adoption["order"]["id"] != order_id:
        raise ValueError("output original ownership input missing")
    ctx = _prepare_output_context(order_id, original_adoption=original_adoption, require_invoice=True)
    order = ctx["order"]
    label_profile = ctx["label_profile"]
    invoice_template = ctx["invoice_template"]
    quantity_rules = ctx["quantity_rules"]
    order_lines = ctx["order_lines"]
    order_for_outputs = ctx["order_for_outputs"]
    bags = ctx["bags"]
    labels, label_fields, _ = _build_label_rows(
        bags, label_profile, ctx["facility_config"].get("facility_name")
    )

    label_path, delivery_path, agg_path = _owned_output_paths(order_id)

    delivery_rows = _build_delivery_rows(
        order_for_outputs,
        invoice_template,
        quantity_rules,
        ctx["facility_config"],
        ctx.get("ocr_menu_meta"),
    )
    _write_label_csv(label_path, labels, label_fields)
    include_menu_name = bool(invoice_template.get("include_menu_name", False))
    _write_delivery_note(
        delivery_path,
        delivery_rows,
        invoice_template.get("columns", []),
        invoice_template.get("template_uri"),
        include_menu_name,
        invoice_template.get("sheet_name"),
        ctx["facility_config"].get("facility_name"),
    )

    total_rows, total_fields, _ = _build_total_rows(
        order_lines, label_profile, ctx["facility_config"].get("facility_name"), quantity_rules
    )
    _write_aggregate_csv(agg_path, total_rows, total_fields)

    with nullcontext(write_session) as session:
        _require_output_adoption(session, original_adoption)
        session.query(Bag).filter(Bag.order_id == order_id).delete()
        session.query(LabelRow).filter(LabelRow.order_id == order_id).delete()
        session.query(DeliveryNote).filter(DeliveryNote.order_id == order_id).delete()

        for bag in bags:
            bag_id = f"BAG{uuid4().hex[:8]}"
            session.add(
                Bag(
                    id=bag_id,
                    order_id=order_id,
                    date=bag.get("date"),
                    daypart=bag.get("daypart"),
                    menu_name=bag.get("menu_name"),
                    diet_type=bag.get("diet_type"),
                    area_id=bag.get("area_id"),
                    bag_type=bag.get("bag_type"),
                    quantity=bag.get("quantity"),
                )
            )
        labels_payload = _serialize_for_json(labels)
        delivery_rows_payload = _serialize_for_json(delivery_rows)
        for label in labels_payload:
            session.add(
                LabelRow(
                    id=f"LAB{uuid4().hex[:8]}",
                    order_id=order_id,
                    bag_id=None,
                    payload_json=label,
                )
            )
        session.add(
            DeliveryNote(
                id=f"INV{uuid4().hex[:8]}",
                order_id=order_id,
                facility_code=order.get("facility") or "",
                date=None,
                file_uri=str(delivery_path),
                payload_json={"rows": delivery_rows_payload},
            )
        )
        for row in bags:
            session.add(
                ManufacturingAggregateRow(
                    id=f"MAG{uuid4().hex[:8]}",
                    week_code=order.get("week") or "",
                    facility_code=order.get("facility") or "",
                    menu_name=row.get("menu_name"),
                    diet_type=row.get("diet_type"),
                    area_id=row.get("area_id"),
                    bag_type=row.get("bag_type"),
                    quantity=row.get("quantity") or 0,
                )
            )
        session.flush()

    return {
        "order_id": order_id,
        "labels": str(label_path),
        "delivery_note": str(delivery_path),
        "aggregate": str(agg_path),
    }



def rebuild_bags(order_id: str, *, write_session=None, original_adoption: dict | None = None) -> Dict[str, Any]:
    if write_session is None or original_adoption is None:
        raise ValueError("output original ownership input missing")
    order = original_adoption["order"]
    if order.get("id") != order_id:
        raise ValueError("output original ownership input mismatch")
    if not order:
        raise ValueError("order not found")

    facility_id = order.get("facility")
    accepted_candidate = original_adoption["candidate"]
    rules = ProcessingRules.captured(accepted_candidate.get("configured_input"), error="accepted output facility configuration missing")
    facility_config = rules.facility
    if not facility_config:
        raise ValueError("accepted output facility configuration missing")
    order_lines = build_order_lines_for_outputs(order, accepted_candidate=accepted_candidate)
    with daily_output_override_service.use_write_session(write_session):
        order_lines = daily_output_override_service.apply_overrides_to_lines(order_lines, facility_id)
    bags = build_bag_rows_for_materialization(order, order_lines=order_lines,
                             configured_input=accepted_candidate["configured_input"],
                             label_comparison=accepted_candidate.get("label_comparison"))
    payload = []

    with nullcontext(write_session) as session:
        _require_output_adoption(session, original_adoption)
        session.query(Bag).filter(Bag.order_id == order_id).delete()
        for bag in bags:
            bag_id = f"BAG{uuid4().hex[:8]}"
            session.add(
                Bag(
                    id=bag_id,
                    order_id=order_id,
                    date=bag.get("date"),
                    daypart=bag.get("daypart"),
                    menu_name=bag.get("menu_name"),
                    diet_type=bag.get("diet_type"),
                    area_id=bag.get("area_id"),
                    bag_type=bag.get("bag_type"),
                    quantity=bag.get("quantity"),
                )
            )
            payload.append({"id": bag_id, **_serialize_bag_payload_rows([bag])[0]})
        session.flush()
    return {"order_id": order_id, "generated": bool(payload), "bags": payload}
