#!/usr/bin/python3
"""Run only inside the isolated runner unit; keeps standard stdio MCP compatible."""
import json
import os
from pathlib import Path
import tempfile


def main():
    data = json.loads((Path(os.environ['CREDENTIALS_DIRECTORY']) / 'stdio').read_text())
    manifest = data['manifest']
    # The transport uses stdin for MCP. Environment-based servers still receive
    # their own env AFTER uid drop and namespace setup, never in root helpers.
    env = {k: os.environ[k] for k in ('HOME','PATH','LANG','TZ') if k in os.environ}
    env.update(manifest.get('env') or {})
    with tempfile.TemporaryFile() as requests:
        requests.write(data['requests'].encode())
        requests.seek(0)
        os.dup2(requests.fileno(),0)
        os.execvpe(manifest['command'],[manifest['command'],*(manifest.get('args') or [])],env)


if __name__ == '__main__':
    main()
