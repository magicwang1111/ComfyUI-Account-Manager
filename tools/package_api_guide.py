"""Build a self-contained client guide and ZIP from approved files (markdown-it-py, pygments)."""
import argparse
from pathlib import Path
from zipfile import ZipFile, ZIP_DEFLATED

from markdown_it import MarkdownIt
from pygments import highlight
from pygments.formatters import HtmlFormatter
from pygments.lexers import PythonLexer

ROOT = Path(__file__).resolve().parents[1]
GUIDE = 'ComfyUI-API请求规范'
FILES = ('comfy_api.py', 'ComfyApiJobs.ps1', 'run_workflow.py', 'workflow.json', 'cover.png')


def render(text):
    fmt = HtmlFormatter(nowrap=True, style='friendly')
    def code(source, lang, attrs):
        if lang == 'python':
            return highlight(source, PythonLexer(), fmt)
        return ''
    md = MarkdownIt('commonmark', {'html': False, 'highlight': code}).enable('table')
    body = md.render(text).replace('<table>', '<div class="scroll"><table>').replace('</table>', '</table></div>')
    return '''<!doctype html><html lang="zh-CN"><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>ComfyUI 工作流 API 请求规范</title><style>
body{margin:auto;max-width:1080px;padding:3vw 5vw 12vh;color:#192e40;background:#fff;font:16px/1.75 system-ui,"Microsoft YaHei",sans-serif}
h1{font-size:clamp(24px,4vw,36px);letter-spacing:-.03em}h2{margin-top:2em;border-top:1px solid #ccd9e0;padding-top:1em;font-size:1.35em}
header{color:#006b64;font-weight:700;letter-spacing:.12em}li{margin:.55em 0}pre,.scroll{overflow:auto;border:1px solid #dce6eb;border-radius:9px}
code{font: .9em/1.65 Consolas,monospace;color:#095958;background:#eef6f6;border-radius:4px;padding:2px 4px;overflow-wrap:anywhere}
pre{background:#f6f8fa;padding:1.2em}pre code{padding:0;color:#172535;background:none}table{width:100%;border-collapse:collapse;font-size:15px;min-width:650px}
th,td{padding:10px 14px;vertical-align:top;text-align:left;border-bottom:1px solid #dce6eb}th{background:#164354;color:white}tr:nth-child(even){background:#f7fafb}
@media print{pre,.scroll{overflow:visible}pre{white-space:pre-wrap}table{min-width:0;font-size:11px}tr{break-inside:avoid}h2{break-after:avoid}}
''' + fmt.get_style_defs('pre') + '</style><body><header>ACCOUNT MANAGER · HTTPS / mTLS</header><main>' + body + '</main></body></html>'


def build(destination):
    source = (ROOT/'docs'/(GUIDE+'.md')).read_text(encoding='utf-8')
    # Distribute only client documentation, without the server operations manual.
    text = source.replace('参见[安全中心配置](security-220.md)。', '')
    page = render(text).encode('utf-8')
    archive = destination/'ComfyUI-Workflow-API-mTLS.zip'
    html = destination/(GUIDE+'-mTLS.html')
    if archive.exists() or html.exists():
        raise FileExistsError('Choose a new destination')
    destination.mkdir(parents=True, exist_ok=True)
    files = {'examples/'+name: (ROOT/'examples'/name).read_bytes() for name in FILES}
    files[GUIDE+'.html'] = page
    files['docs/'+GUIDE+'.md'] = text.encode('utf-8')
    with ZipFile(archive, 'x', compression=ZIP_DEFLATED) as z:
        for name, data in files.items():
            z.writestr(name, data)
    with ZipFile(archive) as z:
        if set(z.namelist()) != set(files) or any(z.read(k) != v for k, v in files.items()):
            raise ValueError('Archive verification failed')
    with html.open('xb') as out:
        out.write(page)
    print(html, archive, sep='\n')


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('destination', type=Path)
    build(parser.parse_args().destination)
