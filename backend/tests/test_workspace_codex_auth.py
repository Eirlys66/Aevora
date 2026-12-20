"""Reuse only an explicitly pinned CLI account's current access credentials."""
import base64
import dataclasses
import hashlib
import json
import os
import time
import pytest
from test_workspace_codex import config
from codex_bridge.auth_cache import read_login,sync_login
from codex_bridge.diagnostics import RpcError


def source_login(tmp_path,*,account='account-one',expires=None):
    path=tmp_path/'auth.json'
    claims={'exp':time.time()+3600 if expires is None else expires,'https://api.openai.com/auth':{'chatgpt_account_id':account}}
    jwt='header.'+base64.urlsafe_b64encode(json.dumps(claims).encode()).decode().rstrip('=')+'.signature'
    path.write_text(json.dumps({'auth_mode':'chatgpt','tokens':{'access_token':jwt,'id_token':'identity','account_id':account,'refresh_token':'LONG_LIVED_SECRET'}}))
    path.chmod(0o600)
    return path,hashlib.sha256(account.encode()).hexdigest()


def test_access_only_copy_preserves_original_login_and_separate_state(config,tmp_path):
    path,pin=source_login(tmp_path);before=path.read_bytes()
    cfg=dataclasses.replace(config,auth_source=path,auth_account=pin)
    sync_login(cfg)
    copied=json.loads((cfg.home/'auth.json').read_text())
    assert copied['tokens']['refresh_token']==''
    assert copied['tokens']['access_token'] and copied['tokens']['id_token']=='identity'
    assert path.read_bytes()==before
    assert os.stat(cfg.home/'auth.json').st_mode & 0o777==0o600
    assert 'LONG_LIVED_SECRET' not in (cfg.home/'auth.json').read_text()
    # Agent-side mounts expose private home, not the original CLI directory or host socket.
    assert str(path) not in cfg.command()


@pytest.mark.parametrize('fault',['expired','changed-account','permissions','symlink','not-chatgpt'])
def test_bad_or_changed_source_fails_closed_without_using_old_private_login(config,tmp_path,fault):
    path,pin=source_login(tmp_path)
    if fault=='expired':path,pin=source_login(tmp_path,expires=time.time()-1)
    if fault=='changed-account':pin=hashlib.sha256(b'different-account').hexdigest()
    if fault=='permissions':path.chmod(0o644)
    if fault=='symlink':
        linked=tmp_path/'linked.json';linked.symlink_to(path);path=linked
    if fault=='not-chatgpt':path.write_text('{"auth_mode":"apikey"}')
    cfg=dataclasses.replace(config,auth_source=path,auth_account=pin)
    with pytest.raises(RpcError) as error:sync_login(cfg)
    assert error.value.category=='auth'
    assert 'LONG_LIVED_SECRET' not in str(error.value)


def test_sync_reads_original_cli_renewals_and_replaces_private_links_safely(config,tmp_path):
    path,pin=source_login(tmp_path)
    cfg=dataclasses.replace(config,auth_source=path,auth_account=pin)
    sync_login(cfg);first=(cfg.home/'auth.json').read_bytes()
    path,pin=source_login(tmp_path,expires=time.time()+7200)
    outside=tmp_path/'outside';outside.write_text('keep')
    (cfg.home/'auth.json').unlink();(cfg.home/'auth.json').symlink_to(outside)
    sync_login(cfg)
    assert outside.read_text()=='keep' and not (cfg.home/'auth.json').is_symlink()
    assert (cfg.home/'auth.json').read_bytes()!=first


def test_without_reuse_source_keeps_dedicated_login(config):
    target=config.home/'auth.json';target.write_text('dedicated')
    sync_login(config)
    assert target.read_text()=='dedicated'
