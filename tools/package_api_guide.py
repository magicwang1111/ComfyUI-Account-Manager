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
    source = (ROOT/'docs'/(GUIDE+'-220.md')).read_text(encoding='utf-8')
    # Distribute only client documentation, without the server operations manual.
    text = source.replace('参见[安全中心配置](security-220.md)。', '').replace('[新版说明](ComfyUI-API请求规范.md)', '新版说明')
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


def employee_text(source, platform):
    heading = f'## {platform} 员工使用说明'
    _, marker, rest = source.partition('\n'+heading+'\n')
    section, end, _ = rest.partition('\n## ')
    text = '# ComfyUI API 使用说明 · '+platform+'\n'+section.replace('\n### ', '\n## ').rstrip()+'\n'
    if (not marker or not end or '2 小时' not in text or
            any(x in text for x in ('172.16.4.220','install.cmd','COMFY_API_KEY','预装','下载安装包'))):
        raise ValueError('请核对员工说明和技术章节边界')
    return text


def employee_guide(destination, platform='Mac', *, markdown=False):
    source = (ROOT/'docs'/(GUIDE+'.md')).read_text(encoding='utf-8')
    text = employee_text(source,platform)
    page = render(text).replace('ACCOUNT MANAGER · HTTPS / mTLS','COMFYUI · '+platform.upper()).replace(
        'ComfyUI 工作流 API 请求规范','ComfyUI API 使用说明 · '+platform)
    page = page.replace('</style>', '''
body{max-width:800px;line-height:1.62;padding:36px 6% 52px;font-family:system-ui,"PingFang SC","Microsoft YaHei",sans-serif}
header{font-size:12px;letter-spacing:.18em}h1{margin:.2em 0 .4em;font-size:1.9em}h2{margin:1.3em 0 .5em;padding-top:.7em;font-size:1.22em}
a{color:#036864}strong{color:#064f51}ol,ul{padding-left:1.5em}li::marker{color:#00756d;font-weight:700}
blockquote{margin:.55em 0;padding:.5em 1em;background:#eff8f7;border-left:3px solid #08766e}blockquote p{margin:0}
@page{size:A4;margin:16mm 17mm} @media print{body{font-size:10.5pt;max-width:none;padding:0;print-color-adjust:exact}p,li,blockquote{break-inside:avoid}}
</style>''')
    destination.mkdir(parents=True, exist_ok=True)
    html = destination/f'ComfyUI-API使用说明-{platform}.html'
    if markdown:
        with html.with_suffix('.md').open('x', encoding='utf8') as out:
            out.write(text)
    with html.open('x', encoding='utf8') as out:
        out.write(page)
    print(html)
    return html


def staff_bundle(destination, *, pdf=False):
    # Export a standalone reference and both quick starts from the same source.
    destination.mkdir(parents=True,exist_ok=False)
    source = ROOT/'docs'/(GUIDE+'.md')
    (destination/source.name).write_bytes(source.read_bytes())
    page = render(source.read_text(encoding='utf8')).replace('ACCOUNT MANAGER · HTTPS / mTLS','COMFYUI · 114')
    with (destination/(GUIDE+'.html')).open('x',encoding='utf8') as out:
        out.write(page)
    guides = [employee_guide(destination,os_name,markdown=True) for os_name in ('Mac','Windows')]
    if pdf:
        from playwright.sync_api import sync_playwright
        with sync_playwright() as pw:
            browser=pw.chromium.launch(channel='msedge')
            tab=browser.new_page()
            tab.route('**/*',lambda route: route.continue_() if route.request.url.startswith('file:') else route.abort())
            for html in guides:
                tab.goto(html.resolve().as_uri())
                tab.pdf(path=html.with_suffix('.pdf'),print_background=True,prefer_css_page_size=True)
            browser.close()


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('destination', type=Path)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument('--employee', action='store_true', help='只导出 114 Mac 员工简版')
    mode.add_argument('--staff-bundle', action='store_true', help='在新目录生成 114 双平台规范与两份员工简版')
    parser.add_argument('--pdf', action='store_true', help='为双平台简版额外导出 PDF，需 Playwright 与 Edge')
    args = parser.parse_args()
    if args.pdf and not args.staff_bundle:
        parser.error('--pdf requires --staff-bundle')
    if args.staff_bundle:
        staff_bundle(args.destination,pdf=args.pdf)
    else:
        (employee_guide if args.employee else build)(args.destination)
