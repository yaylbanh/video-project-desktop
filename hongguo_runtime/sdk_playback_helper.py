"""Persistent anonymous SDK playback session; private bounded JSON-lines IPC.

Pinned upstream protocol modules are bundled separately. No account/profile state
is read or written. EOF terminates even a blocked request or SDK computation.
"""
from __future__ import annotations
import email.utils
import json
import math
import os
from pathlib import Path
import queue
import re
import sys
import threading
import time
from urllib.parse import urlsplit

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT / 'sdk_vendor'))
import resolve_cli as upstream
import requests

MAX_LINE = 8192
MAX_OUTPUT = 2 * 1024 * 1024
ASSETS = ROOT / 'sdk_assets'
ALLOWED = {
    ('log.snssdk.com', '/service/2/device_register/'),
    ('mssdk.zijieapi.com', '/sdi/get_token'),
    ('api5-normal-sinfonlineb.fqnovel.com', '/novel/player/multi_video_model/player/v1'),
}
# Upstream diagnostics must never emit signed URLs or session material.
upstream.stage = lambda _name: None


class SafeError(Exception):
    def __init__(self, code, status=None, retry_after=0, retry_after_present=False):
        self.code = code
        self.status = status
        self.retry_after = retry_after
        self.retry_after_present = retry_after_present


def safe_error(error):
    if isinstance(error, SafeError):
        result = {'code': error.code}
        if type(error.status) is int and 200 <= error.status <= 599:
            result['status'] = error.status
        if error.retry_after:
            result['retry_after'] = error.retry_after
        if error.retry_after_present:
            result['retry_after_present'] = True
        return result
    if isinstance(error, requests.exceptions.SSLError):
        return {'code': 'TLS_ERROR', 'network_failure': 'TLS'}
    if isinstance(error, requests.exceptions.Timeout):
        return {'code': 'ETIMEDOUT'}
    if isinstance(error, requests.exceptions.ConnectionError):
        return {'code': 'ERR_NETWORK', 'network_failure': 'CONNECTION'}
    return {'code': 'INVALID_RESPONSE'}


def retry_seconds(value):
    if not isinstance(value, str) or not value.strip() or len(value) > 128:
        return 0
    try:
        seconds = int(value) if value.strip().isdigit() else email.utils.parsedate_to_datetime(value).timestamp() - time.time()
        return min(31 * 86400, max(0, math.ceil(seconds)))
    except (ValueError, TypeError, OverflowError):
        return 0


def send(url, headers, body, *, registration=False):
    parts = urlsplit(url)
    if (parts.scheme != 'https' or parts.username or parts.password or
            parts.port not in (None, 443) or (parts.hostname, parts.path) not in ALLOWED):
        raise SafeError('SECURITY_BLOCKED')
    if any(k.lower() in ('authorization', 'x-tt-token', 'x-tt-passport-csrf-token') for k in headers):
        raise SafeError('SECURITY_BLOCKED')
    if not isinstance(body, bytes) or len(body) > 1024 * 1024:
        raise SafeError('INVALID_REQUEST')
    started = time.monotonic()
    with requests.Session() as client:
        client.trust_env = False
        client.auth = None
        client.cookies.clear()
        client.headers.clear()
        prepared = client.prepare_request(requests.Request('POST', url, headers=headers, data=body))
        if prepared.url != url or prepared.body != body or client.get_adapter(url).max_retries.total != 0:
            raise SafeError('SECURITY_BLOCKED')
        with client.send(prepared, timeout=(30, 30), verify=True, allow_redirects=False, stream=True) as response:
            retry_header = response.headers.get('Retry-After', '')
            wait = retry_seconds(retry_header)
            if response.status_code != 200:
                raise SafeError('HTTP_REJECTED', response.status_code, wait, bool(retry_header.strip()))
            if retry_header.strip():
                raise SafeError('SERVER_WAIT', 200, wait, True)
            limit = 131072 if parts.path == '/sdi/get_token' else MAX_OUTPUT
            declared = response.headers.get('Content-Length', '')
            if declared.isdigit() and int(declared) > limit:
                raise SafeError('RESPONSE_TOO_LARGE')
            data = bytearray()
            for chunk in response.iter_content(32768):
                if len(data) + len(chunk) > limit:
                    raise SafeError('RESPONSE_TOO_LARGE')
                if time.monotonic() - started > 60:
                    raise SafeError('ETIMEDOUT')
                data.extend(chunk)
            if not data:
                raise SafeError('EMPTY_RESPONSE', 200)
            cookies = upstream.registration_cookies(response, client) if registration else None
    return bytes(data), cookies


upstream.send_prepared = lambda prepared: send(prepared.url, prepared.headers, prepared.body)[0]


class Session(upstream.SdkSession):
    def __init__(self, assets=ASSETS):
        super().__init__(assets)
        self.blocked = None
        self.retry_until = 0.0

    def _init_materials(self):
        if self.context is not None and self.sdk_core is not None:
            return
        if upstream.windows_cfg_enabled():
            raise SafeError('RUNTIME_MITIGATION_INCOMPATIBLE')
        self.assets = upstream.load_assets(self.cache, allow_download=False)
        self.materials = upstream.decode_app_config(self.assets.configuration)
        self.image = upstream.read_sdk_image(self.assets.image)
        self.sdk_core = upstream.SdkDigestCore(self.assets.image)
        url, body, headers, params = upstream.prepare_registration()
        payload, cookies = send(url, headers, body, registration=True)
        identity = upstream.parse_identity(payload)
        self.context = {'params': {**params, 'device_id': identity['device_id'], 'iid': identity['iid']}, 'cookies': cookies}

    def _bootstrap(self):
        self._init_materials()
        self._reset_core_if_needed()
        prepared = upstream.prepare_bootstrap(
            self.context, int(time.time() * 1000), materials=self.materials,
            image=self.image, core=self._core)
        result = upstream.exchange_response(upstream.send_prepared(prepared),
            common=self.materials.exchange_key, inner=self.image.exchange_inner_key)
        ladon = prepared.next_ladon
        if result.status == 202:
            # The protocol's explicit continuation keeps the same accepted session.
            prepared = upstream.prepare_bootstrap(
                self.context, int(time.time() * 1000), materials=self.materials,
                image=self.image, core=self._core, token=result.token, previous_ladon=ladon)
            result = upstream.exchange_response(upstream.send_prepared(prepared),
                common=self.materials.exchange_key, inner=self.image.exchange_inner_key)
            ladon = prepared.next_ladon
        if result.status != 200:
            self.blocked = SafeError('BUSINESS_REJECTED')
            raise self.blocked
        self.token = result.token
        self.ladon = ladon

    def _resolve_many(self, videos, content_type):
        ordered = upstream.normalize_videos(videos)
        self._reset_core_if_needed()
        playback = upstream.prepare_playback_batch_v5(
            self.context, ordered, int(time.time() * 1000), content_type=content_type,
            token=self.token, previous_ladon=self.ladon, materials=self.materials,
            image=self.image, core=self._core)
        self.ladon = playback.next_ladon
        payload = json.loads(upstream.send_prepared(playback))
        if not isinstance(payload, dict):
            raise SafeError('INVALID_RESPONSE')
        if payload.get('code') != 0:
            raise SafeError('BUSINESS_REJECTED')
        data = payload.get('data', {})
        entries = data.get(content_type, data) if isinstance(data, dict) else None
        if not isinstance(entries, dict):
            raise SafeError('INVALID_RESPONSE')
        models = {}
        for video in ordered:
            entry = entries.get(video)
            model = entry.get('video_model') if isinstance(entry, dict) else None
            if isinstance(model, str):
                try:
                    model = json.loads(model)
                except ValueError:
                    model = None
            if isinstance(model, dict):
                models[video] = model
        return models, playback.headers['User-Agent']

    def resolve_many(self, videos, content_type='1004'):
        ordered = upstream.normalize_videos(videos)
        if content_type not in ('1001', '1004'):
            raise SafeError('INVALID_REQUEST')
        if self.blocked is not None:
            raise self.blocked
        if self.retry_until > time.monotonic():
            raise SafeError('SERVER_WAIT', 429, math.ceil(self.retry_until - time.monotonic()), True)
        try:
            # Never reset an accepted identity or re-bootstrap after an error.
            if self.token is None:
                self._bootstrap()
            models, user_agent = self._resolve_many(ordered, content_type)
            return {video: {'model': models[video], 'userAgent': user_agent} for video in ordered if video in models}
        except SafeError as error:
            if error.retry_after:
                self.retry_until = time.monotonic() + error.retry_after
            if error.status in (401, 403) or (error.retry_after_present and not error.retry_after):
                self.blocked = error
            raise

    def resolve(self, video, content_type='1004'):
        result = self.resolve_many([video], content_type)
        if video not in result:
            raise SafeError('MISSING_MODEL')
        return result[video]


def emit(value):
    raw = json.dumps(value, separators=(',', ':'), ensure_ascii=True).encode('utf-8')
    if len(raw) > MAX_OUTPUT:
        raw = json.dumps({'id': value.get('id'), 'ok': False, 'error': {'code': 'RESPONSE_TOO_LARGE'}}).encode()
    sys.stdout.buffer.write(raw + b'\n')
    sys.stdout.buffer.flush()


def read_input(inbox):
    # A dedicated reader observes pipe closure even while requests/Unicorn are busy.
    while True:
        line = sys.stdin.buffer.readline(MAX_LINE + 2)
        if not line:
            os._exit(0)
        if len(line) > MAX_LINE or not line.endswith(b'\n'):
            os._exit(2)
        try:
            inbox.put_nowait(json.loads(line))
        except (ValueError, queue.Full):
            os._exit(2)


def serve(*, block=False):
    inbox = queue.Queue(maxsize=2)
    threading.Thread(target=read_input, args=(inbox,), daemon=True).start()
    session = Session()
    while True:
        value = inbox.get()
        request_id = value.get('id') if isinstance(value, dict) else None
        try:
            batch = isinstance(value, dict) and 'video_ids' in value
            videos = value.get('video_ids') if batch else [value.get('video_id')] if isinstance(value, dict) else None
            if (not isinstance(value, dict) or type(request_id) is not int or request_id < 1 or
                    (batch and 'video_id' in value) or not isinstance(videos, list) or not 1 <= len(videos) <= 8 or
                    any(not isinstance(video, str) or not re.fullmatch(r'[1-9][0-9]{7,23}', video) for video in videos) or
                    len(set(videos)) != len(videos) or
                    type(value.get('timeout_ms')) is not int or not 1000 <= value['timeout_ms'] <= 120000):
                raise SafeError('INVALID_REQUEST')
            timer = threading.Timer(value['timeout_ms'] / 1000 + 1, lambda: os._exit(124))
            timer.daemon = True
            timer.start()
            try:
                if block:
                    emit({'id': request_id, 'stage': 'blocked'})
                    threading.Event().wait()
                if batch:
                    models = session.resolve_many(videos, '1004')
                    results = {video: {'ok': True, **models[video]} if video in models else
                               {'ok': False, 'error': {'code': 'MISSING_MODEL'}} for video in videos}
                    emit({'id': request_id, 'ok': True, 'results': results})
                else:
                    result = session.resolve(videos[0], '1004')
                    emit({'id': request_id, 'ok': True, 'video_id': videos[0], **result})
            finally:
                timer.cancel()
        except Exception as error:
            emit({'id': request_id, 'ok': False, 'error': safe_error(error)})


def offline_test():
    if upstream.windows_cfg_enabled():
        raise SafeError('RUNTIME_MITIGATION_INCOMPATIBLE')
    assets = upstream.load_assets(ASSETS, allow_download=False)
    materials = upstream.decode_app_config(assets.configuration)
    image = upstream.read_sdk_image(assets.image)
    core = upstream.SdkDigestCore(assets.image)
    _, _, _, params = upstream.prepare_registration(now_ms=1800000000000)
    params.update(device_id='12345678', iid='87654321')
    prepared = upstream.prepare_bootstrap(
        {'params': params, 'cookies': {}}, 1800000000000, materials=materials,
        image=image, core=lambda payload, selector, seconds: core.digest(payload, selector, seconds)[0][:16])
    if urlsplit(prepared.url).hostname != 'mssdk.zijieapi.com' or len(prepared.body) > 131072:
        raise SafeError('INVALID_RESPONSE')
    emit({'ok': True, 'offline': True, 'body_bytes': len(prepared.body)})


if __name__ == '__main__':
    try:
        if sys.argv[1:] == ['--offline-test']:
            offline_test()
        elif sys.argv[1:] in (['--serve'], ['--offline-block']):
            serve(block=sys.argv[1] == '--offline-block')
        else:
            raise SafeError('INVALID_REQUEST')
    except Exception as error:
        emit({'ok': False, 'error': safe_error(error)})
        raise SystemExit(1)
