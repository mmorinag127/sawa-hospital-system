from copy import deepcopy

from fastapi import HTTPException
from sqlalchemy import func, select, tuple_, update

from src.models.school_lunch import Ingredient
from src.models.shared_menu import SharedMenu, SharedMenuAdoption, SharedMenuRevision, SharedMenuVocabulary
from src.shared_menu_catalog_keys import catalog_search_text, menu_identity, menu_identity_key
from src.schemas.menu_process import ProcessDocument, material_flow
from src.services import menu_process_service as process
from src.services.menu_process_route_service import options as route_options


def revision_data(revision):
    from src.services.shared_menu_review import review_summary
    return {
        'id': revision.id, 'number': revision.number,
        'parent_revision_id': revision.parent_revision_id, 'status': revision.status,
        'source_month': revision.source_month, 'provenance': revision.provenance,
        'document': revision.document, 'pattern_associations': revision.pattern_associations,
        'change_note': revision.change_note,
        'ingredient_count': len(revision.document['ingredients']),
        'step_count': len(revision.document['steps']),
        'created_at': revision.created_at.isoformat(),
        **review_summary(revision.provenance),
    }


def data(menu, revision):
    return {'id': menu.id, 'name': menu.name, 'version': menu.version,
            'latest_revision': revision_data(revision)}


def list_(session, query, month, summary=False, *, limit=100, after_name=None, after_id=None, status=None):
    limit = max(1, min(limit, 100))
    if summary:
        statement = select(
            SharedMenu.id, SharedMenu.name, SharedMenu.version,
            SharedMenuRevision.id.label('revision_id'), SharedMenuRevision.number,
            SharedMenuRevision.status, SharedMenuRevision.source_month,
            SharedMenuRevision.ingredient_count, SharedMenuRevision.step_count,
            SharedMenuRevision.question_count, SharedMenuRevision.unanswered_count,
        )
    else:
        statement = select(SharedMenu, SharedMenuRevision)
    statement = statement.join(
        SharedMenuRevision, SharedMenu.head_revision_id == SharedMenuRevision.id
    ).order_by(SharedMenu.name, SharedMenu.id)
    if query:
        statement = statement.where(SharedMenu.search_name.contains(catalog_search_text(query), autoescape=True))
    if month:
        statement = statement.where(SharedMenuRevision.source_month == month)
    if status:
        statement = statement.where(SharedMenuRevision.status == status)
    total = session.scalar(select(func.count()).select_from(statement.order_by(None).subquery()))
    if (after_name is None) != (after_id is None):
        raise HTTPException(422, '共有献立のカーソルが不完全です')
    if after_name is not None:
        statement = statement.where(tuple_(SharedMenu.name, SharedMenu.id) > tuple_(after_name, after_id))
    statement = statement.limit(limit + 1)
    if summary:
        rows = session.execute(statement).all()
        cursor = {'name': rows[limit - 1].name, 'id': rows[limit - 1].id} if len(rows) > limit else None
        return {'items': [
            {'id': row.id, 'name': row.name, 'version': row.version, 'latest_revision': {
                'id': row.revision_id, 'number': row.number, 'status': row.status,
                'source_month': row.source_month, 'ingredient_count': row.ingredient_count,
                'step_count': row.step_count, 'question_count': row.question_count,
                'unanswered_count': row.unanswered_count,
            }} for row in rows[:limit]
        ], 'total': total, 'next_cursor': cursor}
    items = []
    rows = session.execute(statement).all()
    for menu, revision in rows[:limit]:
        item = data(menu, revision)
        items.append(item)
    last = rows[limit - 1][0] if len(rows) > limit else None
    return {'items': items, 'total': total, 'next_cursor': {'name': last.name, 'id': last.id} if last else None}


def get(session, shared_menu_id):
    menu = session.get(SharedMenu, shared_menu_id)
    if not menu:
        raise HTTPException(404, '共有献立が見つかりません')
    page = revision_page(session, shared_menu_id)
    return {**data(menu, session.get(SharedMenuRevision, menu.head_revision_id)),
            'revisions': page['items'], 'revision_count': page['total'],
            'revisions_before': page['next_before']}


def revision_page(session, shared_menu_id, *, before_number=None, limit=25):
    limit = max(1, min(limit, 100))
    predicate = SharedMenuRevision.shared_menu_id == shared_menu_id
    statement = select(SharedMenuRevision.id, SharedMenuRevision.number, SharedMenuRevision.status,
        SharedMenuRevision.source_month, SharedMenuRevision.ingredient_count, SharedMenuRevision.step_count,
        SharedMenuRevision.question_count, SharedMenuRevision.unanswered_count,
        SharedMenuRevision.change_note, SharedMenuRevision.created_at).where(predicate)
    if before_number is not None:
        statement = statement.where(SharedMenuRevision.number < before_number)
    rows = session.execute(statement.order_by(SharedMenuRevision.number.desc()).limit(limit + 1)).mappings().all()
    items = [{**row, 'created_at': row['created_at'].isoformat()} for row in rows[:limit]]
    total = session.scalar(select(func.count()).select_from(SharedMenuRevision).where(predicate))
    return {'items': items, 'total': total,
            'next_before': items[-1]['number'] if len(rows) > limit else None}


def get_revision(session, shared_menu_id, revision_id):
    row = session.scalar(select(SharedMenuRevision).where(
        SharedMenuRevision.shared_menu_id == shared_menu_id, SharedMenuRevision.id == revision_id,
    ))
    if row is None:
        raise HTTPException(404, '共有献立の指定版が見つかりません')
    return revision_data(row)


def daily_draft(session, menu):
    """Offer a unique matching catalog pattern, without adopting or saving it.

    Names and the complete ordered material list must agree. Multiple matching
    recipes remain an operator choice; no first-candidate selection is allowed.
    """
    expected = process.seed(menu)['ingredients']
    names = [menu_identity(item['name']) for item in expected]
    matches = []
    for catalog, revision in session.execute(select(SharedMenu, SharedMenuRevision).join(
            SharedMenuRevision, SharedMenu.head_revision_id == SharedMenuRevision.id)
            .where(SharedMenu.name_identity == menu_identity_key(menu.name))).all():
        if (menu_identity(catalog.name) == menu_identity(menu.name)
                and [menu_identity(item['name']) for item in revision.document['ingredients']] == names
                and revision.document['steps']):
            matches.append(revision)
    if len(matches) != 1:
        return None
    source = matches[0]
    mapping = {old['id']: new['id'] for old, new in zip(source.document['ingredients'], expected)}
    return adoption_document(menu, source, mapping)


def adoption_document(menu, source, mapping):
    """Shared material remapping for an unsaved suggestion and explicit adoption."""
    document = deepcopy(source.document)
    expected = process.seed(menu)['ingredients']
    source_ids = {ingredient['id'] for ingredient in document['ingredients']}
    expected_ids = {ingredient['id'] for ingredient in expected}
    if (set(mapping) != source_ids or set(mapping.values()) != expected_ids
            or len(set(mapping.values())) != len(mapping)):
        raise HTTPException(422, '共有献立と日次材料を全て明示対応してください')
    for step in document['steps']:
        step.pop('execution', None)
        for item in step['inputs']:
            if item.get('ingredient_id'):
                item['ingredient_id'] = mapping[item['ingredient_id']]
        for output in step.get('outputs', []):
            if output.get('ingredient_ids') is not None:
                output['ingredient_ids'] = [mapping[item] for item in output['ingredient_ids']]
    settings = {mapping[item['id']]: {key: deepcopy(item[key])
                for key in ('state', 'supply', 'drawing') if item.get(key) is not None}
                for item in document['ingredients']}
    document['ingredients'] = [{**deepcopy(item), **settings[item['id']]} for item in expected]
    document['shared_menu_source'] = {'revision_id': source.id, 'material_mapping': mapping}
    return document


def editor_options(session):
    templates = route_options()['templates']
    operations, documented_names = set(), set()
    for kind, value in session.execute(select(SharedMenuVocabulary.kind, SharedMenuVocabulary.value)):
        (operations if kind == 'operation' else documented_names).add(value)
    ingredients = [{'id': ingredient.id, 'name': ingredient.name,
                    'category': ingredient.category, 'stock_unit': ingredient.stock_unit,
                    'order_unit': ingredient.order_unit}
                   for ingredient in session.scalars(select(Ingredient).order_by(
                       Ingredient.name, Ingredient.id)).all()]
    known_names = {ingredient['name'] for ingredient in ingredients}
    ingredients.extend({'id': None, 'name': name, 'category': None,
                        'stock_unit': None, 'order_unit': None}
                       for name in sorted(documented_names - known_names))
    return {'templates': templates, 'operations': sorted(operations), 'ingredients': ingredients}


def _equipment_by_template():
    return {template['template_id']: {item['id']: item for item in template['equipment']}
            for template in route_options()['templates']}


def _validate_equipment(document, *, confirmed, require_ids=True):
    config = document.get('route_config') or {}
    template_id = config.get('template_id')
    actual_equipment = [equipment for step in document['steps'] for equipment in ([p['equipment'] for p in step['daily_work']['placements']] if step.get('daily_work') else [step['equipment']])]
    has_equipment = any(equipment.get('id') for equipment in actual_equipment)
    if confirmed and not template_id:
        raise HTTPException(422, '確認済みにするには厨房図面を選択してください')
    if has_equipment and not template_id:
        raise HTTPException(422, '設備を指定するには厨房図面を選択してください')
    if not template_id:
        return
    inventory = _equipment_by_template().get(template_id)
    if inventory is None:
        raise HTTPException(422, '厨房図面が登録されていません')
    materials, _ = material_flow(document)
    names = {food['id']: food['name'] for food in document['ingredients']}
    errors = []
    equipment_steps = [(number, step, equipment)
                       for number, step in enumerate(document['steps'], 1)
                       for equipment in ([p['equipment'] for p in step['daily_work']['placements']]
                                         if step.get('daily_work') else [step['equipment']])]
    for number, step, equipment in equipment_steps:
        kind, equipment_id = equipment.get('type'), equipment.get('id')
        problem = None
        if equipment_id and not kind:
            problem = '選択した場所の設備種類を選び直してください'
        elif confirmed and not kind:
            problem = '使う設備の種類を選んでください（具体的な場所は当日選択にできます）'
        elif confirmed and require_ids and not equipment_id:
            problem = '当日使う具体的な場所を選んでください'
        elif equipment_id:
            selected = inventory.get(equipment_id)
            if selected is None or selected['type'] != kind:
                problem = '選択した場所が厨房図面または設備種類と一致しません。場所を選び直してください'
        if problem:
            foods = '・'.join(names[mid] for mid in materials.get(step['id'], []) if mid in names)
            errors.append(f"作業{number}：{foods or '食材未設定'}／{step.get('operation') or '作業未設定'} — {problem}")
    if errors:
        raise HTTPException(422, '\n'.join(errors))


def validate(body):
    from src.services.shared_menu_review import validate_review
    validate_review(body.provenance, confirmed=body.status == 'confirmed')
    document = body.document.model_dump(exclude_none=False)
    if document.get('daily_work_source') or any(s.get('daily_work') for s in document['steps']):
        raise HTTPException(422, '当日の一緒・別々の回答や使用設備は共有献立に保存できません')
    review = body.provenance.get('pattern_review') or {}
    exempt = (review.get('handling') == 'school_direct' and not document['steps']
              and all((m.get('drawing') or {}).get('mode') == 'annotation'
                      for m in document['ingredients']))
    if document.get('pattern_applications'):
        raise HTTPException(422, '日次パターン採用記録は共有献立に保存できません')
    if document.get('shared_menu_source') is not None:
        raise HTTPException(422, '日次共有献立出典は共有献立に保存できません')
    if any(step.get('execution') is not None for step in document['steps']):
        raise HTTPException(422, '日次実績executionは共有献立に保存できません')
    # A shared standard may leave the individual equipment as a daily choice,
    # regardless of whether it was imported with review metadata or user-created.
    # Daily confirmation still uses _validate_equipment's strict default.
    _validate_equipment(document, confirmed=body.status == 'confirmed' and not exempt, require_ids=False)
    if body.status == 'confirmed' and not exempt:
        try:
            body.document.check_confirmable(require_equipment_ids=False)
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from exc
    if body.status == 'confirmed' and exempt and any(
            m['drawing'].get('status') != 'user-confirmed' for m in document['ingredients']):
        raise HTTPException(422, '学校直納の対象外設定を確認してください')
    return document


def create(session, body):
    if body.expected_version != 0:
        raise HTTPException(422, '新規共有献立のexpected_versionは0です')
    document = validate(body)
    menu = SharedMenu(name=body.name, version=1)
    session.add(menu)
    session.flush()
    revision = SharedMenuRevision(shared_menu_id=menu.id, number=1, status=body.status,
                                  source_month=body.source_month, provenance=body.provenance,
                                  document=document, pattern_associations=body.pattern_associations,
                                  change_note=body.change_note)
    session.add(revision)
    session.flush()
    menu.head_revision_id = revision.id
    return data(menu, revision)


def revise(session, shared_menu_id, body):
    menu = session.get(SharedMenu, shared_menu_id)
    if not menu:
        raise HTTPException(404, '共有献立が見つかりません')
    if menu.version != body.expected_version:
        raise HTTPException(409, '共有献立が更新されています')
    previous = session.get(SharedMenuRevision, menu.head_revision_id)
    from src.services.shared_menu_review import preserve_questions
    preserve_questions(previous.provenance, body.provenance)
    document = validate(body)
    changed = session.execute(update(SharedMenu).where(
        SharedMenu.id == shared_menu_id, SharedMenu.version == body.expected_version
    ).values(version=body.expected_version + 1))
    if changed.rowcount != 1:
        raise HTTPException(409, '共有献立が同時に更新されています')
    revision = SharedMenuRevision(shared_menu_id=shared_menu_id,
                                  number=body.expected_version + 1,
                                  parent_revision_id=previous.id, status=body.status,
                                  source_month=body.source_month, provenance=body.provenance,
                                  document=document, pattern_associations=body.pattern_associations,
                                  change_note=body.change_note)
    session.add(revision)
    session.flush()
    session.execute(update(SharedMenu).where(SharedMenu.id == shared_menu_id).values(
        name=body.name, name_identity=menu_identity_key(body.name), search_name=catalog_search_text(body.name), head_revision_id=revision.id))
    session.flush()
    session.expire(menu)
    return data(session.get(SharedMenu, shared_menu_id), revision)


@process.mutation_operation
def adopt(session, menu_id, body):
    process.lock_menu(session, menu_id, body.expected_menu_version)
    menu, binding, recipe, _ = process.state(session, menu_id)
    if (menu.version != body.expected_menu_version
            or (binding.version if binding else 0) != body.expected_binding_version
            or (recipe.version if recipe else 0) != body.expected_recipe_revision):
        process.conflict()
    source = session.get(SharedMenuRevision, body.shared_menu_revision_id)
    if not source:
        raise HTTPException(404, '共有献立改訂が見つかりません')
    document = adoption_document(menu, source, body.material_mapping)
    request = type('AdoptionRequest', (), {
        'menu_version': body.expected_menu_version,
        'expected_version': body.expected_binding_version,
        'expected_recipe_revision': body.expected_recipe_revision,
        'scope': 'day', 'status': 'draft',
        'document': ProcessDocument.model_validate(document), 'change_note': body.change_note,
    })()
    result = process._save_locked(session, menu_id, request, 'operator', shared_adoption=True)
    return {**result, 'shared_menu_source_revision_id': source.id}
