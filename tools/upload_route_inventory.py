"""Static route/body-reader inventory. Does not import plugins or print credentials."""
import argparse
import ast
import json
from pathlib import Path
import re
import subprocess


def inventory(root):
    result=subprocess.run(['rg','--files','-g','*.py','-g','*.js','-g','!**/tests/**',
        '-g','!**/outputs/**','-g','!**/exports/**','-g','!**/node_modules/**','-g','!**/venv/**',
        str(root/'custom_nodes'),str(root/'app/assets'),str(root/'server.py')],capture_output=True,text=True,encoding='utf-8',check=True)
    rows=[];errors=[];scanned=0
    for filename in result.stdout.splitlines():
        path=Path(filename)
        if path.stat().st_size>4_000_000: continue
        try: source=path.read_text(encoding='utf-8-sig')
        except (OSError,UnicodeError) as exc:
            errors.append({'file':str(path.relative_to(root)),'error':type(exc).__name__});continue
        scanned+=1
        if path.suffix=='.py':
            try: tree=ast.parse(source)
            except SyntaxError:
                errors.append({'file':str(path.relative_to(root)),'error':'SyntaxError'});continue
            for node in ast.walk(tree):
                if isinstance(node,(ast.FunctionDef,ast.AsyncFunctionDef)):
                    declared=[]
                    for d in node.decorator_list:
                        if isinstance(d,ast.Call) and isinstance(d.func,ast.Attribute) and d.func.attr in ('post','put'):
                            route=d.args[0].value if d.args and isinstance(d.args[0],ast.Constant) and isinstance(d.args[0].value,str) else '<dynamic>'
                            declared.append((d.func.attr.upper(),route))
                    readers=sorted({call.func.attr for call in ast.walk(node) if isinstance(call,ast.Call)
                        and isinstance(call.func,ast.Attribute) and (call.func.attr=='read_chunk' or (
                            call.func.attr in ('multipart','post','readexactly','read')
                            and isinstance(call.func.value,ast.Name) and call.func.value.id in ('request','req')))})
                    if declared or readers:
                        rows.append({'file':str(path.relative_to(root)).replace('\\','/'),'line':node.lineno,
                                     'function':node.name,'declared_routes':declared,'body_readers':readers})
        elif 'upload/image' in source or 'FormData(' in source or 'XMLHttpRequest(' in source:
            for n,line in enumerate(source.splitlines(),1):
                markers=[m for m in ('upload/image','FormData(','XMLHttpRequest(') if m in line]
                if markers: rows.append({'file':str(path.relative_to(root)).replace('\\','/'),'line':n,'frontend_markers':markers})
    return {'scanned_files':scanned,'findings':rows,'errors':errors,
            'note':'候选清单，不按URL关键字认定上传；分类和实际覆盖见素材上传监控.md。动态注册需人工复核。'}


if __name__=='__main__':
    parser=argparse.ArgumentParser(description=__doc__);parser.add_argument('--comfy-root',type=Path,required=True);parser.add_argument('--out',type=Path,required=True)
    args=parser.parse_args();data=inventory(args.comfy_root);args.out.parent.mkdir(parents=True,exist_ok=True)
    args.out.write_text(json.dumps(data,ensure_ascii=False,indent=2),encoding='utf-8')
    print(json.dumps({'scanned_files':data['scanned_files'],'findings':len(data['findings']),'errors':len(data['errors'])}))
