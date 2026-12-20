"""Operator-facing facts only. Never display raw upstream errors or guessed values."""
import json

FIELDS = {'qty_per_serving': '1人前数量', 'unit_type': '単位', 'menu_identity': '献立の対応',
          'date': '日付', 'daypart': '食事帯', 'menu_name': '献立名', 'diet_type': '食種',
          'quantity': '注文数量', 'candidate_line': '注文行', 'candidate_lines': '注文行'}


def context(*values):
    return ' / '.join(str(v) for v in values if isinstance(v, (str, int)) and v != '')


def fax_guidance(items):
    issues = {}
    for item in items:
        if not isinstance(item, dict):
            continue
        order = context(item.get('order_id') or item.get('original'))
        validation = item.get('validation') or {}
        detail = validation.get('detail', {}) if isinstance(validation, dict) else {}
        if isinstance(detail, str):
            try:
                detail = json.loads(detail)
            except ValueError:
                detail = {}
        if isinstance(detail, dict):
            detail = detail.get('detail', detail)
        detail = detail if isinstance(detail, dict) else {}
        menu = item.get('menu_amount_resolution') or detail.get('menu_amount_resolution')
        quantity = item.get('quantity_review') or detail.get('materialization')
        if not isinstance(menu, dict):
            menu = None
        if not isinstance(quantity, dict):
            quantity = None
        if menu is not None or detail.get('error') == 'menu_amount_unresolved':
            for line in (menu or {}).get('affected_lines') or [{}]:
                if not isinstance(line, dict):
                    continue
                fields = [FIELDS[key] for key in line.get('unresolved_fields') or [] if isinstance(key, str) and key in FIELDS]
                label = context(order, line.get('date'), line.get('daypart'), line.get('parent_menu_name'),
                                line.get('menu_name'), line.get('diet_type'), line.get('area_id'))
                kind = 'garnish' if line.get('is_garnish') else 'menu'
                issues[kind, label, '・'.join(fields) or '1人前数量・単位の確認'] = None
        elif isinstance(quantity, dict) or detail.get('error') == 'sheet_quantity_review_required':
            for cell in (quantity or {}).get('cell_issues') or [{}]:
                if not isinstance(cell, dict):
                    continue
                index = cell.get('row_index')
                label = context(order, cell.get('date_mmdd'), cell.get('daypart'), cell.get('menu'),
                                f'{index + 1}行目' if type(index) is int else '', cell.get('label'))
                issues['quantity', label, '数量が未確定です'] = None
        else:
            step = {'hospital_save_sheet':'シート保存', 'hospital_bag_order':'袋詰め',
                    'hospital_confirm_order':'注文確定'}.get(item.get('operation'), '注文処理')
            issues['validation', order, step + 'で入力内容を確認できませんでした'] = None
    return [{'kind': kind, 'target': target, 'reason': reason} for kind, target, reason in issues]


def registration_names(items):
    """Only missing side dishes can be resolved by creating a garnish master."""
    names = {}
    for item in items:
        resolution = item.get('menu_amount_resolution') or {}
        for line in resolution.get('affected_lines') or []:
            name = line.get('menu_name')
            if (line.get('is_garnish') is True and isinstance(name, str) and name.strip()
                    and set(line.get('unresolved_fields') or []) == {'qty_per_serving', 'unit_type'}):
                names[name.strip()] = None
    return list(names)


def current_block(store, ident):
    support = store.latest_event(ident, 'business_support')
    if not support or support['payload'].get('class') != 'BusinessInputRequired':
        return None
    blocked = store.latest_event(ident, 'fax_completion_blocked')
    return blocked if blocked and blocked['id'] < support['id'] else None
