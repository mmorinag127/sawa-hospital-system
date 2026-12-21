"""Reviewed staging behavior groups, independent of a warm coverage database."""
import ast
from collections import defaultdict
import json
from pathlib import Path


def direct_imports(root):
    """Supplement reviewed groups. Import absence is never permission to omit a group."""
    index = defaultdict(set)
    for file in sorted((root / 'backend/tests').rglob('test_*.py')):
        if file.is_symlink() or not file.resolve().is_relative_to(root.resolve()):
            raise ValueError('Untrusted test path: ' + str(file))
        tree = ast.parse(file.read_bytes(), filename=str(file))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                names = [alias.name for alias in node.names]
            elif isinstance(node, ast.ImportFrom) and not node.level and node.module:
                names = [node.module, *(node.module + '.' + alias.name for alias in node.names)]
            else:
                continue
            for name in names:
                if name.startswith('src.'):
                    stem = 'backend/' + name.replace('.', '/')
                    for suffix in ('.py', '/__init__.py'):
                        index[stem + suffix].add(file.relative_to(root).as_posix())
    return index


ORDER_SOURCE = 'backend/src/services/order_serialization_service.py'


def amount_body_only(before, after):
    """Only discount a reviewed function body. Keep decorators, signature and siblings."""
    def boundary(source):
        tree = ast.parse(source)
        candidates = [node for node in tree.body if isinstance(node, ast.FunctionDef)
                      and node.name == '_resolve_menu_amounts']
        if len(candidates) != 1:
            return None
        fn = candidates[0]
        lines = source.splitlines(keepends=True)
        start = fn.body[0].lineno - 1
        if start <= fn.lineno - 1:
            return None
        return lines[:start], lines[fn.end_lineno:]
    try:
        old = boundary(before)
        return old is not None and before != after and old == boundary(after)
    except (SyntaxError, ValueError):
        return False


def select_modules(root, changed, retained=(), *, release=False, import_index=None, order_versions=None):
    definition = root / 'infra/ci/staging_backend_scope.json'
    config = json.loads(definition.read_text())
    if config.get('version') != 2:
        raise ValueError('Unsupported staging backend scope')
    groups, sources = config['groups'], config['sources']
    staging = config.get('staging_only_sources', {})
    if sources.keys() & staging.keys():
        raise ValueError('Ambiguous staging source')
    sources = {**sources, **staging}
    source_targets = config.get('targets_by_source', {})
    if (not isinstance(source_targets, dict) or not source_targets.keys() <= sources.keys()
            or any(sources[path] == ['*'] or not isinstance(targets, list) or not targets
                   or any(not isinstance(target, str) for target in targets)
                   for path, targets in source_targets.items())):
        raise ValueError('Invalid reviewed source-specific targets')
    changed = tuple(changed)
    local = config.get('reviewed_local_targets', {})
    if not isinstance(local, dict) or any(
            path not in sources or sources[path] == ['*'] or not isinstance(items, list)
            or not items or not all(isinstance(item, str) for item in items)
            for path, items in local.items()):
        raise ValueError('Invalid reviewed local targets')
    replace = set(config.get('replace_groups_locally', []))
    if not replace <= local.keys():
        raise ValueError('Missing local replacement targets')
    # Only reviewed local changes may replace the broad default with sentinel cases.
    narrow = not release and bool(changed) and all(path in local for path in changed)
    smoke = config.get('no_backend_changes') if not changed or narrow else None
    amount_only = (narrow and changed == (ORDER_SOURCE,) and order_versions is not None
                   and amount_body_only(*order_versions))
    names = set() if smoke else set(config['always'])
    direct_targets = set(smoke or [])
    unknown = []
    changed_tests = set()
    for path in changed:
        if path.startswith('backend/tests/') and path.endswith('.py'):
            if not (root / path).is_file():
                raise ValueError('Review removed test coverage before running: ' + path)
            if Path(path).name.startswith('test_') and (root / path).is_file():
                changed_tests.add(path)
            elif (root / path).is_file():
                # Shared test fixtures can affect every maintained behavior group.
                names.update(groups)
        elif path.startswith('backend/'):
            if path in sources:
                direct_targets.update(local.get(path, ()))
                if amount_only:
                    direct_targets.update(config['amount_read_targets'])
                    continue
                if narrow and path in replace:
                    continue
                if path in source_targets:
                    direct_targets.update(source_targets[path])
                else:
                    names.update(groups if sources[path] == ['*'] else sources[path])
            elif not path.startswith('backend/docs/'):
                unknown.append(path)
    if unknown:
        raise ValueError('Map backend changes to behavior tests before running: ' + ', '.join(sorted(unknown)))
    imported = set()
    if any(path.startswith('backend/src/') and path.endswith('.py') for path in changed):
        index = direct_imports(root) if import_index is None else import_index
        for path in changed:
            imported.update(index.get(path, ()))
    if not names <= groups.keys():
        raise ValueError('Unknown staging behavior group')
    targets = {module for name in names for module in groups[name]} | changed_tests | direct_targets | imported | set(retained)
    if any(not isinstance(target, str) for target in targets):
        raise ValueError('Invalid staging behavior test target')
    whole_modules = {target for target in targets if isinstance(target, str) and '::' not in target}
    modules = sorted(target for target in targets if not isinstance(target, str)
                     or '::' not in target or target.split('::', 1)[0] not in whole_modules)
    if not modules or any(not isinstance(module, str) or not module.startswith('backend/tests/')
                          or '..' in Path(module.split('::', 1)[0]).parts
                          or not module.split('::', 1)[0].endswith('.py')
                          or any(not part or '\x00' in part or '\n' in part for part in module.split('::')[1:])
                          or not (root / module.split('::', 1)[0]).is_file() for module in modules):
        raise ValueError('Missing or invalid staging behavior test module')
    return {'kind': 'reviewed-staging-behaviors', 'groups': sorted(names), 'modules': modules,
            'changed_tests': sorted(changed_tests), 'narrow_local': narrow, 'amount_body_only': amount_only, 'definition': str(definition.relative_to(root)),
            'direct_targets': sorted(direct_targets), 'direct_imports': sorted(imported),
            'outside_scope': 'Extended tests are not executed, reused, or claimed as passed; use full explicitly.'}
