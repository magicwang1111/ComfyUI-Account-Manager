"""Interactive, local-only bootstrap for an empty single-admin store."""
import getpass
import json
import os
import re
import sys
import uuid
from pathlib import Path
from runpy import run_path

from monitor.auth import read_accounts
from monitor.security import Store

# Loading utils.__init__ would start the worker configuration and create keys.
utils = Path(__file__).resolve().parents[1] / 'utils'
UsersDB = run_path(str(utils / 'users_db.py'))['UsersDB']
ctx = dict(ip='local', peer='console', port=0)


def check_password(value):
    if len(value) < 16:
        raise ValueError('密码太短，请至少输入 16 个字符。可以使用多个不相关的词。')
    if len(value.encode()) > 72:
        raise ValueError('密码超过 72 字节。英文通常占 1 字节，中文通常占 3 字节。')
    if not value.isprintable() or value != value.strip():
        raise ValueError('请去掉开头、结尾的空格或不可见字符。')
    if len(set(value)) < 4:
        raise ValueError('重复字符过多，请换一条不容易猜到的新口令。')


def prompt_password():
    print('请使用全新口令，不要复用旧系统密码。输入时不会显示字符。')
    while True:
        value = getpass.getpass('新密码（至少 16 个字符，最多 72 字节）  ')
        try:
            check_password(value)
        except ValueError as exc:
            print(exc)
            continue
        if value == getpass.getpass('再次输入新密码  '):
            return value
        print('两次输入不一致，请重新输入。')


def create(path, username, password):
    if not re.fullmatch(r'[A-Za-z0-9_]{3,48}', username):
        raise ValueError('用户名为 3 到 48 位英文字母、数字或下划线')
    check_password(password)
    users = UsersDB(path)
    store = Store(path)
    store.provision()
    with users._lock:
        if json.loads(path.read_text(encoding='utf8')) != {}:
            raise ValueError('账户库非空，禁止重复初始化')
        uid = str(uuid.uuid4())
        with store.db(True) as db:
            p = store.policy(db)
            if not (p['strict_access'] and p['mode'] == 'enforce' and p['mfa'] == 'all'
                    and p['devices'] and not p['self_enroll'] and p['reject_legacy']):
                raise ValueError('需要先启用严格认证策略')
            for table in ('factors','sessions','devices','invites','recovery','challenges','api_keys','enrollments'):
                if db.execute(f'SELECT 1 FROM {table} LIMIT 1').fetchone():
                    raise ValueError('身份库非空，停止创建')
            code = store.invite(db, uid)
            store.log(db, ctx, 'console_first_admin', uid)
            users._save_users_unlocked({uid: dict(username=username, admin=True,
                                        password=users.hash_password(password), token_version=uuid.uuid4().hex)})
    return code


def main():
    if not all(s.isatty() for s in (sys.stdin, sys.stdout, sys.stderr)) or len(sys.argv) != 1:
        raise SystemExit('请在交互式管理终端中运行，禁止传入密码参数')
    os.umask(0o077)
    path = Path('/var/lib/am114-monitor/users_db.json')
    if path.is_symlink() or path.stat().st_uid != os.geteuid() or path.stat().st_mode & 0o077:
        raise SystemExit('账户库权限不正确')
    accounts = read_accounts(path)
    if not accounts:
        while True:
            username = input('新管理员用户名（3 到 48 位英文、数字或下划线）  ').strip()
            if re.fullmatch(r'[A-Za-z0-9_]{3,48}', username):
                break
            print('用户名格式不正确，请重新输入。')
        code = create(path, username, prompt_password())
    else:
        name = input('已有账户。输入管理员用户名核对身份  ')
        ids = [uid for uid,r in accounts.items() if r['admin'] and r['username'] == name]
        if len(ids) != 1:
            raise SystemExit('未找到唯一管理员')
        uid = ids[0]
        store = Store(path)
        with store.db() as db:
            bound = db.execute('SELECT 1 FROM factors WHERE uid=? AND secret IS NOT NULL',(uid,)).fetchone()
        if bound:
            device = input('仅批准你刚刚登录的浏览器。输入页面显示的待审批设备编号  ').strip()
            with store.db(True) as db:
                if not db.execute("SELECT 1 FROM devices WHERE uid=? AND id=? AND state='pending'",(uid,device)).fetchone():
                    raise SystemExit('未找到对应申请')
                store.decide(db, 'console', device, 'approve')
                store.log(db, ctx, 'console_approve', uid, device)
            print('已批准，请在原浏览器重新登录并输入新的动态验证码。')
            return
        if input('输入 YES 重新生成未绑定账户的首次绑定码  ') != 'YES':
            return
        with store.db(True) as db:
            code = store.invite(db, uid)
            store.log(db, ctx, 'console_invite', uid)
    print('一次性绑定码，15 分钟有效，请勿发给他人', code)
    print('访问 https://172.16.4.114:8191/login 登录并绑定 Google 验证器。保存恢复码，再次运行本工具批准浏览器。')


if __name__ == '__main__':
    try:
        main()
    except ValueError as exc:
        raise SystemExit(str(exc)) from None
    except (KeyboardInterrupt, EOFError):
        raise SystemExit('已取消操作') from None
