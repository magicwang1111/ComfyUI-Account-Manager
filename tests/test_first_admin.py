import json
import secrets
import bcrypt
import pytest
from cryptography.fernet import Fernet
from monitor.security import Store
from tools.mfa_console import initialize_isolated
from tools.first_admin import create


def test_console(tmp_path, monkeypatch):
    path = tmp_path/'users_db.json'
    path.write_text('{}')
    monkeypatch.setenv('AM_CREDENTIALS_DIRECTORY', str(tmp_path))
    (tmp_path/'totp.key').write_bytes(Fernet.generate_key())
    store = Store(path)
    password = secrets.token_hex(20)+'!1'
    with pytest.raises(ValueError):
        create(path, 'new_admin', password)
    initialize_isolated(store)
    for name,pw in [('user', 'short'), ('admin\n',password), ('admin','a'*73+'1!')]:
        with pytest.raises(ValueError):
            create(path, name, pw)
    code = create(path, 'new_admin', password)
    saved = path.read_text()
    assert code not in saved and password not in saved
    record, = json.loads(saved).values()
    assert record['admin'] and bcrypt.checkpw(password.encode(),record['password'].encode())
    with pytest.raises(ValueError):
        create(path, 'second', password)
    assert saved == path.read_text()
    with store.db() as db:
        assert db.execute('SELECT count(*) FROM invites').fetchone()[0] == 1
        assert db.execute('SELECT count(*) FROM sessions').fetchone()[0] == 0

def test_reprompt(monkeypatch, capsys):
    from tools.first_admin import prompt_password, check_password
    check_password('Abcd5678')
    with pytest.raises(ValueError):
        check_password('Abcd567')
    good = '不同的词组合成一段自己能记住的独立口令'
    entries = iter(['tiny', '词'*25, good, 'mismatch', good, good])
    monkeypatch.setattr('getpass.getpass', lambda _: next(entries))
    assert prompt_password() == good
    output = capsys.readouterr().out
    assert good not in output and '太短' in output and '超过' in output and '不一致' in output
