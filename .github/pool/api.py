"""Controller-only API client. No response bodies or credentials in public logs."""
import base64
import ctypes
import ctypes.util
import json
import os
import threading
import time
import urllib.error
import urllib.request

import release_app


class Throttled(RuntimeError):
    pass


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self,*args):
        return None


def seal(public_key, value):
    # Use the environment's public key once for the whole batch.
    sodium = ctypes.CDLL(ctypes.util.find_library('sodium') or 'libsodium.so.23')
    if sodium.sodium_init() < 0:
        raise RuntimeError('Cannot initialize libsodium')
    key = base64.b64decode(public_key,validate=True)
    raw = value.encode()
    if len(key)!=32 or not raw or len(raw)>48000:
        raise ValueError('Invalid runner configuration')
    encrypted = ctypes.create_string_buffer(len(raw)+48)
    if sodium.crypto_box_seal(encrypted,raw,ctypes.c_ulonglong(len(raw)),key):
        raise RuntimeError('Cannot encrypt configuration')
    return base64.b64encode(encrypted.raw).decode()


class GitHub:
    def __init__(self):
        self.until = 0
        self.cache = {}
        self.lock = threading.Lock()
        self.fallback = os.environ.pop('RELEASE_FALLBACK_PAT','')
        self.blocked = False

    def request(self, route, method='GET', body=None, *, missing=False, cache=False):
        if not route.startswith('repos/setup-php/') or '..' in route:
            raise ValueError('Invalid route')
        headers = {'Accept':'application/vnd.github+json','Content-Type':'application/json'}
        if cache and route in self.cache:
            headers['If-None-Match'] = self.cache[route][0]
        for attempt in range(4):
            if self.blocked:
                raise Throttled('Runner API paused')
            switched = time.time() < self.until
            token = self.fallback if switched else release_app.token()
            if not token:
                raise Throttled('No release quota available')
            request = urllib.request.Request('https://api.github.com/'+route,method=method,
                data=json.dumps(body).encode() if body is not None else None,
                headers={**headers,'Authorization':'Bearer '+token})
            try:
                with urllib.request.build_opener(NoRedirect).open(request,timeout=45) as response:
                    data = json.loads(response.read() or b'null')
                    if cache and response.headers.get('ETag'):
                        self.cache[route] = response.headers['ETag'],data
                    return data
            except urllib.error.HTTPError as error:
                if error.code==304 and cache and route in self.cache:
                    return self.cache[route][1]
                if error.code==404 and missing:
                    return None
                if error.code in (403,429):
                    remaining = error.headers.get('X-RateLimit-Remaining')
                    retry = error.headers.get('Retry-After')
                    if remaining=='0' and not retry and not switched and self.fallback and attempt<3:
                        with self.lock:
                            if self.until<=time.time():
                                print('App quota exhausted. Switching controller budget until reset.',flush=True)
                            self.until=max(self.until,time.time()+2,int(error.headers.get('X-RateLimit-Reset',0))+2)
                        continue
                    if retry or remaining=='0' or error.code==429:
                        self.blocked=True
                        raise Throttled('Runner API throttled. Stop this supply run.') from None
                if method!='GET' or error.code not in (500,502,503,504) or attempt==3:
                    raise RuntimeError(f'GitHub {method} failed with HTTP {error.code}') from None
            except (OSError,ValueError):
                # Never replay a dispatch or JIT operation on an ambiguous result.
                if method!='GET' or attempt==3:
                    raise RuntimeError(f'GitHub {method} did not return a usable response') from None
            time.sleep(2**attempt)

    def pages(self,route,field):
        result=[]
        for page in range(1,101):
            part=self.request(route+('&' if '?' in route else '?')+f'per_page=100&page={page}',cache=True)
            result.extend(part[field])
            if len(part[field])<100 or len(result)>=part['total_count']:
                return result
        raise RuntimeError('Truncated inventory')
