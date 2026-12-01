// SPDX-License-Identifier: GPL-3.0-only
// Isolated candidate adapted from pinned N3urda/hongguoTV MobilePlayback.kt.
// Returns an exact-episode model only; the existing media parser must still
// validate duration, encryption, destination, codec and requested resolution.
'use strict';

const crypto = require('node:crypto');
const {gzipSync} = require('node:zlib');
const ENDPOINT = 'https://api5-normal-sinfonlinea.fqnovel.com/novel/player/multi_video_model/player/v1';
const USER_AGENT = 'com.phoenix.read/73932 (Linux; U; Android 12; zh_CN_#Hans; PGT-AN10; Build/V417IR;tt-ok/3.12.13.20)';
const MAX_MODEL_BYTES = 2 * 1024 * 1024;

function fail(code) { return Object.assign(new Error(code), {code}); }
function record(value) { return value !== null && typeof value === 'object' && !Array.isArray(value); }
function active(signal) { if (signal?.aborted) throw fail('ERR_CANCELED'); }
function defaultSigner(...args) { return require('./playback-signature-v5').signPlaybackV5(...args); }

function buildMobilePlaybackRequest(vid, {identity, now = Date.now(), signer = defaultSigner} = {}) {
  if (typeof vid !== 'string' || !/^[0-9]{1,30}$/.test(vid) ||
      !record(identity) || !['device_id', 'iid'].every(key =>
        typeof identity[key] === 'string' && /^[1-9][0-9]{0,29}$/.test(identity[key])) ||
      typeof identity.cdid !== 'string' || !identity.cdid || identity.cdid.length > 128 ||
      /[\x00-\x20\x7f]/.test(identity.cdid) || !Number.isSafeInteger(now) || now <= 0 ||
      typeof signer !== 'function') throw fail('INVALID_REQUEST');
  // Deliberately copy only the registered anonymous identifiers. Account state,
  // arbitrary device fields and cookies cannot enter this request.
  const values = {
    aid: '8662', app_name: 'novelread', version_code: '74332', version_name: '7.4.3.32',
    channel: 'vivo_8662_64', device_platform: 'android', device_type: 'PGT-AN10',
    os_version: '12', update_version_code: '74332', iid: identity.iid, cdid: identity.cdid,
    device_id: identity.device_id, _rticket: String(now),
  };
  const expectedValues = Object.entries(values);
  const payload = {
    biz_param: {
      detail_page_version: 0, device_level: 3, disable_digg_stat: false,
      disable_video_relate_book: false, need_all_video_definition: true,
      need_mp4_align: false, use_os_player: false, use_server_dns: false, video_platform: 1024,
    },
    mixed_video_id_map: {'1004': [vid]}, dr_scene: 'player',
  };
  const body = gzipSync(Buffer.from(JSON.stringify(payload), 'utf8'));
  const signed = signer(ENDPOINT, values, Buffer.from(body), now);
  if (!record(signed) || typeof signed.url !== 'string' || !record(signed.headers) ||
      !Buffer.isBuffer(signed.body) || !signed.body.equals(body)) throw fail('SOURCE_INTEGRITY');
  let url;
  try { url = new URL(signed.url); } catch (_) { throw fail('SOURCE_INTEGRITY'); }
  if (url.origin + url.pathname !== ENDPOINT || url.username || url.password || url.hash ||
      Array.from(url.searchParams).length !== expectedValues.length) throw fail('SOURCE_INTEGRITY');
  for (const [key, value] of expectedValues) {
    const actual = url.searchParams.getAll(key);
    if (actual.length !== 1 || (key !== '_rticket' && actual[0] !== value)) throw fail('SOURCE_INTEGRITY');
    if (key === '_rticket' && (!/^[0-9]+$/.test(actual[0]) || !Number.isSafeInteger(Number(actual[0])) ||
        Number(actual[0]) < now || Number(actual[0]) > now + 1023)) throw fail('SOURCE_INTEGRITY');
  }
  const signature = {};
  const allowed = new Set(['x-khronos', 'x-helios', 'x-medusa', 'content-type', 'x-ss-stub']);
  for (const [key, value] of Object.entries(signed.headers)) {
    const name = key.toLowerCase();
    if (!allowed.has(name) || Object.hasOwn(signature, name) || typeof value !== 'string' ||
        !value || value.length > 16384 || /[\r\n\x00]/.test(value)) throw fail('SOURCE_INTEGRITY');
    signature[name] = value;
  }
  const digest = crypto.createHash('md5').update(body).digest('hex').toUpperCase();
  if (signature['x-khronos'] !== String(Math.floor(now / 1000)) ||
      !signature['x-helios'] || !signature['x-medusa'] ||
      signature['x-ss-stub'] !== digest || signature['content-type'] !== 'application/json; charset=utf-8')
    throw fail('SOURCE_INTEGRITY');
  return {url: signed.url, method: 'POST', body,
    headers: {'User-Agent': USER_AGENT, Accept: 'application/json', 'Content-Encoding': 'gzip', ...signature}};
}

function selectMobilePlaybackModel(payload, vid) {
  if (!record(payload)) throw fail('INVALID_RESPONSE');
  // Neither capitalization may hide a nonzero business rejection.
  let malformedStatus = false;
  for (const key of ['code', 'Code']) {
    if (!Object.hasOwn(payload, key)) continue;
    const raw = payload[key];
    if ((typeof raw !== 'number' && (typeof raw !== 'string' || !/^-?[0-9]+$/.test(raw))) ||
        !Number.isSafeInteger(Number(raw))) { malformedStatus = true; continue; }
    if (Number(raw) !== 0) throw fail('BUSINESS_REJECTED');
  }
  if (malformedStatus || !record(payload.data)) throw fail('INVALID_RESPONSE');
  const entries = Object.hasOwn(payload.data, '1004') ? payload.data['1004'] : payload.data;
  if (!record(entries)) throw fail('INVALID_RESPONSE');
  if (!Object.hasOwn(entries, vid) || !record(entries[vid]) || !Object.hasOwn(entries[vid], 'video_model'))
    throw fail('MISSING_MODEL');
  let model = entries[vid].video_model;
  if (typeof model === 'string') {
    if (Buffer.byteLength(model, 'utf8') > MAX_MODEL_BYTES) throw fail('RESPONSE_TOO_LARGE');
    try { model = JSON.parse(model); } catch (_) { throw fail('INVALID_RESPONSE'); }
  }
  if (!record(model) || !Object.keys(model).length) throw fail('INVALID_RESPONSE');
  return model;
}

async function fetchMobilePlaybackModel(vid, {identity, requestJson, signal,
    deadline = Date.now() + 12000, now = Date.now(), signer = defaultSigner} = {}) {
  active(signal);
  if (typeof requestJson !== 'function' || !Number.isFinite(deadline)) throw fail('INVALID_REQUEST');
  if (Date.now() >= deadline) throw fail('ETIMEDOUT');
  const request = buildMobilePlaybackRequest(vid, {identity, now, signer});
  active(signal);
  if (Date.now() >= deadline) throw fail('ETIMEDOUT');
  const response = await requestJson(request.url,
    {method: request.method, headers: request.headers, data: request.body}, deadline, signal);
  active(signal);
  if (Date.now() >= deadline) throw fail('ETIMEDOUT');
  return selectMobilePlaybackModel(response, vid);
}

module.exports = {buildMobilePlaybackRequest, fetchMobilePlaybackModel, selectMobilePlaybackModel, ENDPOINT, USER_AGENT};
