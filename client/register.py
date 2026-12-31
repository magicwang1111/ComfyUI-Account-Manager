"""Register only the fixed activation command. No URI argument is evaluated."""
import os
from pathlib import Path
import subprocess
import sys
import sysconfig
import winreg

for scheme,command in [('comfy-am','activate'),('comfy-am-check','status')]:
    root = 'Software\\Classes\\'+scheme
    with winreg.CreateKey(winreg.HKEY_CURRENT_USER, root) as key:
        winreg.SetValueEx(key,'',0,winreg.REG_SZ,'URL:Comfy AM')
        winreg.SetValueEx(key,'URL Protocol',0,winreg.REG_SZ,'')
    with winreg.CreateKey(winreg.HKEY_CURRENT_USER,root+r'\shell\open\command') as key:
        fixed=subprocess.list2cmdline([sys.executable,'-m','comfy_am.cli',command])
        winreg.SetValueEx(key,'',0,winreg.REG_SZ,fixed)
folder = sysconfig.get_path('scripts',scheme='nt_user')
with winreg.OpenKey(winreg.HKEY_CURRENT_USER,'Environment',0,winreg.KEY_QUERY_VALUE|winreg.KEY_SET_VALUE) as key:
    try:
        path,kind=winreg.QueryValueEx(key,'Path')
    except FileNotFoundError:
        path,kind='',winreg.REG_EXPAND_SZ
    if folder not in path.split(os.pathsep):
        winreg.SetValueEx(key,'Path',0,kind,os.pathsep.join(filter(None,[path,folder])))
