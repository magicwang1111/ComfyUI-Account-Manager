"""Explicit public editor assets. Never serve a custom_nodes directory or live configuration."""
from pathlib import Path

ROOT = Path('/opt/am114-extensions')
FRONT = Path('/opt/am114-frontend')
MIGRATION = '/extensions/am114/migrate.js'
BUILTIN = {'/scripts/app.js', '/scripts/api.js', '/scripts/widgets.js', '/scripts/utils.js',
           '/scripts/ui/imagePreview.js', '/extensions/core/widgetInputs.js'}

# Entries are relative to the plugin WEB_DIRECTORY, not to the Python module.
PLUGINS = {
    'ComfyUI-MediaInput': 'panel',
    'ComfyUI-Seedance': 'js/previewVideo js/seedance25Omni js/voiceClone js/trustedPersonAsset',
    'Comfyui-Kling-Wrapper': ('js/elementListDynamicInputs js/kling45 js/kling4DynamicInputs '
                              'js/kling4ImageReferences js/kling4References js/previewVideo'),
    'ComfyUI-Wan3.0-API': 'js/happywanDynamicInputs js/previewVideo',
    'ComfyUI-Nanobanana': 'saveSVG workflow_migration',
    'ComfyUI-MagicWrapper': 'js/prompt_select',
    'comfyui-kjnodes': 'js/jsnodes js/setgetnodes',
    'rgthree-comfy': 'fast_groups_bypasser label',
    'ComfyUI-VideoHelperSuite': 'js/VHS.core js/videoinfo',
    'ComfyUI-LLM': 'qwen_inputs agent_node',
    'ComfyUI-Video-Preprocess': 'workflow',
    'ComfyUI-Happyhorse-Wrapper': 'js/previewVideo',
    'ComfyUI-MiniMax-H3-API': 'js/previewVideo',
    'ComfyUI-GPT-image': 'js/modelQuality',
    'ComfyUI-Qwen-Image-Api': 'selection_widgets',
    'ComfyUI-Subtitle': 'js/subtitle_upload',
    'ComfyUI-Super-Resolution': 'js/las_video_upload',
}
RG = 'rgthree-comfy/web/'
RG_UI = ('base_node config constants fast_groups_muter feature_import_individual_nodes rgthree '
         'services/bookmarks_services services/config_service services/fast_groups_service '
         'services/key_events_services services/logger_service utils utils_canvas utils_widgets')
RG_COMMON = ('comfyui_shim comfyui_shim_pnginfo dialog link_fixer media/svgs progress_bar prompt_service '
             'rgthree_api shared_utils utils_dom utils_workflow')


def extension_paths():
    return [MIGRATION] + [f'/extensions/{plugin}/{name}.js' for plugin, names in PLUGINS.items()
                          for name in names.split()]


def sources():
    result = {}
    for path in extension_paths()[1:]:
        plugin, name = path.split('/', 3)[2:]
        result[path] = (RG + 'comfyui/' if plugin == 'rgthree-comfy' else plugin + '/web/') + name
    result['/extensions/comfyui-kjnodes/js/utility.js'] = 'comfyui-kjnodes/web/js/utility.js'
    for name in [*(s+'.js' for s in RG_UI.split()), 'rgthree.css']:
        result['/extensions/rgthree-comfy/' + name] = RG + 'comfyui/' + name
    for name in [*(s+'.js' for s in RG_COMMON.split()), 'css/buttons.css', 'css/dialog.css', 'css/menu.css']:
        result['/rgthree/common/' + name] = RG + 'common/' + name
    result['/rgthree/logo_markup.svg'] = RG + 'common/media/rgthree.svg'
    return result


FILES = sources()


def static(path):
    from aiohttp import web
    if path == '/api/extensions':
        return web.json_response(extension_paths())
    if path == '/rgthree/config.js':
        return web.Response(text='export const rgthreeConfig={version:"114",features:{},log_level:"WARN"};',
                            content_type='application/javascript')
    if path == '/rgthree/api/incompatible-extensions':
        return web.json_response({'extensions': []})
    if path == MIGRATION:
        return web.FileResponse(Path(__file__).parent / 'static/business/migrate.js')
    if path.startswith('/rgthree/comfyui/'):
        path = '/extensions/rgthree-comfy/' + path.removeprefix('/rgthree/comfyui/')
    if path not in BUILTIN and path not in FILES:
        return None
    root = FRONT if path in BUILTIN else ROOT
    file = root / path[1:]
    if file.resolve() != file or not file.is_file():
        raise web.HTTPNotFound()
    # Several video widgets still import the old preview name removed in 1.62.3.
    if path == '/scripts/app.js':
        code = file.read_text(encoding='utf8')
        if 'export const ANIM_PREVIEW_WIDGET' not in code:
            code += "\nexport const ANIM_PREVIEW_WIDGET = 'am114_video_preview';\n"
        return web.Response(text=code, content_type='application/javascript')
    return web.FileResponse(file)
