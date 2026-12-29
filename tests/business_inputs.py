"""Minimum fixture values for resource checks before ComfyUI validates a graph."""
from deploy.business_nodes import LOADERS


def sample(kind, root):
    if kind in LOADERS:
        key, ext = LOADERS[kind]
        filename = '1'*32+'.'+ext
        (root/filename).touch(exist_ok=True)
        return {key: filename}
    if kind in ('EmptyImage','ImageScale','ImageCrop','ImageResizeKJv2'):
        return dict(width=16,height=16)
    return {'VHS_VideoCombine':dict(format='video/h264-mp4'),
            'Load Image Batch':dict(folder='input'),'SimpleCalculatorKJ':dict(expression='1+2')}.get(kind,{})
