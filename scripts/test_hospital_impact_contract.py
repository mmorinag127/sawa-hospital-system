"""Small isolated history and impact runs, invoked by the serial contract batch."""
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from infra.ci import impact_history as history


@pytest.fixture
def signed(tmp_path, monkeypatch):
    key = tmp_path / 'test.pem'
    subprocess.run(['openssl', 'ecparam', '-name', 'prime256v1', '-genkey', '-noout', '-out', str(key)], check=True)
    key.chmod(0o600)
    monkeypatch.setenv('SAWA_LOCAL_TEST_SIGNING_KEY', str(key))
    monkeypatch.setenv('SAWA_LOCAL_TEST_PUBLIC_KEY', subprocess.check_output(
        ['openssl', 'pkey', '-in', str(key), '-pubout'], text=True))
    return tmp_path / 'inputs.json'


@pytest.mark.parametrize('delta', [-1, 0, 1])
def test_utf8_limit(signed, delta):
    size = history.LIMIT + delta
    with signed.open('wb') as stream:
        stream.truncate(size)
    if delta > 0:
        with pytest.raises(ValueError):
            history.bounded(signed)
    else:
        assert len(history.bounded(signed)) == size


def test_generation_integrity_and_interrupted_publish(signed, monkeypatch):
    monkeypatch.setattr(history, 'LIMIT', 1024)
    data = dict(tests={str(i): {'text': '献' * 200} for i in range(2)}, global_inputs={}, input_sets={})
    history.publish(signed, data)
    index = history.read(signed)
    assert len(index['parts']) == 2
    assert index['tests'] == data['tests']
    with pytest.raises(OverflowError):
        history.publish(signed, dict(data, tests={'case': '献' * 350}))
    assert history.read(signed) == index
    with monkeypatch.context() as patch:
        def interrupt(*args):
            raise InterruptedError
        patch.setattr(os, 'replace', interrupt)
        with pytest.raises(InterruptedError):
            history.publish(signed, data)
    assert history.read(signed) == index
    part = signed.parent / (index['generation'] + '-0.jsonl')
    part.write_bytes(b'x' * part.stat().st_size)
    with pytest.raises(ValueError):
        history.read(signed)
    part.unlink()
    with pytest.raises(FileNotFoundError):
        history.read(signed)
    envelope = json.loads(signed.read_text())
    envelope['payload']['parts'] = []
    signed.write_text(json.dumps(envelope))
    with pytest.raises(ValueError):
        history.read(signed)
    signed.write_text('{"schema":2}')
    with pytest.raises(ValueError):
        history.read(signed)


def test_impact_selection_partition(signed):
    root = signed.parent / 'project'
    root.mkdir()
    state = root / '.impact'
    repo = Path(__file__).resolve().parents[1]
    (root / 'test_cases.py').write_text("""
import os, pytest
def test_ok(): pass
def test_unknown(): os.getenv('UNKNOWN_UNDECLARED_INPUT')
def test_flag(): os.getenv('NEXT_PUBLIC_SAWA_ASSISTANT_TRIAL_ENABLED')
def test_skip(): pytest.skip('requires unavailable fixture')
""")
    subprocess.run(['git', 'init', '-q'], cwd=root, check=True)
    subprocess.run(['git', 'add', 'test_cases.py'], cwd=root, check=True)
    env = dict(os.environ, PYTHONPATH=os.pathsep.join(map(str, (repo / 'infra/ci', repo))),
               SAWA_IMPACT_ROOT=str(root), SAWA_IMPACT_STATE=str(state), SAWA_IMPACT_FULL='0',
               TESTMON_DATAFILE=str(state / 'testmon.sqlite'), PYTEST_DISABLE_PLUGIN_AUTOLOAD='1')
    env.pop('NEXT_PUBLIC_SAWA_ASSISTANT_TRIAL_ENABLED', None)

    def run(**changes):
        env.update(changes)
        subprocess.run([sys.executable, '-m', 'pytest', '-p', 'pytest_impact', '-p', 'pytest-testmon',
                        '--testmon', '-q', 'test_cases.py'], cwd=root, env=env, check=True)
        result = json.loads((state / 'selection.json').read_text())
        ids = [node for key in ('executed', 'reused', 'skipped', 'unrun') for node in result[key]]
        assert len(ids) == len(set(ids)) == 4
        assert result['skipped'] == ['test_cases.py::test_skip']
        assert 'unavailable fixture' in result['skip_reasons'][result['skipped'][0]]
        return result

    run(O='one')
    assert set(run(O='two')['reused']) == {'test_cases.py::test_ok', 'test_cases.py::test_flag'}
    assert run(NEXT_PUBLIC_SAWA_ASSISTANT_TRIAL_ENABLED='')['reused'] == ['test_cases.py::test_ok']
    assert run(BUSINESS_OPTION='different')['full']
    assert run(SAWA_IMPACT_FULL='1')['full']
