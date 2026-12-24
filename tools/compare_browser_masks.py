"""Compare browser masks to aligned 576x1024 server detections, without uploading frames."""
import argparse
import json
import os
import sys
from pathlib import Path

from playwright.sync_api import sync_playwright


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('directory', type=Path, help='web.json and ref.json from the aligned face detector run')
    parser.add_argument('--clip-frames', type=int, default=48)
    args = parser.parse_args()
    raw = json.loads((args.directory / 'web.json').read_text())
    reference = json.loads((args.directory / 'ref.json').read_text())[1]
    if len(raw) != len(reference) or args.clip_frames < 1:
        raise ValueError('Mismatched frame count or invalid clip size')
    module = Path(__file__).with_name('browser_face_mask.mjs').read_text()
    with sync_playwright() as pw:
        browser = pw.chromium.launch(executable_path=os.getenv('CHROME_PATH'))
        page = browser.new_page()
        page.evaluate('''async source=>{
            const url=URL.createObjectURL(new Blob([source],{type:'text/javascript'}));
            window.mask=await import(url); URL.revokeObjectURL(url);
        }''', module)
        for start in range(0, len(raw), args.clip_frames):
            end = start + args.clip_frames
            result = page.evaluate('([a,b])=>mask.compare(a,b)', [raw[start:end], reference[start:end]])
            sys.stdout.write(json.dumps(dict(start=start, raw=result[0], interpolated=result[1])) + '\n')
        # A deterministic occlusion fixture exercises gaps regardless of the input clip.
        result = page.evaluate('''()=>mask.compare([[[100,100,40,40]],[],[[120,100,40,40]]],
            [[[100,100,40,40]],[[110,100,40,40]],[[120,100,40,40]]])''')
        assert [r['uncovered'] for r in result] == [1, 0]
        browser.close()


if __name__ == '__main__':
    main()
