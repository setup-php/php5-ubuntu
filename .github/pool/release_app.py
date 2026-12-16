"""Short-lived installation credentials for the trusted controller only."""
import base64
import json
import os
import subprocess
import tempfile
import threading
import time
import urllib.request
from datetime import datetime

_lock = threading.Lock()
_tokens = {}


def _encode(data):
    return base64.urlsafe_b64encode(data).rstrip(b'=')


def _jwt(now):
    claims = {'iss': os.environ['RELEASE_APP_ID'], 'iat': now - 60, 'exp': now + 540}
    data = _encode(b'{"alg":"RS256","typ":"JWT"}') + b'.' + _encode(json.dumps(claims).encode())
    with tempfile.NamedTemporaryFile() as key:
        key.write(os.environ['RELEASE_APP_PRIVATE_KEY'].encode())
        key.flush()
        signature = subprocess.check_output(['openssl', 'dgst', '-sha256', '-sign', key.name], input=data)
    return (data + b'.' + _encode(signature)).decode()


def token(owner='setup-php', refresh=False):
    with _lock:
        now = int(time.time())
        expires, value = _tokens.get(owner, (0, None))
        if expires > now + 300 and not refresh:
            return value
        installation = int(json.loads(os.environ['RELEASE_APP_INSTALLATIONS'])[owner])
        scope = SCOPES[owner]
        request = urllib.request.Request(
            f'https://api.github.com/app/installations/{installation}/access_tokens',
            data=json.dumps(scope).encode(),
            headers={'Authorization': 'Bearer ' + _jwt(now), 'Accept': 'application/vnd.github+json',
                     'Content-Type': 'application/json'})
        with urllib.request.urlopen(request, timeout=30) as response:
            result = json.load(response)
        value = result['token']
        if os.environ.get('GITHUB_ACTIONS') == 'true':
            print('::add-mask::' + value, flush=True)
        expires = datetime.fromisoformat(result['expires_at'].replace('Z', '+00:00')).timestamp()
        _tokens[owner] = (expires, value)
        return value


HOST = 'setup-php/php5-ubuntu'
SCOPES = {'setup-php': {
    'repositories': [HOST.split('/')[1],HOST.split('/')[1]+'-security'],
    'permissions': {'actions':'write','administration':'write','environments':'write','contents':'read'}
}}
