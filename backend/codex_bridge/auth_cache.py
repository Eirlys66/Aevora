"""Reuse an explicitly selected CLI login without duplicating its refresh token.

The original CLI owns renewal. Only its current access/id tokens enter the private
home; the original cache, configuration and rollout files are never writable here.
"""
from __future__ import annotations
import base64
import fcntl
import hashlib
import json
import os
from pathlib import Path
import stat
import tempfile
import time
from datetime import datetime, timezone
from .diagnostics import RpcError


def read_login(path: Path, uid: int, fingerprint=''):
    fd=os.open(path,os.O_RDONLY|os.O_NOFOLLOW|os.O_NONBLOCK)
    try:
        st=os.fstat(fd)
        if not stat.S_ISREG(st.st_mode) or st.st_uid!=uid or st.st_mode & 0o077 or st.st_size>65536:
            raise ValueError('unsafe login cache')
        with os.fdopen(fd,'rb',closefd=False) as source: data=json.loads(source.read(65537))
        tokens=data.get('tokens',{})
        account=tokens.get('account_id');access=tokens.get('access_token');identity=tokens.get('id_token')
        if data.get('auth_mode')!='chatgpt' or not all(isinstance(v,str) and v for v in (account,access,identity)):
            raise ValueError('no ChatGPT login')
        digest=hashlib.sha256(account.encode()).hexdigest()
        if fingerprint and digest!=fingerprint: raise ValueError('login account changed')
        claims=json.loads(base64.urlsafe_b64decode(access.split('.')[1]+'==='))
        # The upstream verifies the signature. Locally fail closed on stale or mismatched identity.
        if not isinstance(claims.get('exp'),(int,float)) or claims['exp']<time.time()+60:
            raise ValueError('source CLI must renew login')
        claim_account=claims.get('https://api.openai.com/auth',{}).get('chatgpt_account_id')
        if claim_account and claim_account!=account: raise ValueError('login identity mismatch')
        return {'auth_mode':'chatgpt','OPENAI_API_KEY':None,
                'tokens':{'access_token':access,'id_token':identity,'refresh_token':'','account_id':account},
                'last_refresh':datetime.now(timezone.utc).isoformat()},digest
    finally:os.close(fd)


def sync_login(config):
    if not config.auth_source: return
    try:
        value,_=read_login(config.auth_source,config.api_uid,config.auth_account)
        # Metadata and inference processes may start together. Only the trusted host reads source auth.
        with (config.state/'control/login.lock').open('a') as lock:
            fcntl.flock(lock,fcntl.LOCK_EX)
            target=config.home/'auth.json'
            # Always replace model-writable state; never follow a link from the private home.
            fd,name=tempfile.mkstemp(prefix='.login-',dir=config.home)
            try:
                with os.fdopen(fd,'w') as dest:
                    json.dump(value,dest);dest.flush();os.fsync(dest.fileno())
                os.replace(name,target)
                directory=os.open(config.home,os.O_RDONLY|os.O_DIRECTORY)
                try:os.fsync(directory)
                finally:os.close(directory)
            finally:
                if os.path.exists(name):os.unlink(name)
    except Exception:
        raise RpcError({'codexErrorInfo':'unauthorized'}) from None
