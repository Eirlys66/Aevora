"""Native-login boundaries with synthetic RSA identities, no real provider calls."""
import hashlib
import json
import stat
import struct
import time
from urllib.parse import parse_qs, urlsplit

import jwt
import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ec, rsa
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from app import chatgpt_auth as auth, chatgpt_login as login
from app.errors import InvalidRequest, Forbidden


@pytest.fixture(autouse=True)
def native_binary(tmp_path, monkeypatch):
    binary = tmp_path / 'test-native.exe'
    binary.write_bytes(b'MZ-synthetic-native-program')
    monkeypatch.setattr(login, 'BINARY', binary)


@pytest.fixture
def oauth(monkeypatch):
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    jwk = json.loads(jwt.algorithms.RSAAlgorithm.to_jwk(key.public_key()))
    jwk.update(kid='native-key', alg='RS256')
    claims = {'iss': auth.ISSUER, 'aud': 'oaiapp_native', 'sub': 'native-user', 'email': 'native@example.invalid',
              'iat': int(time.time()), 'exp': int(time.time()) + 3600, 'nonce': 'native-nonce'}
    token = jwt.encode(claims, key, algorithm='RS256', headers={'kid': 'native-key'})
    record = {'client_id': 'oaiapp_native', 'subject': 'native-user', 'email': claims['email'], 'id_token': token,
              'access_token': 'private-initial-access', 'refresh_token': 'private-initial-refresh', 'scopes': auth.SCOPES.split(), 'expires_at': time.time()+3600}
    refreshes = []
    def request(method, url, **kw):
        if url == auth.JWKS:
            return {'keys': [jwk]}
        assert url == auth.TOKEN and method == 'POST'
        refreshes.append(kw['data'])
        return {'access_token': 'private-vm-access', 'refresh_token': 'private-vm-refresh', 'expires_in': 3600,
                'scope': auth.SCOPES, 'id_token': token}
    monkeypatch.setattr(auth, 'http_json', request)
    return record, refreshes


def ticket(result):
    text = parse_qs(urlsplit(result['launch_uri']).query)['ticket'][0]
    return json.loads(login.decoded(text))


def envelope(t, record):
    key = ec.generate_private_key(ec.SECP256R1())
    public = ec.EllipticCurvePublicKey.from_encoded_point(ec.SECP256R1(), login.decoded(t['public_key']))
    derived = hashlib.sha256(key.exchange(ec.ECDH(), public) + login.KEY_CONTEXT + t['id'].encode()).digest()
    nonce = b'012345678901'
    ciphertext = AESGCM(derived).encrypt(nonce, json.dumps(record).encode(), t['id'].encode())
    return {'public_key': login.encoded(key.public_key().public_bytes(serialization.Encoding.X962, serialization.PublicFormat.UncompressedPoint)),
            'nonce': login.encoded(nonce), 'ciphertext': login.encoded(ciphertext)}


@pytest.mark.parametrize('origin', ['https://aevora.example', 'http://127.0.0.1:18086', 'http://localhost:8086', 'http://100.100.100.100:8086', 'http://[::1]:8086'])
def test_allowed_origins(origin):
    assert login.origin(origin) == origin


@pytest.mark.parametrize('origin', ['http://example.com', 'http://192.168.1.1', 'https://user:secret@example.com', 'https://example.com/path', 'https://example.com?x=y', 'https://example.com#fragment', 'file:///tmp/test', 'javascript:alert(1)', 'https://example.com:', 'https://example.com:abc'])
def test_insecure_or_ambiguous_origins_refused(origin):
    with pytest.raises(InvalidRequest):
        login.origin(origin)


def test_owner_routes_remain_protected(client):
    endpoints = [('POST','/login'), ('GET','/login/'+'a'*32), ('DELETE','/login/'+'a'*32), ('GET','/login/'+'a'*32+'/windows')]
    for method,path in endpoints:
        response=client.request(method,'/api/daily/chatgpt'+path,headers={'Authorization':''},json={'origin':'http://127.0.0.1:8086'} if method=='POST' else None)
        assert response.status_code==401
    assert client.get('/api/daily/chatgpt/accounts',headers={'Authorization':'Aevora-Login anything'}).status_code==401


def test_capability_is_only_for_two_exact_native_routes(client):
    result=client.post('/api/daily/chatgpt/login',json={'origin':'http://127.0.0.1:8086'}).json()
    t=ticket(result); base='/api/daily/chatgpt/native/'+t['id']
    assert client.get(base+'/status',headers={'Authorization':''}).status_code==403
    assert client.get(base+'/status',headers={'Authorization':'Aevora-Login wrong'}).status_code==403
    assert client.get(base+'/status',headers={'Authorization':'Aevora-Login '+t['capability']}).json()['state']=='authorizing'
    assert client.post(base+'/status',headers={'Authorization':'Aevora-Login '+t['capability']}).status_code==401
    assert client.get(base+'/complete',headers={'Authorization':'Aevora-Login '+t['capability']}).status_code==401
    assert client.get('/api/daily/chatgpt/login/'+t['id'],headers={'Authorization':'Aevora-Login '+t['capability']}).status_code==401


def test_download_contains_only_one_time_ticket_not_application_token(client, settings):
    result=client.post('/api/daily/chatgpt/login',json={'origin':'http://127.0.0.1:8086'}).json()
    data=client.get('/api/daily/chatgpt/login/'+result['id']+'/windows')
    assert data.status_code==200 and data.content.startswith(b'MZ-')
    assert data.headers['cache-control']=='no-store'
    n=struct.unpack('>I',data.content[-len(login.MAGIC)-4:-len(login.MAGIC)])[0]
    t=json.loads(data.content[-len(login.MAGIC)-4-n:-len(login.MAGIC)-4])
    assert t==ticket(result)
    assert settings.api_token.encode() not in data.content
    path=settings.db_path.parent/'chatgpt/login-attempts.json'
    assert stat.S_IMODE(path.stat().st_mode)==0o600
    assert stat.S_IMODE(path.parent.stat().st_mode)==0o700


def test_success_refreshes_once_and_never_activates_models(tmp_path,oauth):
    record,refreshes=oauth
    api_path=tmp_path/'model_profiles.json';api_path.write_bytes(b'untouched-api-configuration')
    root=tmp_path/'chatgpt'; host=auth.host_id(root)
    result=login.begin(root,'http://127.0.0.1:8086');t=ticket(result)
    body=envelope(t,record)
    assert login.complete(root,t['id'],t['capability'],body)=={'connected':True}
    view=login.status(root,t['id']);assert view['state']=='connected'
    stored=auth.read_store(root)[view['account_id']]
    assert stored['refresh_token']=='private-vm-refresh'
    assert len(refreshes)==1 and refreshes[0]['refresh_token']=='private-initial-refresh'
    assert auth.host_id(root)==host and api_path.read_bytes()==b'untouched-api-configuration'
    assert not (root/'profiles.json').exists()
    # A lost response retry cannot rotate the same old token or overwrite the account.
    before=(root/'accounts.json').read_bytes()
    assert login.complete(root,t['id'],t['capability'],{'bad':'retry'})=={'connected':True}
    assert len(refreshes)==1 and (root/'accounts.json').read_bytes()==before
    assert 'private-' not in json.dumps(view)
    transaction=login._load(root)[t['id']]
    assert 'private_key' not in transaction and 'capability' not in transaction


def test_cancel_preserves_accounts_and_stops_native_poll(tmp_path,oauth):
    record,_=oauth;root=tmp_path/'chatgpt'
    auth.import_account(root,record,verified=True);before=(root/'accounts.json').read_bytes()
    t=ticket(login.begin(root,'https://aevora.example'))
    assert login.status(root,t['id'],cancel=True)['state']=='cancelled'
    assert login.native_status(root,t['id'],t['capability'])['state']=='cancelled'
    with pytest.raises(InvalidRequest):login.complete(root,t['id'],t['capability'],envelope(t,record))
    assert (root/'accounts.json').read_bytes()==before


def test_cancel_during_refresh_cannot_commit(tmp_path,oauth,monkeypatch):
    record,_=oauth;root=tmp_path/'chatgpt';auth.import_account(root,record,verified=True)
    before=(root/'accounts.json').read_bytes();t=ticket(login.begin(root,'https://aevora.example'))
    original=auth.http_json
    def request(method,url,**kw):
        if url==auth.TOKEN:login.status(root,t['id'],cancel=True)
        return original(method,url,**kw)
    monkeypatch.setattr(auth,'http_json',request)
    with pytest.raises(InvalidRequest):login.complete(root,t['id'],t['capability'],envelope(t,record))
    assert (root/'accounts.json').read_bytes()==before


@pytest.mark.parametrize('damage',['ciphertext','nonce','public_key','cross_attempt'])
def test_authenticated_encryption_rejects_tampering(tmp_path,oauth,damage):
    record,_=oauth;root=tmp_path/'chatgpt';t=ticket(login.begin(root,'https://aevora.example'));body=envelope(t,record)
    if damage=='cross_attempt':
        # Build another envelope, then try it against the still-active original ID.
        other={**t,'id':'b'*32};body=envelope(other,record)
    else:body[damage]=login.encoded(b'tampered')
    with pytest.raises(InvalidRequest):login.complete(root,t['id'],t['capability'],body)
    assert not (root/'accounts.json').exists()
    assert login.status(root,t['id'])['state']=='waiting'


def test_wrong_capability_cannot_consume_attempt(tmp_path,oauth):
    record,_=oauth;root=tmp_path/'chatgpt';t=ticket(login.begin(root,'https://aevora.example'))
    with pytest.raises(Forbidden):login.complete(root,t['id'],'wrong',envelope(t,record))
    assert login.status(root,t['id'])['state']=='waiting'


def test_expiry_erases_ephemeral_keys_and_rejects_completion(tmp_path,oauth,monkeypatch):
    record,_=oauth;root=tmp_path/'chatgpt';t=ticket(login.begin(root,'https://aevora.example'))
    monkeypatch.setattr(login.time,'time',lambda:t['expires_at']+1)
    assert login.status(root,t['id'])['state']=='expired'
    assert login.native_status(root,t['id'],t['capability'])['state']=='expired'
    assert 'private_key' not in login._load(root)[t['id']]
    with pytest.raises(InvalidRequest):login.complete(root,t['id'],t['capability'],envelope(t,record))


def test_reauth_wrong_account_or_client_never_replaces_old(tmp_path,oauth):
    record,_=oauth;root=tmp_path/'chatgpt';account=auth.import_account(root,record,verified=True)
    before=(root/'accounts.json').read_bytes();t=ticket(login.begin(root,'https://aevora.example',account))
    assert t['client_id']==record['client_id'] and t['subject']==record['subject']
    for bad in ({**record,'subject':'other-user'},{**record,'client_id':'other-client'}):
        with pytest.raises(InvalidRequest):login.complete(root,t['id'],t['capability'],envelope(t,bad))
    assert (root/'accounts.json').read_bytes()==before


@pytest.mark.parametrize('case',['missing_scope','bad_signature','refresh_unavailable','refreshed_scope_removed'])
def test_invalid_authorization_does_not_touch_existing_account(tmp_path,oauth,monkeypatch,case):
    record,_=oauth;root=tmp_path/'chatgpt';auth.import_account(root,record,verified=True)
    before=(root/'accounts.json').read_bytes();t=ticket(login.begin(root,'https://aevora.example'));bad=dict(record)
    if case=='missing_scope':bad['scopes']=['openid']
    if case=='bad_signature':bad['id_token']=bad['id_token'][:-10]+'wrong'
    original=auth.http_json
    def request(method,url,**kw):
        if url==auth.TOKEN and case=='refresh_unavailable':raise auth.ChatGPTError('暂时无法连接。')
        result=original(method,url,**kw)
        if url==auth.TOKEN and case=='refreshed_scope_removed':result['scope']='openid'
        return result
    monkeypatch.setattr(auth,'http_json',request)
    with pytest.raises(auth.ChatGPTError):login.complete(root,t['id'],t['capability'],envelope(t,bad))
    assert (root/'accounts.json').read_bytes()==before
    assert login.status(root,t['id'])['state']=='failed'


def test_native_failure_is_curated_and_one_time(client):
    t=ticket(client.post('/api/daily/chatgpt/login',json={'origin':'https://aevora.example'}).json())
    path='/api/daily/chatgpt/native/'+t['id']+'/complete';headers={'Authorization':'Aevora-Login '+t['capability']}
    assert client.post(path,headers=headers,json={'error':'private-secret-not-a-code'}).status_code==422
    assert client.post(path,headers=headers,json={'error':'access_denied'}).json()=={'connected':False}
    result=client.get('/api/daily/chatgpt/login/'+t['id']).json()
    assert result['state']=='failed' and '取消' in result['message']
    assert client.post(path,headers=headers,json={'error':'access_denied'}).status_code==422


def test_new_attempt_invalidates_old_and_history_bounded(tmp_path):
    root=tmp_path/'chatgpt';first=ticket(login.begin(root,'https://aevora.example'))
    for _ in range(12):last=ticket(login.begin(root,'https://aevora.example'))
    assert len(login._load(root))==8
    assert login.status(root,last['id'])['state']=='waiting'
    assert first['id'] not in login._load(root)


def test_binary_missing_is_clear_unavailable(client,monkeypatch,tmp_path):
    monkeypatch.setattr(login,'BINARY',tmp_path/'missing.exe')
    response=client.post('/api/daily/chatgpt/login',json={'origin':'https://aevora.example'})
    assert response.status_code==503 and '尚未准备好' in response.text

@pytest.mark.parametrize('code,phrase',[('account_not_eligible','资格'),('plan_not_authorized','允许'),('network_error','网络')])
def test_native_actionable_failure_uses_allowlisted_messages(tmp_path,code,phrase):
    root=tmp_path/'chatgpt';t=ticket(login.begin(root,'https://aevora.example'))
    assert login.complete(root,t['id'],t['capability'],{'error':code})=={'connected':False}
    assert phrase in login.status(root,t['id'])['message']
