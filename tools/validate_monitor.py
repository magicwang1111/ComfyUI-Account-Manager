"""Run maintained monitor tests outside the ComfyUI plugin package initializer."""
import argparse
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile

ROOT=Path(__file__).resolve().parents[1]

def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--out',type=Path,required=True)
    args=parser.parse_args()
    with tempfile.TemporaryDirectory(prefix='am-monitor-tests-') as directory:
        stage=Path(directory)
        for source in (ROOT/'tests').glob('test_monitor*.py'): shutil.copy2(source,stage/source.name)
        env=os.environ.copy();env['PYTHONPATH']=os.pathsep.join(filter(None,(str(ROOT),str(ROOT/'tests'),env.get('PYTHONPATH'))))
        command=[sys.executable,'-m','pytest',str(stage),'-q','--rootdir',str(stage),'--confcutdir',str(stage)]
        result=subprocess.run(command,cwd=stage,env=env,text=True,encoding='utf-8',errors='replace',capture_output=True)
    args.out.parent.mkdir(parents=True,exist_ok=True)
    args.out.write_text(result.stdout+result.stderr,encoding='utf-8')
    print(result.stdout+result.stderr)
    return result.returncode

if __name__=='__main__': raise SystemExit(main())
