"""Immutable UTF-8 partitions with a single signed publication point."""
import hashlib
import json
import os
import tempfile
import uuid

from scripts.local_receipt_signing import sign, verify_signed

LIMIT = 64 * 1024 * 1024


def encode(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(',', ':')).encode()


def bounded(path):
    if path.is_symlink() or path.stat().st_size > LIMIT:
        raise ValueError('invalid history size')
    with path.open('rb') as stream:
        data = stream.read(LIMIT + 1)
    if len(data) > LIMIT:
        raise ValueError('oversized history')
    return data


def publish(path, payload):
    generation = uuid.uuid4().hex
    parts = []
    block = bytearray()
    count = 0

    def flush():
        nonlocal count
        if not count:
            return
        target = path.parent / f'{generation}-{len(parts)}.jsonl'
        with target.open('xb') as stream:
            stream.write(block)
            stream.flush()
            os.fsync(stream.fileno())
        parts.append([len(block), count, hashlib.sha256(block).hexdigest()])
        block.clear()
        count = 0

    groups = ('global_inputs', 'input_sets', 'tests')
    for group in groups:
        for key, value in sorted(payload[group].items()):
            line = encode([group, key, value]) + b'\n'
            if len(line) > LIMIT:
                raise OverflowError('oversized history record')
            if len(block) + len(line) > LIMIT:
                flush()
            block.extend(line)
            count += 1
    flush()
    index = {k: v for k, v in payload.items() if k not in groups}
    index.update(generation=generation, parts=parts, counts={g: len(payload[g]) for g in groups})
    data = encode(sign(index))
    if len(data) > LIMIT:
        raise OverflowError('oversized history index')
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as stream:
        stream.write(data)
        stream.flush()
        os.fsync(stream.fileno())
    os.replace(stream.name, path)


def read(path):
    envelope = json.loads(bounded(path))
    if not isinstance(envelope, dict) or not isinstance(envelope.get('payload'), dict):
        raise ValueError('unsigned or legacy history')
    index = verify_signed(envelope)
    generation = index['generation']
    if uuid.UUID(hex=generation).hex != generation:
        raise ValueError('invalid generation')
    groups = {key: {} for key in ('global_inputs', 'input_sets', 'tests')}
    previous = None
    for number, (size, count, digest) in enumerate(index['parts']):
        block = bounded(path.parent / f'{generation}-{number}.jsonl')
        if len(block) != size or hashlib.sha256(block).hexdigest() != digest or block.count(b'\n') != count:
            raise ValueError('invalid history partition')
        for line in block.split(b'\n')[:-1]:
            group, key, value = json.loads(line)
            if not isinstance(key, str) or previous is not None and (group, key) <= previous:
                raise ValueError('unordered or duplicate history record')
            previous = group, key
            groups[group][key] = value
    if index['counts'] != {g: len(v) for g, v in groups.items()}:
        raise ValueError('incomplete history')
    for entry in groups['tests'].values():
        for field in ('collection_sets', 'input_sets'):
            refs = entry.get(field, [])
            if len(refs) != len(set(refs)) or not set(refs) <= groups['input_sets'].keys():
                raise ValueError('invalid shared input references')
    return {**index, **groups}
