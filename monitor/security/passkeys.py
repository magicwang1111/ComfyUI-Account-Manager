"""Isolated, device-bound WebAuthn ceremonies. A successful assertion still requires MFA."""
import json
import secrets
import time

from fido2.server import Fido2Server, reject_cross_origin
from fido2.webauthn import (AttestedCredentialData, AuthenticationResponse, RegistrationResponse,
                            PublicKeyCredentialRpEntity, PublicKeyCredentialUserEntity,
                            UserVerificationRequirement, ResidentKeyRequirement, AuthenticatorAttachment)

from . import Denied
from .enrollment import expire, previous_reset, original_factor


def server(ctx):
    return Fido2Server(PublicKeyCredentialRpEntity(id='localhost',name='ComfyUI'),
                       verify_origin=lambda origin: origin == ctx['origin'],
                       verify_top_origin=reject_cross_origin, timeout=120000)


def current(db,ctx):
    expire(db)
    return db.execute('''SELECT * FROM enrollments WHERE cert=? AND asset=?
                         ORDER BY created DESC LIMIT 1''',(ctx['certificate'],ctx['asset'])).fetchone()


def single_review(db,row):
    if row['state'] == 'approved':
        reset = previous_reset(db,row['uid'])
        if reset and reset['actor'] == row['actor']:
            return reset
    return None


def status(store,ctx):
    with store.db(True) as db:
        row = current(db,ctx)
        if not row:
            return dict(state='new',asset=ctx['asset'])
        info = {k:row[k] for k in ('id','username','asset','state','until')}
        info['confirm_mfa'] = bool(single_review(db,row))
        return info


def check(store,db,ctx,row,op):
    if op not in ('register','login') or not row or row['state'] != ('approved' if op=='register' else 'active'):
        raise Denied('approval_required',409)
    p = store.check_user(db,ctx,row['uid'],False)
    if p['pause_logins']:
        raise Denied('logins_paused')
    if db.execute('SELECT 1 FROM bans WHERE ip=? AND until>?',(ctx['ip'],time.time())).fetchone():
        raise Denied('login_cooldown',429)


def begin(store,ctx,op,code=None):
    with store.db(True) as db:
        row = current(db,ctx)
        check(store,db,ctx,row,op)
        reset = single_review(db,row)
        if reset:
            bound = original_factor(db,row['uid'],reset)
            if not isinstance(code,str) or len(code) != 6:
                raise Denied('original_mfa_required')
            if not store.verify(db,row['uid'],code,ctx,allow_recovery=False):
                # Return normally so the failed attempt and cooldown commit.
                return store.wrong(db,row['uid'],ctx,store.policy(db,row['uid']))
            store.log(db,ctx,'passkey_rebind_mfa_verified',row['username'],row['id'])
        api = server(ctx)
        required = UserVerificationRequirement.REQUIRED
        if op == 'register':
            user = PublicKeyCredentialUserEntity(id=row['uid'].encode(),name=row['username'],display_name=row['username'])
            options, state = api.register_begin(user, user_verification=required,
                resident_key_requirement=ResidentKeyRequirement.REQUIRED,
                authenticator_attachment=AuthenticatorAttachment.PLATFORM)
        else:
            options, state = api.authenticate_begin([AttestedCredentialData(row['credential'])],
                                                    user_verification=required)
        if reset:
            state['original_factor_bound'] = bound
        now = time.time()
        db.execute('DELETE FROM ceremonies WHERE expires<=?',(now,))
        if db.execute('SELECT count(*) FROM ceremonies WHERE enrollment=?',(row['id'],)).fetchone()[0] >= 8:
            raise Denied('request_limit',429)
        token = secrets.token_urlsafe(32)
        db.execute('INSERT INTO ceremonies VALUES(?,?,?,?,?,?)',
                   (token,row['id'],ctx['origin'],op,now+120,json.dumps(state)))
        return dict(ticket=token, options=dict(options)['publicKey'])


def verify(ctx,row,op,state,body):
    api = server(ctx)
    if op == 'register':
        result = RegistrationResponse.from_dict(body)
        auth = api.register_complete(state,result)
        if not auth.credential_data or auth.credential_data.credential_id != result.raw_id:
            raise ValueError('credential mismatch')
    else:
        result = AuthenticationResponse.from_dict(body)
        api.authenticate_complete(state,[AttestedCredentialData(row['credential'])],result)
        if result.response.user_handle not in (None,row['uid'].encode()):
            raise ValueError('account mismatch')
        auth = result.response.authenticator_data
        if (auth.counter or row['counter']) and auth.counter <= row['counter']:
            raise ValueError('invalid counter')
    if auth.is_backup_eligible() or auth.is_backed_up():
        raise Denied('device_bound_required')
    return auth


def complete(store,users,ctx,op,ticket,body):
    if not isinstance(ticket,str) or not isinstance(body,dict):
        raise Denied('invalid_passkey',400)
    # Commit consumption before decoding any authenticator data, also on failure.
    with store.db(True) as db:
        row = current(db,ctx)
        check(store,db,ctx,row,op)
        ceremony = db.execute('''SELECT body FROM ceremonies WHERE id=? AND enrollment=?
                                 AND origin=? AND purpose=? AND expires>?''',
                              (ticket,row['id'],ctx['origin'],op,time.time())).fetchone()
        if not ceremony:
            raise Denied('challenge_expired',401)
        db.execute('DELETE FROM ceremonies WHERE id=?',(ticket,))
    attempt = store.attempt(ctx,row['username'])
    try:
        state = json.loads(ceremony[0])
        auth = verify(ctx,row,op,state,body)
    except Denied:
        store.outcome(attempt,'failure')
        raise
    except Exception:
        store.outcome(attempt,'failure')
        raise Denied('invalid_passkey',401) from None
    store.outcome(attempt,'verified')
    with store.db(True) as db:
        fresh = current(db,ctx)
        check(store,db,ctx,fresh,op)
        if fresh['id'] != row['id'] or fresh['counter'] != row['counter']:
            raise Denied('registration_changed',409)
        if op == 'register':
            reset = single_review(db,fresh)
            if reset and state.get('original_factor_bound') != original_factor(db,row['uid'],reset):
                raise Denied('original_mfa_required')
            credential = auth.credential_data
            if db.execute('SELECT 1 FROM enrollments WHERE key_id=?',(credential.credential_id,)).fetchone():
                raise Denied('credential_in_use',409)
            db.execute("""UPDATE enrollments SET state='active', credential=?, key_id=?, counter=?, until=NULL
                          WHERE id=?""",(bytes(credential),credential.credential_id,auth.counter,row['id']))
            # Idempotent for the same approved UID if the SQLite commit needs retrying.
            users.add_passkey_user(row['uid'],row['username'])
            store.log(db,ctx,'passkey_registered',row['username'],row['id'])
        else:
            db.execute('UPDATE enrollments SET counter=? WHERE id=?',(auth.counter,row['id']))
            store.log(db,ctx,'passkey_verified',row['username'],row['id'])
        return row['id']
