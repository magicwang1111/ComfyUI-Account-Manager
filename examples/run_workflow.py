"""读取 ComfyUI API 格式工作流。仅 --submit 会提交一次，请确认账号已启用 API 提交权限。"""
import argparse
import json
import math
from pathlib import Path

import requests
from comfy_api import Client


def load_workflow(path):
    graph = json.loads(Path(path).read_text(encoding='utf-8-sig'))
    if not isinstance(graph, dict) or not graph or not all(
        isinstance(node, dict) and isinstance(node.get('class_type'), str)
        and isinstance(node.get('inputs'), dict) for node in graph.values()
    ):
        raise ValueError('请选择 ComfyUI 导出的 API 格式 JSON，根对象应为节点表，不要包含外层 prompt')
    return graph


def field(graph, key):
    node, _, name = key.partition('.')
    inputs = graph.get(node, {}).get('inputs', {})
    if name not in inputs:
        raise ValueError(f'找不到输入 {key}，请检查节点 ID 和字段名')
    if type(inputs[name]) not in (str, int, float, bool):
        raise ValueError(f'{key} 不是标量，不能覆盖节点连线或复合输入')
    return inputs, name


def set_input(graph, key, value):
    inputs, name = field(graph, key)
    kind = type(inputs[name])
    if kind is bool:
        if value.lower() not in ('true', 'false'):
            raise ValueError(f'{key} 需要 true 或 false')
        value = value.lower() == 'true'
    else:
        value = kind(value)
        if kind is float and not math.isfinite(value):
            raise ValueError(f'{key} 需要有限数值')
    inputs[name] = value


def run(args):
    graph = load_workflow(args.workflow)
    for key, value in args.set:
        set_input(graph, key, value)
    if args.save and args.save.exists():
        raise ValueError('输出 JSON 已存在，请另选文件名')
    if args.upload:
        key, filename = args.upload
        inputs, name = field(graph, key)
        if not isinstance(inputs[name], str):
            raise ValueError('素材输入应是文件名字符串')
    api = Client() if args.upload or args.submit else None
    if args.upload:
        item = api.upload(filename)
        inputs[name] = '/'.join(filter(None, [item.get('subfolder'), item['name']]))
        print('已上传', inputs[name], flush=True)
    if args.save:
        with args.save.open('x', encoding='utf-8') as f:
            json.dump(graph, f, ensure_ascii=False, indent=2, allow_nan=False)
        print('已保存工作流', args.save)
        return
    reply = api.call('POST', '/am/api/prompt', json={'prompt': graph})
    job_id = reply['prompt_id']
    print('prompt_id:', job_id, flush=True)
    if reply.get('node_errors'):
        print('部分节点未通过校验', list(reply['node_errors']))
    state = api.wait(job_id)
    if state != 'completed':
        raise RuntimeError(f'任务未成功完成，状态为 {state}')
    files = api.outputs(job_id)
    if not files:
        raise RuntimeError('任务已完成，但历史中没有 output 文件，请检查保存节点')
    target = Path('result-' + job_id + Path(files[0]['filename']).suffix)
    api.download(files[0], target)
    print('已下载第一个输出', target)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('workflow', type=Path)
    parser.add_argument('--set', nargs=2, action='append', default=[], metavar=('NODE.FIELD', 'VALUE'))
    parser.add_argument('--upload', nargs=2, metavar=('NODE.FIELD', 'FILE'))
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument('--save', type=Path, help='生成新的 API 格式 JSON，不提交任务')
    mode.add_argument('--submit', action='store_true', help='提交一次，可能发生计费')
    run(parser.parse_args())


if __name__ == '__main__':
    try:
        main()
    except requests.RequestException:
        raise SystemExit('网络或响应异常，请先核实上传和任务记录，避免重复提交')
    except (OSError, RuntimeError, ValueError, KeyError) as exc:
        raise SystemExit(str(exc))
