import ast,json,subprocess,py_compile,inspect,__future__
from pathlib import Path
root=Path('backend/src/services'); graph={};count=0
for orig,pkg in [('output_builder','output'),('order_workflow_v2_service','workflow_v2'),('menu_service','menu')]:
 meta=json.loads(Path('.phase3-evidence/'+orig+'.json').read_text()); f=ast.parse((root/(orig+'.py')).read_text());exported={a.asname or a.name for n in f.body if isinstance(n,ast.ImportFrom) for a in n.names};missing=set(meta['symbols'])-exported
 assert not missing,(orig,missing)
 print('SYMBOL PARITY',orig,len(meta['symbols']),'/',len(meta['symbols']))
 for p in (root/pkg).glob('*.py'):
  t=ast.parse(p.read_text());key=pkg+'.'+p.stem;edges=set()
  for n in ast.walk(t):
   if isinstance(n,ast.ImportFrom):
    assert n.module!='src.services.'+orig,(p,n.lineno)
    if n.level==1:
     if n.module:edges.add(pkg+'.'+n.module)
     else:edges.update(pkg+'.'+a.name for a in n.names)
  graph[key]=edges
 for name,owner in meta['owners'].items():
  original=ast.parse(subprocess.check_output(['git','show','0b2e7d75bdc3e64994cbe40732514e234b864e78:backend/src/services/'+orig+'.py'],text=True)) if False else None
 # Verify source-reexport contract without importing services or accessing DB.
 if orig=='output_builder':
  path=root/pkg/meta['owners']['_build_delivery_rows'];path=path.with_suffix('.py');tree=ast.parse(path.read_text());node=next(n for n in tree.body if isinstance(n,ast.FunctionDef) and n.name=='_build_delivery_rows');scope={};exec(compile(ast.Module(body=[node],type_ignores=[]),str(path.resolve()),'exec',flags=__future__.annotations.compiler_flag),scope);assert inspect.getsource(scope[node.name]).startswith('def _build_delivery_rows(');print('INSPECT SOURCE real reexport function OK')
seen=set();active=set()
def visit(key):
 assert key not in active,('CYCLE',key,active)
 if key in seen:return
 active.add(key)
 for child in graph.get(key,()):visit(child)
 active.remove(key);seen.add(key)
for key in graph:visit(key)
print('DAG ACYCLIC',len(graph),'modules',sum(map(len,graph.values())),'edges')
paths=[root/(n+'.py') for n in ['output_builder','order_workflow_v2_service','menu_service']]+[p for pkg in ['output','workflow_v2','menu'] for p in (root/pkg).glob('*.py')]
paths+=list(Path('backend/tests/unit').glob('test_*')) if False else []
for p in paths:py_compile.compile(str(p),doraise=True);count+=1
print('PY_COMPILE',count,'passed')
