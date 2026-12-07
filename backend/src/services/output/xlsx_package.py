"""Xlsx package implementation for output_builder."""
from .state import Any
from .state import Workbook

from . import state as state
from .state import (
    BUILTIN_FORMATS,
    BytesIO,
    ET,
    MergedCell,
    Path,
    Stylesheet,
    _XLSX_CONTENT_TYPE_NS,
    _XLSX_MAIN_NS,
    _XLSX_PACKAGE_REL_NS,
    _XLSX_REL_NS,
    column_index_from_string,
    copy,
    deepcopy,
    expat,
    get_column_letter,
    openpyxl_tostring,
    range_boundaries,
    re,
    uuid4,
    write_cell,
    write_stylesheet,
    xml_escape,
    xmlfile,
    zipfile,
)
from .normalization import (
    _format_number,
)


def _copy_cell_style(source, target) -> None:
    target.font = copy(source.font)
    target.border = copy(source.border)
    target.fill = copy(source.fill)
    target.number_format = copy(source.number_format)
    target.protection = copy(source.protection)
    target.alignment = copy(source.alignment)



def _safe_sheet_title(value: object, fallback: str, used_titles: set[str]) -> str:
    text = str(value or "").strip() or fallback
    text = re.sub(r'[\\/*?:\[\]]+', "_", text)
    text = re.sub(r"\s+", " ", text).strip()
    if not text:
        text = fallback
    base = text[:31] or fallback
    title = base
    suffix = 2
    while title in used_titles:
        tail = f"-{suffix}"
        title = f"{base[: max(31 - len(tail), 1)]}{tail}"
        suffix += 1
    used_titles.add(title)
    return title



def _copy_sheet_contents(source_ws, target_ws) -> None:
    for row in source_ws.iter_rows():
        for cell in row:
            if isinstance(cell, MergedCell):
                continue
            target = target_ws.cell(row=cell.row, column=cell.column)
            target.value = cell.value
            _copy_cell_style(cell, target)
    for merged_range in source_ws.merged_cells.ranges:
        target_ws.merge_cells(str(merged_range))
    for col_key, dim in source_ws.column_dimensions.items():
        target_dim = target_ws.column_dimensions[col_key]
        target_dim.width = dim.width
        target_dim.hidden = dim.hidden
        target_dim.bestFit = dim.bestFit
    for row_key, dim in source_ws.row_dimensions.items():
        target_dim = target_ws.row_dimensions[row_key]
        target_dim.height = dim.height
        target_dim.hidden = dim.hidden
    target_ws.sheet_view.showGridLines = source_ws.sheet_view.showGridLines
    target_ws.freeze_panes = source_ws.freeze_panes
    target_ws.sheet_format.defaultRowHeight = source_ws.sheet_format.defaultRowHeight
    target_ws.sheet_format.defaultColWidth = source_ws.sheet_format.defaultColWidth
    target_ws.page_margins = copy(source_ws.page_margins)
    target_ws.print_options = copy(source_ws.print_options)
    target_ws.page_setup = copy(source_ws.page_setup)



def _xlsx_tag(name: str) -> str:
    return f"{{{_XLSX_MAIN_NS}}}{name}"



def _xlsx_package_rel_tag(name: str) -> str:
    return f"{{{_XLSX_PACKAGE_REL_NS}}}{name}"



def _xlsx_content_type_tag(name: str) -> str:
    return f"{{{_XLSX_CONTENT_TYPE_NS}}}{name}"



def _worksheet_paths_by_name(xlsx_parts: dict[str, bytes]) -> dict[str, str]:
    workbook_root = ET.fromstring(xlsx_parts["xl/workbook.xml"])
    rels_root = ET.fromstring(xlsx_parts["xl/_rels/workbook.xml.rels"])
    rel_targets = {rel.attrib["Id"]: rel.attrib["Target"] for rel in rels_root}
    paths: dict[str, str] = {}
    sheets = workbook_root.find(_xlsx_tag("sheets"))
    if sheets is None:
        return paths
    for sheet in sheets:
        sheet_name = str(sheet.attrib.get("name") or "")
        rel_id = sheet.attrib.get(f"{{{_XLSX_REL_NS}}}id")
        target = rel_targets.get(str(rel_id or ""))
        if not sheet_name or not target:
            continue
        paths[sheet_name] = target.lstrip("/") if target.startswith("/") else f"xl/{target}"
    return paths



def _shared_strings(xlsx_parts: dict[str, bytes]) -> list[str]:
    data = xlsx_parts.get("xl/sharedStrings.xml")
    if not data:
        return []
    root = ET.fromstring(data)
    values: list[str] = []
    for item in root.findall(_xlsx_tag("si")):
        texts = [node.text or "" for node in item.findall(f".//{_xlsx_tag('t')}")]
        values.append("".join(texts))
    return values



def _style_ids_with_bottom_border(xlsx_parts: dict[str, bytes]) -> set[int]:
    data = xlsx_parts.get("xl/styles.xml")
    if not data:
        return set()
    root = ET.fromstring(data)
    borders = list(root.find(_xlsx_tag("borders")) or [])
    style_ids: set[int] = set()
    for style_idx, xf in enumerate(list(root.find(_xlsx_tag("cellXfs")) or [])):
        border_id_text = xf.attrib.get("borderId")
        if border_id_text is None or not border_id_text.isdigit():
            continue
        border_id = int(border_id_text)
        if border_id >= len(borders):
            continue
        bottom = borders[border_id].find(_xlsx_tag("bottom"))
        if bottom is not None and bottom.attrib.get("style"):
            style_ids.add(style_idx)
    return style_ids



def _cell_column_index(coordinate: str) -> int | None:
    match = re.match(r"([A-Z]+)", str(coordinate or ""))
    if not match:
        return None
    return column_index_from_string(match.group(1))



def _set_xml_attr_text(attrs: str, name: str, value: str) -> str:
    if re.search(rf'\s{name}="[^"]*"', attrs):
        return re.sub(rf'\s{name}="[^"]*"', f' {name}="{value}"', attrs, count=1)
    return f'{attrs} {name}="{value}"'



def _patch_sheet_column_width_xml_text(sheet_xml: str, column_index: int, width: float | None) -> str:
    if not width:
        return sheet_xml
    pattern = re.compile(r'(<col\b[^>]*\bmin="' + str(column_index) + r'"[^>]*\bmax="' + str(column_index) + r'"[^>]*)/?>')

    def repl(match: re.Match[str]) -> str:
        attrs = match.group(1).rstrip("/")
        attrs = _set_xml_attr_text(attrs, "width", _format_number(width))
        attrs = _set_xml_attr_text(attrs, "customWidth", "1")
        return f"{attrs}/>"

    return pattern.sub(repl, sheet_xml, count=1)



def _template_xml_spans(content: bytes) -> dict:
    # Expat supplies structural byte offsets. Editing only those spans preserves
    # namespace declarations, extension XML, comments and unrelated package data.
    parser = expat.ParserCreate(namespace_separator="}")
    stack: list[dict] = []
    roots: list[dict] = []

    def tag_end(start: int) -> int:
        quote = None
        for index in range(start, len(content)):
            char = content[index]
            if quote is not None:
                if char == quote:
                    quote = None
            elif char in (34, 39):
                quote = char
            elif char == 62:
                return index + 1
        raise ValueError("template_xml_tag_unterminated")

    def start(name, attrs):
        offset = parser.CurrentByteIndex
        end = tag_end(offset)
        node = {"tag": "{" + name if "}" in name else name, "attrs": attrs,
                "start": offset, "open_end": end, "children": [],
                "self_closed": content[offset:end].rstrip().endswith(b"/>")}
        (stack[-1]["children"] if stack else roots).append(node)
        stack.append(node)

    def end(_name):
        node = stack.pop()
        node["close_start"] = node["open_end"] if node["self_closed"] else parser.CurrentByteIndex
        node["end"] = node["open_end"] if node["self_closed"] else tag_end(parser.CurrentByteIndex)

    parser.StartElementHandler = start
    parser.EndElementHandler = end
    parser.Parse(content, True)
    if len(roots) != 1:
        raise ValueError("template_xml_root_required")
    return roots[0]



def _template_xml_opening(content: bytes, node: dict, updates: dict[str, str | None]) -> bytes:
    opening = content[node["start"]:node["open_end"]].decode("utf-8")
    for name, value in updates.items():
        if node["attrs"].get(name) == value:
            continue
        # Consume complete quoted attributes, never an attribute-like substring
        # inside an unrelated extension attribute's value.
        attributes = re.finditer(r"\s+([^\s=/>]+)\s*=\s*(?:\"[^\"]*\"|'[^']*')", opening)
        match = next((item for item in attributes if item.group(1) == name), None)
        if match is not None:
            opening = opening[:match.start()] + opening[match.end():]
        if value is not None:
            index = opening.rfind("/>") if node["self_closed"] else opening.rfind(">")
            escaped = xml_escape(value, {'"': "&quot;"})
            opening = opening[:index] + f' {name}="{escaped}"' + opening[index:]
    return opening.encode("utf-8")



def _template_xml_insert(content: bytes, parent: dict, index: int, fragment: bytes) -> bytes:
    if parent["self_closed"]:
        opening = content[parent["start"]:parent["open_end"]]
        name = opening[1:].split(None, 1)[0].split(b"/")[0].split(b">")[0]
        replacement = opening[:-2] + b">" + fragment + b"</" + name + b">"
        return content[:parent["start"]] + replacement + content[parent["end"]:]
    return content[:index] + fragment + content[index:]



def _generated_template_cell(ws, cell) -> ET.Element:
    buffer = BytesIO()
    with xmlfile(buffer) as writer:
        write_cell(writer, ws, cell, cell.has_style)
    result = ET.fromstring(buffer.getvalue())
    for node in result.iter():
        if not node.tag.startswith("{"):
            node.tag = _xlsx_tag(node.tag)
    return result



def _replace_xml_cell_values(sheet_xml: str, updates: dict[int, tuple[dict, list[ET.Element]]]) -> str:
    if not updates:
        return sheet_xml
    content = sheet_xml.encode("utf-8")
    root = _template_xml_spans(content)
    data = next((node for node in root["children"] if node["tag"] == _xlsx_tag("sheetData")), None)
    if data is None:
        raise ValueError("template_sheet_data_required")
    rows = [node for node in data["children"] if node["tag"] == _xlsx_tag("row")]
    indices = [int(node["attrs"]["r"]) for node in rows]
    if indices != sorted(set(indices)):
        raise ValueError("template_row_order_invalid")

    def expand(opening: bytes, payload: bytes) -> bytes:
        name = opening[1:].split(None, 1)[0].split(b"/")[0].split(b">")[0]
        return opening[:-2] + b">" + payload + b"</" + name + b">"

    def apply_edits(start: int, end: int, edits: list[tuple[int, int, bytes]]) -> bytes:
        chunks = []
        cursor = start
        for left, right, replacement in sorted(edits, key=lambda edit: (edit[0], edit[1])):
            if left < cursor or right < left or right > end:
                raise ValueError("template_xml_edit_overlap")
            chunks.extend((content[cursor:left], replacement))
            cursor = right
        chunks.append(content[cursor:end])
        return b"".join(chunks)

    def cell_fragment(cell: dict, generated: ET.Element) -> bytes:
        opening = _template_xml_opening(content, cell, {"t": generated.get("t"), "s": generated.get("s")})
        payload = b"".join(ET.tostring(child, encoding="utf-8") for child in generated)
        if cell["self_closed"]:
            return expand(opening, payload)
        values = {_xlsx_tag(name) for name in ("f", "v", "is")}
        removals = [(child["start"], child["end"], b"") for child in cell["children"] if child["tag"] in values]
        inner = apply_edits(cell["open_end"], cell["close_start"], removals)
        return opening + payload + inner + content[cell["close_start"]:cell["end"]]

    # All offsets refer to the original sheet. Merge ordered updates into rows
    # once, then join non-overlapping edits without reparsing per cell.
    sheet_edits = []
    row_cursor = 0
    for row_idx, (row_attrs, generated_cells) in sorted(updates.items()):
        generated_columns = [column_index_from_string(re.sub(r"\d+$", "", cell.attrib["r"]))
                             for cell in generated_cells]
        if generated_columns != sorted(set(generated_columns)) or any(
            int(re.sub(r"^[A-Z]+", "", cell.attrib["r"])) != row_idx for cell in generated_cells
        ):
            raise ValueError("template_cell_order_invalid")
        while row_cursor < len(rows) and indices[row_cursor] < row_idx:
            row_cursor += 1
        if row_cursor == len(rows) or indices[row_cursor] != row_idx:
            element = ET.Element(_xlsx_tag("row"), {key: str(value) for key, value in row_attrs.items()})
            element.set("r", str(row_idx))
            element.extend(generated_cells)
            index = rows[row_cursor]["start"] if row_cursor < len(rows) else (
                rows[-1]["end"] if rows else data["open_end"])
            sheet_edits.append((index, index, ET.tostring(element, encoding="utf-8")))
            continue
        row = rows[row_cursor]
        cells = [node for node in row["children"] if node["tag"] == _xlsx_tag("c")]
        columns = [column_index_from_string(re.sub(r"\d+$", "", node["attrs"]["r"])) for node in cells]
        if columns != sorted(set(columns)) or any(
            int(re.sub(r"^[A-Z]+", "", node["attrs"]["r"])) != row_idx for node in cells
        ):
            raise ValueError("template_cell_order_invalid")
        if row["self_closed"]:
            payload = b"".join(ET.tostring(cell, encoding="utf-8") for cell in generated_cells)
            replacement = expand(content[row["start"]:row["open_end"]], payload)
        else:
            edits = []
            cell_cursor = 0
            for column, generated in zip(generated_columns, generated_cells, strict=True):
                while cell_cursor < len(cells) and columns[cell_cursor] < column:
                    cell_cursor += 1
                if cell_cursor < len(cells) and columns[cell_cursor] == column:
                    cell = cells[cell_cursor]
                    edits.append((cell["start"], cell["end"], cell_fragment(cell, generated)))
                else:
                    index = cells[cell_cursor]["start"] if cell_cursor < len(cells) else (
                        cells[-1]["end"] if cells else row["open_end"])
                    edits.append((index, index, ET.tostring(generated, encoding="utf-8")))
            replacement = apply_edits(row["start"], row["end"], edits)
        sheet_edits.append((row["start"], row["end"], replacement))
    if data["self_closed"]:
        payload = b"".join(edit[2] for edit in sheet_edits)
        replacement = expand(content[data["start"]:data["open_end"]], payload)
        sheet_edits = [(data["start"], data["end"], replacement)]
    return apply_edits(0, len(content), sheet_edits).decode("utf-8")



def _preserve_template_number_format_ids(source: ET.Element, generated: ET.Element) -> None:
    # openpyxl renumbers custom formats from 164; existing package styles must
    # retain their authored IDs, including gaps and equivalent aliases.
    old_group = source.find(_xlsx_tag("numFmts"))
    new_group = generated.find(_xlsx_tag("numFmts"))
    old = list(old_group) if old_group is not None else []
    new = list(new_group) if new_group is not None else []
    old_codes = {int(node.attrib["numFmtId"]): node.attrib["formatCode"] for node in old}
    new_codes = {int(node.attrib["numFmtId"]): node.attrib["formatCode"] for node in new}
    if len(old_codes) != len(old) or len(new_codes) != len(new):
        raise ValueError("template_number_formats_ambiguous")
    code_ids = {}
    for ident, code in old_codes.items():
        code_ids.setdefault(code, ident)
    next_id = max([163, *old_codes]) + 1
    mapping, additions = {}, []
    for ident, code in new_codes.items():
        if code not in code_ids:
            code_ids[code] = next_id
            node = ET.Element(_xlsx_tag("numFmt"))
            node.attrib.update(numFmtId=str(next_id), formatCode=code)
            additions.append(node)
            next_id += 1
        mapping[ident] = code_ids[code]
    for group_name in ("cellXfs", "cellStyleXfs"):
        original_group = source.find(_xlsx_tag(group_name))
        original_styles = list(original_group) if original_group is not None else []
        generated_group = generated.find(_xlsx_tag(group_name))
        for index, style in enumerate(generated_group if generated_group is not None else []):
            ident = int(style.get("numFmtId", "0"))
            mapped = mapping.get(ident, ident)
            if index < len(original_styles):
                original_id = int(original_styles[index].get("numFmtId", "0"))
                original_code = old_codes.get(original_id, BUILTIN_FORMATS.get(original_id))
                generated_code = new_codes.get(ident, BUILTIN_FORMATS.get(ident))
                if original_code is not None and original_code == generated_code:
                    mapped = original_id
            style.set("numFmtId", str(mapped))
    if old or additions:
        if new_group is None:
            new_group = ET.Element(_xlsx_tag("numFmts"))
            generated.insert(0, new_group)
        new_group[:] = [deepcopy(node) for node in old] + additions
        new_group.set("count", str(len(new_group)))



def _append_template_styles(parts: dict[str, bytes], workbook: Workbook) -> None:
    original = parts.get("xl/styles.xml")
    if original is None:
        raise ValueError("template_styles_required")
    try:
        source_root = ET.fromstring(original)
        if source_root.tag != _xlsx_tag("styleSheet"):
            raise ValueError("template_styles_namespace_invalid")
        generated = ET.fromstring(openpyxl_tostring(write_stylesheet(workbook)))
        _preserve_template_number_format_ids(source_root, generated)
        source = Stylesheet.from_tree(source_root)
        target = Stylesheet.from_tree(deepcopy(generated))
    except (ET.ParseError, IndexError, TypeError, ValueError, AttributeError) as exc:
        raise ValueError("template_styles_invalid") from exc
    # IndexedList can select a different, identical font/fill/border alias when
    # loading named styles. Restore original references only for equal objects.
    for group_name in ("cellStyleXfs", "cellXfs"):
        old_styles = getattr(source, group_name).xf
        new_styles = getattr(target, group_name).xf
        generated_group = generated.find(_xlsx_tag(group_name))
        for index, (old_style, new_style) in enumerate(zip(old_styles, new_styles)):
            for flag in ("pivotButton", "quotePrefix"):
                old_flag, new_flag = getattr(old_style, flag), getattr(new_style, flag)
                if old_flag in (None, False) and new_flag in (None, False):
                    setattr(new_style, flag, old_flag)
                    if old_flag is None:
                        generated_group[index].attrib.pop(flag, None)
                    else:
                        generated_group[index].set(flag, "0")
            for reference, pool in (("fontId", "fonts"), ("fillId", "fills"),
                                    ("borderId", "borders"), ("xfId", "cellStyleXfs")):
                old_id, new_id = getattr(old_style, reference), getattr(new_style, reference)
                old_pool, new_pool = getattr(source, pool), getattr(target, pool)
                if pool == "cellStyleXfs":
                    old_pool, new_pool = old_pool.xf, new_pool.xf
                if (old_id is not None and new_id is not None and old_id != new_id
                        and 0 <= old_id < len(old_pool) and 0 <= new_id < len(new_pool)
                        and old_pool[old_id] == new_pool[new_id]):
                    setattr(new_style, reference, old_id)
                    generated_group[index].set(reference, str(old_id))
    custom_formats = [item.numFmtId for item in target.numFmts.numFmt]
    if len(custom_formats) != len(set(custom_formats)):
        raise ValueError("template_number_formats_ambiguous")
    for style in [*target.cellXfs.xf, *target.cellStyleXfs.xf]:
        for reference, count in ((style.fontId, len(target.fonts)), (style.fillId, len(target.fills)),
                                 (style.borderId, len(target.borders)), (style.xfId, len(target.cellStyleXfs.xf))):
            if reference is not None and not 0 <= reference < count:
                raise ValueError("template_style_reference_invalid")
        if style.numFmtId is not None and style.numFmtId >= 164 and style.numFmtId not in custom_formats:
            raise ValueError("template_number_format_required")
    if any(style.xfId is None or not 0 <= style.xfId < len(target.cellStyleXfs.xf)
           for style in target.cellStyles.cellStyle):
        raise ValueError("template_named_style_reference_invalid")
    groups = ["numFmts", "fonts", "fills", "borders", "cellStyleXfs", "cellXfs", "cellStyles", "dxfs"]
    for name in groups:
        old, new = getattr(source, name), getattr(target, name)
        child = {"numFmts": "numFmt", "cellStyleXfs": "xf", "cellXfs": "xf", "cellStyles": "cellStyle"}.get(name)
        old = list(getattr(old, child)) if child and old is not None else list(old or [])
        new = list(getattr(new, child)) if child and new is not None else list(new or [])
        raw = _template_xml_spans(original)
        matches = [node for node in raw["children"] if node["tag"] == _xlsx_tag(name)]
        if len(matches) > 1:
            raise ValueError("template_style_group_ambiguous:" + name)
        existing = matches[0] if matches else None
        if existing is not None and (
            len(existing["children"]) != len(old)
            or int(existing["attrs"].get("count", len(old))) != len(old)
        ):
            raise ValueError("template_style_count_invalid:" + name)
        if new[:len(old)] != old or len(new) < len(old):
            raise ValueError("template_style_prefix_changed:" + name)
        if len(new) == len(old):
            continue
        generated_group = generated.find(_xlsx_tag(name))
        if generated_group is None:
            raise ValueError("template_style_group_required:" + name)
        addition = b"".join(ET.tostring(node, encoding="utf-8") for node in list(generated_group)[len(old):])
        if existing is None:
            order = groups + ["tableStyles", "colors", "extLst"]
            index = next((node["start"] for node in raw["children"]
                          if node["tag"].split("}")[-1] in order
                          and order.index(node["tag"].split("}")[-1]) > order.index(name)), raw["close_start"])
            original = _template_xml_insert(original, raw, index, ET.tostring(generated_group, encoding="utf-8"))
        else:
            original = _template_xml_insert(original, existing, existing["close_start"], addition)
            raw = _template_xml_spans(original)
            existing = next(node for node in raw["children"] if node["tag"] == _xlsx_tag(name))
            opening = _template_xml_opening(original, existing, {"count": str(len(new))})
            original = original[:existing["start"]] + opening + original[existing["open_end"]:]
    for path in _worksheet_paths_by_name(parts).values():
        sheet = ET.fromstring(parts[path])
        for node in sheet.iter():
            attribute = "style" if node.tag == _xlsx_tag("col") else "s"
            if node.tag in {_xlsx_tag("c"), _xlsx_tag("row"), _xlsx_tag("col")} and attribute in node.attrib:
                if not 0 <= int(node.attrib[attribute]) < len(target.cellXfs.xf):
                    raise ValueError("template_cell_style_reference_invalid")
    parts["xl/styles.xml"] = original



def _update_template_sheet_dimension(sheet_xml: str) -> str:
    content = sheet_xml.encode("utf-8")
    root = _template_xml_spans(content)
    data = next(node for node in root["children"] if node["tag"] == _xlsx_tag("sheetData"))
    coordinates = [cell["attrs"]["r"] for row in data["children"] if row["tag"] == _xlsx_tag("row")
                   for cell in row["children"] if cell["tag"] == _xlsx_tag("c")]
    if not coordinates:
        return sheet_xml
    bounds = [range_boundaries(coordinate) for coordinate in coordinates]
    dimension = next((node for node in root["children"] if node["tag"] == _xlsx_tag("dimension")), None)
    if dimension is not None:
        bounds.append(range_boundaries(dimension["attrs"]["ref"]))
    left, top = min(item[0] for item in bounds), min(item[1] for item in bounds)
    right, bottom = max(item[2] for item in bounds), max(item[3] for item in bounds)
    first, last = f"{get_column_letter(left)}{top}", f"{get_column_letter(right)}{bottom}"
    reference = first if first == last else first + ":" + last
    if dimension is not None:
        if dimension["attrs"].get("ref") == reference:
            return sheet_xml
        opening = _template_xml_opening(content, dimension, {"ref": reference})
        return (content[:dimension["start"]] + opening + content[dimension["open_end"]:]).decode("utf-8")
    element = ET.Element(_xlsx_tag("dimension"), {"ref": reference})
    position = next((node["start"] for node in root["children"] if node["tag"] != _xlsx_tag("sheetPr")), root["close_start"])
    return _template_xml_insert(content, root, position, ET.tostring(element, encoding="utf-8")).decode("utf-8")



def _patch_daily_delivery_evening_bottom_border_xml_text(sheet_xml: str, bottom_style_ids: set[int]) -> str:
    if not bottom_style_ids:
        return sheet_xml
    row_match = re.search(r'(<row[^>]*\br="19"[^>]*>)(?P<body>.*?)(</row>)', sheet_xml, re.DOTALL)
    if row_match is None:
        return sheet_xml
    body = row_match.group("body")
    cell_pattern = re.compile(r'<c(?P<attrs>[^>]*\br="[A-Z]+19"[^>]*)(?:/>|>.*?</c>)', re.DOTALL)
    cells: list[tuple[int, str, str, int | None]] = []
    source_styles: list[tuple[int, int]] = []
    for match in cell_pattern.finditer(body):
        attrs = match.group("attrs")
        coord_match = re.search(r'\br="([^"]+)"', attrs)
        style_match = re.search(r'\bs="([^"]+)"', attrs)
        col_idx = _cell_column_index(coord_match.group(1) if coord_match else "")
        style_id = int(style_match.group(1)) if style_match and style_match.group(1).isdigit() else None
        if col_idx is None:
            continue
        cells.append((match.start(), match.end(), attrs, col_idx, style_id))  # type: ignore[arg-type]
        if style_id in bottom_style_ids:
            source_styles.append((col_idx, int(style_id)))
    if not source_styles:
        return sheet_xml
    next_body = body
    for start, end, attrs, col_idx, style_id in reversed(cells):  # type: ignore[misc]
        if style_id in bottom_style_ids:
            continue
        nearest_style = min(source_styles, key=lambda item: abs(item[0] - col_idx))[1]
        original_cell = next_body[start:end]
        patched_attrs = _set_xml_attr_text(attrs, "s", str(nearest_style))
        patched_cell = original_cell.replace(f"<c{attrs}", f"<c{patched_attrs}", 1)
        next_body = next_body[:start] + patched_cell + next_body[end:]
    return sheet_xml[: row_match.start("body")] + next_body + sheet_xml[row_match.end("body") :]



def _xlsx_parts_from_bytes(template_bytes: bytes) -> dict[str, bytes]:
    with zipfile.ZipFile(BytesIO(template_bytes), "r") as source:
        return {name: source.read(name) for name in source.namelist()}



def _write_xlsx_parts(output_path: Path, parts: dict[str, bytes]) -> None:
    with zipfile.ZipFile(output_path, "w", zipfile.ZIP_DEFLATED) as target:
        for name, content in parts.items():
            target.writestr(name, content)



def _drop_calc_chain(parts: dict[str, bytes]) -> None:
    if "xl/calcChain.xml" not in parts:
        return
    parts.pop("xl/calcChain.xml", None)
    rels_path = "xl/_rels/workbook.xml.rels"
    if rels_path in parts:
        rels_root = ET.fromstring(parts[rels_path])
        for rel in list(rels_root.findall(_xlsx_package_rel_tag("Relationship"))):
            if str(rel.attrib.get("Target") or "").endswith("calcChain.xml"):
                rels_root.remove(rel)
        parts[rels_path] = ET.tostring(rels_root, encoding="utf-8", xml_declaration=True)
    content_types_path = "[Content_Types].xml"
    if content_types_path in parts:
        content_root = ET.fromstring(parts[content_types_path])
        for override in list(content_root.findall(_xlsx_content_type_tag("Override"))):
            if override.attrib.get("PartName") == "/xl/calcChain.xml":
                content_root.remove(override)
        parts[content_types_path] = ET.tostring(content_root, encoding="utf-8", xml_declaration=True)



def _is_delivery_static_artifact_value(value: Any) -> bool:
    if value in {"v", "V", 0, "0", "./"}:
        return True
    return False



def _remove_delivery_static_artifacts(workbook: Workbook) -> None:
    for ws in workbook.worksheets:
        for row in ws.iter_rows():
            for cell in row:
                if isinstance(cell, MergedCell):
                    continue
                if _is_delivery_static_artifact_value(cell.value):
                    cell.value = None



def _remap_copied_sheet_formula(formula: str, source_name: str, target_name: str) -> str:
    from openpyxl.formula import Tokenizer
    from openpyxl.utils.cell import quote_sheetname

    has_equals = formula.startswith("=")
    tokens = Tokenizer(formula if has_equals else "=" + formula).items
    changed = False
    for token in tokens:
        if token.type != "OPERAND" or token.subtype != "RANGE":
            continue
        qualifier, separator, address = token.value.rpartition("!")
        sheet = qualifier[1:-1].replace("''", "'") if qualifier.startswith("'") and qualifier.endswith("'") else qualifier
        if separator and sheet == source_name:
            token.value = quote_sheetname(target_name) + "!" + address
            changed = True
    if not changed:
        return formula
    return ("=" if has_equals else "") + "".join(token.value for token in tokens)



def _patch_template_package_with_workbook_values(
    workbook: Workbook,
    *,
    template_bytes: bytes,
    output_path: Path,
    min_row: int = 1,
    max_row: int | None = None,
    worksheet_sources: dict[str, str] | None = None,
    modified_worksheets: set[str] | None = None,
    sync_removed_merges: bool = False,
    header_merge_rows: tuple[int, int] | None = None,
) -> None:
    parts = _xlsx_parts_from_bytes(template_bytes)
    _drop_calc_chain(parts)
    shared_strings = _shared_strings(parts)
    bottom_style_ids = _style_ids_with_bottom_border(parts)
    workbook_root = ET.fromstring(parts["xl/workbook.xml"])
    sheet_paths = _worksheet_paths_by_name(parts)
    sheet_nodes = list(workbook_root.find(_xlsx_tag("sheets")) or [])
    if worksheet_sources is not None:
        if (set(worksheet_sources) != set(workbook.sheetnames)
                or set(worksheet_sources.values()) != set(sheet_paths)):
            raise ValueError("template_worksheet_sources_mismatch")
        original_names = set(sheet_paths)
        if not original_names.issubset(workbook.sheetnames):
            raise ValueError("template_original_worksheets_required")
        for ws in workbook.worksheets:
            if ws.title in original_names:
                if worksheet_sources[ws.title] != ws.title:
                    raise ValueError("template_original_worksheet_source_changed")
                continue
            source_name = worksheet_sources[ws.title]
            source_path = sheet_paths[source_name]
            source_xml = ET.fromstring(parts[source_path])
            if source_xml.find(_xlsx_tag("tableParts")) is not None:
                raise ValueError("template_table_worksheet_clone_unsupported")
            for row in ws.iter_rows():
                for cell in row:
                    if cell.data_type == "f" and isinstance(cell.value, str):
                        cell.value = _remap_copied_sheet_formula(cell.value, source_name, ws.title)
            new_path = f"xl/worksheets/sawa-{uuid4().hex}.xml"
            parts[new_path] = parts[source_path]
            source_rels = str(Path(source_path).parent / "_rels" / (Path(source_path).name + ".rels"))
            if source_rels in parts:
                new_rels = str(Path(new_path).parent / "_rels" / (Path(new_path).name + ".rels"))
                parts[new_rels] = parts[source_rels]
            rel_ns = "http://schemas.openxmlformats.org/package/2006/relationships"
            rel_id = "sawa-" + uuid4().hex
            rel = ET.Element(f"{{{rel_ns}}}Relationship", {
                "Id": rel_id, "Type": _XLSX_REL_NS + "/worksheet",
                "Target": new_path.removeprefix("xl/"),
            })
            rel_content = parts["xl/_rels/workbook.xml.rels"]
            rel_root = _template_xml_spans(rel_content)
            parts["xl/_rels/workbook.xml.rels"] = _template_xml_insert(
                rel_content, rel_root, rel_root["close_start"], ET.tostring(rel, encoding="utf-8"),
            )
            source_node = next(node for node in sheet_nodes if node.attrib["name"] == source_name)
            new_node = ET.Element(source_node.tag, {
                **source_node.attrib, "name": ws.title,
                "sheetId": str(max(int(node.attrib["sheetId"]) for node in sheet_nodes) + 1),
                f"{{{_XLSX_REL_NS}}}id": rel_id, "state": ws.sheet_state,
            })
            content = parts["xl/workbook.xml"]
            root = _template_xml_spans(content)
            sheets = next(node for node in root["children"] if node["tag"] == _xlsx_tag("sheets"))
            parts["xl/workbook.xml"] = _template_xml_insert(
                content, sheets, sheets["close_start"], ET.tostring(new_node, encoding="utf-8"),
            )
            content = parts["[Content_Types].xml"]
            root = _template_xml_spans(content)
            source_type = next(node for node in ET.fromstring(content)
                               if node.attrib.get("PartName") == "/" + source_path)
            new_type = ET.Element(source_type.tag, {**source_type.attrib, "PartName": "/" + new_path})
            parts["[Content_Types].xml"] = _template_xml_insert(
                content, root, root["close_start"], ET.tostring(new_type, encoding="utf-8"),
            )
            source_index = next(i for i, node in enumerate(sheet_nodes) if node.attrib["name"] == source_name)
            defined_names = workbook_root.find(_xlsx_tag("definedNames"))
            additions = []
            for name in (defined_names if defined_names is not None else []):
                if name.attrib.get("localSheetId") != str(source_index):
                    continue
                cloned = deepcopy(name)
                cloned.attrib["localSheetId"] = str(workbook.worksheets.index(ws))
                if cloned.text:
                    cloned.text = _remap_copied_sheet_formula(cloned.text, source_name, ws.title)
                additions.append(ET.tostring(cloned, encoding="utf-8"))
            if additions:
                content = parts["xl/workbook.xml"]
                root = _template_xml_spans(content)
                names = next(node for node in root["children"] if node["tag"] == _xlsx_tag("definedNames"))
                parts["xl/workbook.xml"] = _template_xml_insert(
                    content, names, names["close_start"], b"".join(additions),
                )
            sheet_nodes.append(new_node)
            sheet_paths[ws.title] = new_path
    if len(workbook.worksheets) != len(sheet_nodes):
        raise ValueError("template-preserving xlsx output cannot add or remove sheets")
    ordered_paths: list[str] = []
    workbook_xml_changed = False
    for sheet_node in sheet_nodes:
        rel_id = sheet_node.attrib.get(f"{{{_XLSX_REL_NS}}}id")
        rels_root = ET.fromstring(parts["xl/_rels/workbook.xml.rels"])
        rel_targets = {rel.attrib["Id"]: rel.attrib["Target"] for rel in rels_root}
        target = rel_targets.get(str(rel_id or ""))
        ordered_paths.append(target.lstrip("/") if target.startswith("/") else f"xl/{target}")
    for index, ws in enumerate(workbook.worksheets):
        if sheet_nodes[index].attrib.get("name") != ws.title:
            sheet_nodes[index].attrib["name"] = ws.title
            workbook_xml_changed = True
        sheet_path = sheet_paths.get(ws.title) or ordered_paths[index]
        if not sheet_path or sheet_path not in parts:
            raise ValueError(f"template-preserving xlsx output cannot add or rename sheet: {ws.title}")
        if modified_worksheets is not None and ws.title not in modified_worksheets:
            continue
        row_stop = max_row if max_row is not None else ws.max_row
        row_indices = set(range(min_row, min(ws.max_row, row_stop) + 1))
        original_root = ET.fromstring(parts[sheet_path])
        original_sheet_data = original_root.find(_xlsx_tag("sheetData"))
        if original_sheet_data is not None:
            for original_row in original_sheet_data.findall(_xlsx_tag("row")):
                original_row_idx = int(original_row.attrib.get("r", "0") or 0)
                for original_cell in original_row.findall(_xlsx_tag("c")):
                    value_node = original_cell.find(_xlsx_tag("v"))
                    inline_node = original_cell.find(_xlsx_tag("is"))
                    original_value = value_node.text if value_node is not None else None
                    if (
                        original_cell.attrib.get("t") == "s"
                        and original_value is not None
                        and str(original_value).isdigit()
                    ):
                        index = int(original_value)
                        if 0 <= index < len(shared_strings):
                            original_value = shared_strings[index]
                    if inline_node is not None:
                        text_node = inline_node.find(_xlsx_tag("t"))
                        original_value = text_node.text if text_node is not None else original_value
                    if _is_delivery_static_artifact_value(original_value):
                        row_indices.add(original_row_idx)
        sheet_xml = parts[sheet_path].decode("utf-8")
        original_cells = {cell.attrib["r"]: cell for cell in original_root.iter(_xlsx_tag("c"))}
        updates = {}
        for row_idx in sorted(row_indices):
            generated_cells = []
            for col_idx in range(1, ws.max_column + 1):
                coordinate = f"{get_column_letter(col_idx)}{row_idx}"
                cell = ws.cell(row=row_idx, column=col_idx)
                if isinstance(cell, MergedCell):
                    continue
                generated = _generated_template_cell(ws, cell)
                if coordinate not in original_cells and not len(generated) and not cell.has_style:
                    continue
                generated_cells.append(generated)
            if generated_cells:
                row_attrs = dict(ws.row_dimensions[row_idx]) if row_idx in ws.row_dimensions else {}
                updates[row_idx] = (row_attrs, generated_cells)
        sheet_xml = _replace_xml_cell_values(sheet_xml, updates)
        if sync_removed_merges:
            content = sheet_xml.encode("utf-8")
            spans = _template_xml_spans(content)
            merge_span = next((node for node in spans["children"]
                               if node["tag"] == _xlsx_tag("mergeCells")), None)
            original_merges = original_root.find(_xlsx_tag("mergeCells"))
            recorded = {node.attrib["ref"] for node in original_merges} if original_merges is not None else set()
            current = {str(merged) for merged in ws.merged_cells.ranges}
            added = current - recorded
            if added:
                from openpyxl.worksheet.cell_range import CellRange
                if (header_merge_rows is None or not 1 <= header_merge_rows[0] <= header_merge_rows[1]
                        or any((CellRange(ref).min_row, CellRange(ref).max_row) != header_merge_rows
                               or CellRange(ref).min_col != CellRange(ref).max_col for ref in added)):
                    raise ValueError("template_merge_addition_unsupported")
            if recorded != current:
                retained = deepcopy(original_merges) if original_merges is not None else ET.Element(_xlsx_tag("mergeCells"))
                for node in list(retained):
                    if node.attrib["ref"] not in current:
                        retained.remove(node)
                for ref in sorted(added):
                    ET.SubElement(retained, _xlsx_tag("mergeCell"), {"ref": ref})
                retained.set("count", str(len(retained)))
                replacement = ET.tostring(retained, encoding="utf-8") if len(retained) else b""
                if merge_span is not None:
                    content = content[:merge_span["start"]] + replacement + content[merge_span["end"]:]
                elif replacement:
                    prior = {"sheetData", "sheetCalcPr", "sheetProtection", "protectedRanges", "scenarios",
                             "autoFilter", "sortState", "dataConsolidate", "customSheetViews"}
                    index = max((node["end"] for node in spans["children"] if node["tag"].split("}")[-1] in prior), default=spans["open_end"])
                    content = _template_xml_insert(content, spans, index, replacement)
                sheet_xml = content.decode("utf-8")
        sheet_xml = _update_template_sheet_dimension(sheet_xml)
        for col_key, dim in ws.column_dimensions.items():
            col_idx = column_index_from_string(col_key)
            sheet_xml = _patch_sheet_column_width_xml_text(sheet_xml, col_idx, dim.width)
        sheet_xml = _patch_daily_delivery_evening_bottom_border_xml_text(sheet_xml, bottom_style_ids)
        parts[sheet_path] = sheet_xml.encode("utf-8")
    if workbook_xml_changed:
        content = parts["xl/workbook.xml"]
        root = _template_xml_spans(content)
        sheets = next(node for node in root["children"] if node["tag"] == _xlsx_tag("sheets"))
        nodes = [node for node in sheets["children"] if node["tag"] == _xlsx_tag("sheet")]
        for node, ws in reversed(list(zip(nodes, workbook.worksheets, strict=True))):
            opening = _template_xml_opening(content, node, {"name": ws.title})
            content = content[:node["start"]] + opening + content[node["open_end"]:]
        parts["xl/workbook.xml"] = content
    _append_template_styles(parts, workbook)
    _write_xlsx_parts(output_path, parts)



def _save_reference_daily_delivery_workbook_preserving_template_package(
    workbook: Workbook,
    output_path: Path,
) -> None:
    workbook.save(output_path)
