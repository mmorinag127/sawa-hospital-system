import ast,json,subprocess
from pathlib import Path
root=Path('backend/src/services')
class Normalize(ast.NodeTransformer):
 def visit_Attribute(self,n):
  if isinstance(n.value,ast.Name) and n.value.id=='state' and n.attr in {'OUTPUT_DIR','_MENU_SCHEMA_INITIALIZED'}:return ast.copy_location(ast.Name(id=n.attr,ctx=n.ctx),n)
  return self.generic_visit(n)
 def visit_Global(self,n):
  return ast.copy_location(ast.Pass(),n) if n.names==['_MENU_SCHEMA_INITIALIZED'] else n
for orig,pkg in [('output_builder','output'),('order_workflow_v2_service','workflow_v2'),('menu_service','menu')]:
 before=ast.parse(subprocess.check_output(['git','show','0b2e7d75bdc3e64994cbe40732514e234b864e78:backend/src/services/'+orig+'.py'],text=True));meta=json.loads(Path('.phase3-evidence/'+orig+'.json').read_text());count=0
 for node in before.body:
  if not isinstance(node,(ast.FunctionDef,ast.ClassDef,ast.AsyncFunctionDef)):continue
  path=root/pkg/(meta['owners'][node.name]+'.py');after=next(n for n in ast.parse(path.read_text()).body if isinstance(n,type(node)) and n.name==node.name)
  assert ast.dump(Normalize().visit(node),include_attributes=False)==ast.dump(Normalize().visit(after),include_attributes=False),(orig,node.name)
  count+=1
 print('FUNCTION/CLASS AST PARITY',orig,count,'passed (only explicit state ownership normalized)')
