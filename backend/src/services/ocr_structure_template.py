"""Bounded worker-local cache of form rendering, never of incoming FAX images."""
from collections import OrderedDict
from copy import deepcopy
from hashlib import sha256
from pathlib import Path
from threading import Lock

from src.services import computation_cache, master_order_form_template_service as forms
from src.services import workbook_pdf_renderer as renderer


_templates = OrderedDict()
_lock = Lock()


def _identity(facility, week, entries, sheet, width, height):
    fonts = []
    for path in map(Path, renderer._DEFAULT_FONT_PATHS):
        if path.is_file():
            stat = path.stat()
            fonts.append((str(path), stat.st_ino, stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns))
    master = sha256(forms.MASTER_TEMPLATE_PATH.read_bytes()).hexdigest()
    return computation_cache.identity("ocr-template/v1", sheet,
                                      [facility, week, entries, width, height, master, fonts])["version"]


def prepare(xlsx, pdf, facility, week, entries, sheet, width, height, build):
    def identity():
        return _identity(facility, week, entries, sheet, width, height)

    key = identity()
    with _lock:
        cached = _templates.get(key)
        if cached:
            _templates.move_to_end(key)
    if cached:
        workbook, rendered, geometry = cached
        xlsx.write_bytes(workbook)
        pdf.write_bytes(rendered)
        return deepcopy(geometry)

    geometry = build()
    workbook, rendered = xlsx.read_bytes(), pdf.read_bytes()
    if len(workbook) + len(rendered) <= 4 * 1024 * 1024 and identity() == key:
        with _lock:
            _templates[key] = (workbook, rendered, deepcopy(geometry))
            if len(_templates) > 4:
                _templates.popitem(last=False)
    return geometry
