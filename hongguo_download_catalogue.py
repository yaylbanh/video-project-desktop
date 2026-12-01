"""Bounded App catalogue reader for incomplete public website episode lists.

The video_detail request profile/body follows hongguo-drama 8.5:
https://github.com/jackotom/hongguo-drama/blob/main/src/native/app-source.js
Only catalogue fields cross the process boundary; playback/session data does not.
The existing verified runtime supplies transport, anonymous registration and signing.
"""
from __future__ import annotations

import json
import shutil
import subprocess

from hongguo_download_source import ID_PATTERN, PlaybackClient, SourceError, _playback_error


MAX_OUTPUT = 2 * 1024 * 1024

_CATALOGUE_JS = r"""
'use strict';
const fs = require('node:fs');
const zlib = require('node:zlib');
const control = new AbortController();
const deadline = Date.now() + 30000;
const timer = setTimeout(() => control.abort(), 30000);
let worker;
function fail(code) { return Object.assign(new Error(code), {code}); }
function object(value) { return value !== null && typeof value === 'object' && !Array.isArray(value); }
function scalars(value, names) {
  const result = {};
  for (const key of names) {
    if (!Object.hasOwn(value, key)) continue;
    const raw = value[key];
    // Keep invalid present values as null so identity/availability validation
    // fails closed instead of turning a malformed field into an absent one.
    result[key] = raw === null || ['string', 'number', 'boolean'].includes(typeof raw) ? raw : null;
  }
  return result;
}
function catalogue(payload) {
  if (!object(payload) || payload.code !== 0) throw fail('BUSINESS_REJECTED');
  const detail = payload.data?.video_data;
  if (!object(detail) || !Array.isArray(detail.video_list) || detail.video_list.length > 10000) {
    throw fail('INVALID_RESPONSE');
  }
  const result = scalars(detail, ['series_id', 'series_title', 'episode_cnt', 'series_cover',
    'series_intro', 'record_number', 'episode_right_text', 'first_visible_time']);
  result.video_list = detail.video_list.map(row => object(row)
    ? scalars(row, ['vid', 'vid_index', 'series_id', 'title', 'disable_play']) : null);
  if (Array.isArray(detail.tags)) {
    result.tags = detail.tags.slice(0, 100).filter(value => typeof value === 'string');
  }
  if (object(detail.series_episode_info)) {
    result.series_episode_info = scalars(detail.series_episode_info, ['series_status', 'episode_total_cnt']);
  }
  if (Array.isArray(detail.celebrities)) {
    result.celebrities = detail.celebrities.slice(0, 200).filter(object)
      .map(person => scalars(person, ['nickname', 'sub_title', 'celebrity_id', 'is_label']));
  }
  return {code: payload.code, data: {video_data: result}};
}
function emit(value) {
  let output = JSON.stringify(value);
  if (Buffer.byteLength(output) > 2 * 1024 * 1024) {
    output = JSON.stringify({ok: false, error: {code: 'RESPONSE_TOO_LARGE'}});
  }
  process.stdout.write(output + '\n');
}
(async () => {
  const input = fs.readFileSync(0, 'utf8');
  if (Buffer.byteLength(input) > 4096) throw fail('INVALID_REQUEST');
  const value = JSON.parse(input);
  const sid = value?.series_id;
  if (typeof sid !== 'string' || !/^\d{8,24}$/.test(sid)) throw fail('INVALID_REQUEST');
  worker = require('./worker.cjs');
  const app = worker.loadModule('./app-source');
  const device = worker.loadModule('./playback-device');
  const signer = worker.loadModule('./playback-signature-v5');
  const identity = await device.registerPlaybackDevice(app.requestJson, {signal: control.signal});
  if (control.signal.aborted || Date.now() >= deadline) throw fail('ETIMEDOUT');
  const body = zlib.gzipSync(Buffer.from(JSON.stringify({
    series_id: sid,
    biz_param: {caller_scene: 'single_col', detail_page_version: 0, from_video_id: '',
      need_all_video_definition: false, need_mp4_align: false, source: 4, video_id_type: 1},
  })));
  const values = {
    aid: '8662', app_name: 'novelread', version_code: '74532', version_name: '7.4.5.32',
    update_version_code: '74532', manifest_version_code: '74532', os: 'android', ssmix: 'a',
    channel: 'update_64', device_platform: 'android', device_type: '25053RT47C',
    device_brand: 'Redmi', os_version: '16', os_api: '36', ac: 'wifi', language: 'zh',
    host_abi: 'arm64-v8a', iid: identity.iid, cdid: identity.cdid, device_id: identity.device_id,
  };
  const request = signer.signPlaybackV5(
    'https://api5-normal-sinfonlineb.fqnovel.com/novel/player/video_detail/v1/', values, body);
  const response = await app.requestJson(request.url, {
    method: 'POST', data: body,
    headers: {...request.headers, 'User-Agent': 'okhttp/4.12.0', Accept: 'application/json',
      'Content-Type': 'application/json; charset=utf-8', 'Content-Encoding': 'gzip'},
    preserveLargeIntegerFields: ['series_id', 'vid', 'celebrity_id'],
  }, deadline, control.signal);
  if (control.signal.aborted || Date.now() >= deadline) throw fail('ETIMEDOUT');
  emit({ok: true, payload: catalogue(response)});
})().catch(error => {
  if (control.signal.aborted) error = fail('ETIMEDOUT');
  emit({ok: false, error: worker ? worker.safeError(error) : {code: 'INVALID_REQUEST'}});
}).finally(() => clearTimeout(timer));
"""


def fetch_app_catalogue(series_id: str) -> dict:
    """Read one film without exposing source messages, URLs or session material."""
    if not isinstance(series_id, str) or not ID_PATTERN.fullmatch(series_id):
        raise SourceError("Mã phim Hongguo không hợp lệ.", code="INVALID_REQUEST")
    runtime = PlaybackClient.runtime_dir()
    bundled = runtime / "node.exe"
    node = str(bundled) if bundled.is_file() else shutil.which("node")
    if not node or not (runtime / "worker.cjs").is_file():
        raise SourceError("Thiếu bộ đọc danh sách tập Hongguo. Hãy dùng bản chương trình đầy đủ.",
                          code="SOURCE_INTEGRITY")
    try:
        completed = subprocess.run(
            [node, "-e", _CATALOGUE_JS], cwd=runtime,
            input=json.dumps({"series_id": series_id}).encode("utf-8"),
            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=40,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
    except subprocess.TimeoutExpired:
        raise SourceError("Đọc danh sách tập Hongguo quá thời gian chờ; hãy thử lại.",
                          code="ETIMEDOUT", retryable=True) from None
    except OSError:
        raise SourceError("Không khởi động được bộ đọc danh sách tập Hongguo. Kiểm tra bản chương trình đầy đủ.",
                          code="PROVIDER_UNAVAILABLE", retryable=True) from None
    if completed.returncode:
        raise SourceError("Bộ đọc danh sách tập Hongguo chưa hoạt động đúng; hãy mở lại chương trình.",
                          code="PROVIDER_UNAVAILABLE", retryable=True)
    if len(completed.stdout) > MAX_OUTPUT:
        raise _playback_error({"code": "RESPONSE_TOO_LARGE"})
    try:
        result = json.loads(completed.stdout)
    except (TypeError, ValueError, UnicodeError):
        raise _playback_error({"code": "INVALID_RESPONSE"}) from None
    if not isinstance(result, dict):
        raise _playback_error({"code": "INVALID_RESPONSE"})
    if result.get("ok") is not True:
        raise _playback_error(result.get("error"))
    payload = result.get("payload")
    if not isinstance(payload, dict):
        raise _playback_error({"code": "INVALID_RESPONSE"})
    return payload
