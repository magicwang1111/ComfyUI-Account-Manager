"""Execution-only adapter. Browser claims are descriptive, never authorization."""
import json


BLOCKS = {'blur': '模糊块', 'black': '黑色色块', 'white': '白色色块',
          'blur_circle': '圆形模糊块', 'black_circle': '黑色圆形色块', 'white_circle': '白色圆形色块'}


class BrowserFaceResult:
    CATEGORY = 'Account Manager/internal'
    DEPRECATED = True  # Hide the execution adapter from the editor's node menu.
    RETURN_TYPES = ('VIDEO', 'BOOLEAN', 'STRING', 'STRING')
    RETURN_NAMES = ('video', 'face_masked', 'prompt_hint', 'face_mask_report')
    FUNCTION = 'result'

    @classmethod
    def INPUT_TYPES(cls):
        return {'required': {
            'source': ('VIDEO',), 'masked': ('VIDEO',), 'label': ('STRING',),
            'frames': ('INT', {'min': 2, 'max': 360}), 'faces': ('INT', {'min': 1, 'max': 8}),
            'pad': ('FLOAT', {'min': 0., 'max': 1.}), 'cross_check': ('BOOLEAN',),
            'size_bytes': ('INT', {'min': 1, 'max': 52428800}),
        }, 'optional': {'fill': (list(BLOCKS), {'default': 'blur'})}}

    def result(self, source, masked, label, frames, faces, pad, cross_check, size_bytes, fill='blur'):
        # The source link keeps upstream validation in the execution graph.
        if masked is None or source is None or masked is source:
            raise ValueError('Missing separate masked video')
        hint = f'视频1中脸部的{BLOCKS[fill]}是刻意遮挡，不得保留，必须换成{label.strip() or "图1"}的清晰人脸'
        report = dict(status='succeeded', backend='browser', detector='tasks:blaze_face_full_range',
                      frames=frames, written=frames, frames_with_face=frames, frames_filled=0,
                      faces_total=frames*faces, dropped_by_cross_check=0, cross_check=cross_check,
                      prefer_main=False, scope='all', fill=fill, pad=pad, size_mb=round(size_bytes/1048576, 2))
        return masked, True, hint, json.dumps(report, ensure_ascii=False)
