// SPDX-License-Identifier: GPL-3.0-only
'use strict';
const test = require('node:test');
const assert = require('node:assert/strict');
const crypto = require('node:crypto');
const {gunzipSync} = require('node:zlib');
const {buildMobilePlaybackRequest, fetchMobilePlaybackModel, selectMobilePlaybackModel, ENDPOINT, USER_AGENT} = require('./mobile-playback-v5');
const VID = '7704256756418890777', OTHER = '7704256756418890778';
const identity = {device_id: '1234567890123456', iid: '1234567890123457', cdid: 'synthetic-device', cookie: 'must-not-forward'};
const NOW = 1794830400123;
const model = {video_id: 'synthetic-media-id', video_duration: 92.5, video_list: {video_1: {width: 1920, height: 1080}}};
function payload(typed = true, string = false, id = VID) {
  const entries = {[id]: {video_model: string ? JSON.stringify(model) : model}};
  return {code: 0, data: typed ? {'1004': entries} : entries};
}
function signer(base, values, body, now) {
  const params = new URLSearchParams({...values, _rticket: String(now + 12)});
  return {url: base + '?' + params, body,
    headers: {'x-khronos': String(Math.floor(now / 1000)), 'x-helios': 'synthetic-helios',
      'x-medusa': 'synthetic-medusa', 'Content-Type': 'application/json; charset=utf-8',
      'x-ss-stub': crypto.createHash('md5').update(body).digest('hex').toUpperCase()}};
}
function errorCode(code) { return error => error.code === code; }

test('real v5 signer integrates with adapter using the final query and exact compressed body', () => {
  const {branchV5} = require('./playback-signature-v5');
  const request = buildMobilePlaybackRequest(VID, {identity, now: NOW});
  const url = new URL(request.url);
  assert.equal(branchV5(url.search.slice(1), request.body, Math.floor(NOW / 1000)), 0);
  assert.ok(Buffer.from(request.headers['x-medusa'], 'base64').length > 100);
  assert.ok(Buffer.from(request.headers['x-helios'], 'base64').length > 16);
  assert.equal(JSON.parse(gunzipSync(request.body)).mixed_video_id_map['1004'][0], VID);
});

test('request binds exact gzip body and registered IDs to final signer-selected query', () => {
  let signing;
  const request = buildMobilePlaybackRequest(VID, {identity, now: NOW, signer: (...args) => {
    signing = args;
    return signer(...args);
  }});
  assert.equal(signing[0], ENDPOINT);
  assert.equal(signing[3], NOW);
  assert.deepEqual(request.body, signing[2]);
  const url = new URL(request.url);
  assert.equal(url.origin + url.pathname, ENDPOINT);
  assert.deepEqual(Object.fromEntries(url.searchParams), {
    aid: '8662', app_name: 'novelread', version_code: '74332', version_name: '7.4.3.32',
    channel: 'vivo_8662_64', device_platform: 'android', device_type: 'PGT-AN10', os_version: '12',
    update_version_code: '74332', iid: identity.iid, cdid: identity.cdid, device_id: identity.device_id,
    _rticket: String(NOW + 12),
  });
  assert.deepEqual(JSON.parse(gunzipSync(request.body)), {
    biz_param: {detail_page_version: 0, device_level: 3, disable_digg_stat: false,
      disable_video_relate_book: false, need_all_video_definition: true, need_mp4_align: false,
      use_os_player: false, use_server_dns: false, video_platform: 1024},
    mixed_video_id_map: {'1004': [VID]}, dr_scene: 'player',
  });
  assert.equal(request.method, 'POST');
  assert.equal(request.headers['User-Agent'], USER_AGENT);
  assert.equal(request.headers['Content-Encoding'], 'gzip');
  assert.equal(request.headers['x-ss-stub'], crypto.createHash('md5').update(request.body).digest('hex').toUpperCase());
  assert.ok(!Object.keys(request.headers).some(key => /cookie|authorization/i.test(key)));
  assert.ok(!request.url.includes('must-not-forward'));
});

test('supports documented nested and flat maps and string/object models, exact ID only', () => {
  for (const nested of [false, true]) for (const encoded of [false, true]) {
    assert.deepEqual(selectMobilePlaybackModel(payload(nested, encoded), VID), model);
    assert.throws(() => selectMobilePlaybackModel(payload(nested, encoded, OTHER), VID), errorCode('MISSING_MODEL'));
  }
  assert.throws(() => selectMobilePlaybackModel({code: 0, data: {'1004': null, [VID]: {video_model: model}}}, VID), errorCode('INVALID_RESPONSE'));
  assert.throws(() => selectMobilePlaybackModel({code: 0, data: {'1004': {[OTHER]: {video_model: model}}, [VID]: {video_model: model}}}, VID), errorCode('MISSING_MODEL'));
});

test('rejects every nonzero business status without choosing media', () => {
  for (const codes of [{code: 1}, {Code: 110001}, {code: 0, Code: '110001'}, {code: 110001, Code: 0},
      {code: 'bad', Code: 110001}]) {
    assert.throws(() => selectMobilePlaybackModel({...payload(), ...codes}, VID), errorCode('BUSINESS_REJECTED'));
  }
  for (const code of [null, true, 'bad', {}, 0.5]) {
    assert.throws(() => selectMobilePlaybackModel({...payload(), code}, VID), errorCode('INVALID_RESPONSE'));
  }
});

test('malformed or oversized models cannot reach the existing media parser', () => {
  for (const value of [null, [], {}, 42, 'bad-json', 'null', '[]', '{}']) {
    const response = {code: 0, data: {'1004': {[VID]: {video_model: value}}}};
    assert.throws(() => selectMobilePlaybackModel(response, VID), errorCode('INVALID_RESPONSE'));
  }
  assert.throws(() => selectMobilePlaybackModel({code: 0, data: {'1004': {[VID]: {video_model: 'x'.repeat(2 * 1024 * 1024 + 1)}}}}, VID), errorCode('RESPONSE_TOO_LARGE'));
});

test('preserves shared deadline and signal, returns model without bypassing media parsing', async () => {
  const controller = new AbortController(), deadline = Date.now() + 5000;
  let calls = 0;
  const result = await fetchMobilePlaybackModel(VID, {identity, now: NOW, signer, deadline,
    signal: controller.signal, requestJson: async (url, options, receivedDeadline, signal) => {
      calls++;
      assert.equal(receivedDeadline, deadline);
      assert.equal(signal, controller.signal);
      assert.equal(options.method, 'POST');
      assert.equal(JSON.parse(gunzipSync(options.data)).mixed_video_id_map['1004'][0], VID);
      assert.equal(new URL(url).hostname, 'api5-normal-sinfonlinea.fqnovel.com');
      return payload();
    }});
  assert.deepEqual(result, model);
  assert.equal(result.url, undefined);
  assert.equal(calls, 1);
});

test('cancel before or during signing never sends a request, cancel after response is honored', async () => {
  for (const phase of ['before', 'signing', 'response']) {
    const controller = new AbortController();
    if (phase === 'before') controller.abort();
    let calls = 0;
    await assert.rejects(fetchMobilePlaybackModel(VID, {identity, now: NOW, signal: controller.signal,
      signer: (...args) => { if (phase === 'signing') controller.abort(); return signer(...args); },
      requestJson: async () => { calls++; controller.abort(); return payload(); }}), errorCode('ERR_CANCELED'));
    assert.equal(calls, phase === 'response' ? 1 : 0);
  }
});

test('expired shared deadline cannot be extended or retried', async () => {
  let calls = 0;
  await assert.rejects(fetchMobilePlaybackModel(VID, {identity, now: NOW, signer, deadline: Date.now() - 1,
    requestJson: async () => { calls++; return payload(); }}), errorCode('ETIMEDOUT'));
  assert.equal(calls, 0);
});

test('transport failures propagate unchanged with no retry or new registration', async () => {
  for (const error of [Object.assign(Error('empty'), {code: 'EMPTY_RESPONSE'}),
      Object.assign(Error('rate'), {status: 429, retry_after: 120}),
      Object.assign(Error('denial'), {status: 403})]) {
    let calls = 0;
    await assert.rejects(fetchMobilePlaybackModel(VID, {identity, now: NOW, signer,
      requestJson: async () => { calls++; throw error; }}), actual => actual === error);
    assert.equal(calls, 1);
  }
});

test('signer cannot substitute endpoint, identity, body, ticket budget or account headers', () => {
  const mutations = [
    request => { request.url = request.url.replace('api5-normal-sinfonlinea.fqnovel.com', 'example.com'); },
    request => { request.url = request.url.replace(identity.iid, '999999'); },
    request => { request.url += '&extra=value'; },
    request => { request.url += '&iid=' + identity.iid; },
    request => { request.url = request.url.replace(String(NOW + 12), String(NOW + 1024)); },
    request => { request.body[0] ^= 1; },
    request => { request.headers.Cookie = 'account=forbidden'; },
    request => { request.headers['x-ss-stub'] = '00000000000000000000000000000000'; },
  ];
  for (const mutate of mutations) {
    assert.throws(() => buildMobilePlaybackRequest(VID, {identity, now: NOW, signer: (...args) => {
      const result = signer(...args); mutate(result); return result;
    }}), errorCode('SOURCE_INTEGRITY'));
  }
});

test('invalid episode or anonymous identity fails before signing', () => {
  let signed = false;
  for (const options of [{vid: 'not-an-id', identity}, {vid: VID, identity: {...identity, iid: 123}},
      {vid: VID, identity: {...identity, device_id: '0'}}, {vid: VID, identity: {...identity, cdid: '\r\n'}}]) {
    assert.throws(() => buildMobilePlaybackRequest(options.vid, {identity: options.identity, now: NOW,
      signer: () => { signed = true; }}), errorCode('INVALID_REQUEST'));
  }
  assert.equal(signed, false);
});
