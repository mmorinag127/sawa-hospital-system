"""Run import isolation in a fresh process, without preloaded business modules."""
import os
import subprocess
import sys


def test_portal_import_is_lightweight(tmp_path):
    code = """
import sys
from src.portal_entrypoint import app
assert app.title == 'Sawa Portal Auth Service'
assert all(r.path == '/health' or r.path.startswith('/portal/') for r in app.routes)
assert not any(m == 'src.main' or m.startswith(('yomitoku', 'torch', 'openpyxl', 'src.models.', 'src.services.ingest')) for m in sys.modules)
"""
    env = {k: v for k, v in os.environ.items() if not k.startswith('DB_') and k not in {'DATABASE_URL','ALEMBIC_DB_URI'}}
    env['DB_URI'] = f'sqlite:///{tmp_path}/portal.sqlite'
    subprocess.run([sys.executable, '-c', code], env=env, check=True, capture_output=True)
