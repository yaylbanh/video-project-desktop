// SPDX-License-Identifier: GPL-3.0-only
'use strict';
const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');
const crypto = require('node:crypto');

const VID = '7704985128988068888';
const OTHER = '7704985282348583960';
const SOURCE = fs.readFileSync(path.join(__dirname, 'app-source.js'));
const model = (changes = {}) => ({
  video_id: 'fixture-internal-video', video_duration: 42.818,
  video_list: {video_1: {main_url: 'https://fixture.fqnovelvod.com/video.mp4',
    codec_type: 'hevc', width: 1920, height: 1080, quality_desc: '1080p', encrypt: 0}},
  ...changes,
});
const response = (data, status = 200) => ({status, headers: {}, data: typeof data === 'string' ? data : JSON.stringify(data)});
const envelope = (vid, value = model()) => ({code: 0, data: {[vid]: {video_model: value}}});

function harness({transport, register, schedule = setTimeout, clock = Date} = {}) {
  const registrations = [], requests = [];
  const module = {exports: {}};
  const limitedRequire = name => {
    if (name === 'axios') return async config => {
      requests.push(config);
      return transport ? transport(config) : response(envelope(new URL(config.url).searchParams.get('video_id')));
    };
    if (name === './playback-device') return {registerPlaybackDevice: async (requestJson, options) => {
      registrations.push(options);
      if (register) return register(requestJson, options);
      return {device_id: '1111111111111111111', iid: '2222222222222222222', cdid: '12345678-1234-1234-1234-123456789abc'};
    }};
    if (['node:crypto', 'node:zlib', './request-signal', './download-quality', './sm3', './playback-signature', './mobile-playback-v5', './playback-signature-v5'].includes(name)) return require(name);
    throw Error('Unexpected module');
  };
  const context = vm.createContext({require: limitedRequire, module, exports: module.exports,
    Buffer, URL, AbortController, Date: clock, setTimeout: schedule, clearTimeout, console: {log(){}, warn(){}, error(){}}});
  new vm.Script(SOURCE.toString('utf8'), {filename: 'app-source.js'}).runInContext(context, {timeout: 5000});
  return {app: module.exports, registrations, requests};
}

test('local source fingerprint retains explicit upstream provenance', () => {
  const entry = JSON.parse(fs.readFileSync(path.join(__dirname, 'source-manifest.json'), 'utf8'))
    .find(row => row.file === 'app-source.js');
  assert.equal(entry.sha256, crypto.createHash('sha256').update(SOURCE).digest('hex'));
  assert.equal(entry.bytes, SOURCE.length);
  assert.equal(entry.upstream_sha256, '965bb9e584f4e999c5193d6ea99a9090e77b60b0e92d9c9cbcc9f9bda738d7cd');
  assert.notEqual(entry.sha256, entry.upstream_sha256);
});

test('episodes share one accepted identity and directly request the current bodyless GET', async () => {
  const h = harness();
  for (const vid of [VID, OTHER]) {
    const media = await h.app.fetchAppPlayUrl(vid, {quality: '1080p'});
    assert.equal(media.vid, vid);
    assert.equal(media.quality, '1080p');
    assert.equal(media.width, 1920);
    assert.equal(media.height, 1080);
    assert.equal(media.codec, 'hevc');
    assert.equal(media.contentKey, null);
  }
  assert.equal(h.registrations.length, 1);
  assert.equal(h.requests.length, 2);
  h.requests.forEach((request, index) => {
    const url = new URL(request.url);
    assert.equal(url.pathname, '/reading/bookapi/video_tab/multi_video_model/v1/');
    assert.equal(url.searchParams.get('video_id'), [VID, OTHER][index]);
    assert.equal(request.method, 'GET');
    assert.equal(request.data, null);
    assert.equal(request.headers['Content-Encoding'], undefined);
    assert.equal(request.headers['x-khronos'], url.searchParams.get('ts'));
    assert.equal(request.headers['x-ss-req-ticket'], String(Number(url.searchParams.get('ts')) * 1000));
    assert.ok(Buffer.from(request.headers['x-argus'], 'base64').length > 100);
    assert.ok(Buffer.from(request.headers['x-ladon'], 'base64').length > 20);
    for (const removed of ['x-gorgon', 'x-helios', 'x-medusa']) assert.equal(request.headers[removed], undefined);
    assert.equal(url.searchParams.get('device_id'), '1111111111111111111');
    assert.equal(url.searchParams.get('iid'), '2222222222222222222');
  });
});

for (const [name, reply, expected] of [
  ['denied', response({code: 1001}), error => error.code === 'BUSINESS_REJECTED'],
  ['invalid JSON', response('invalid'), error => error.code === 'INVALID_RESPONSE'],
  ['missing model', response({code:0,data:{}}), error => error.code === 'MISSING_MODEL'],
  ['HTTP 401', response('', 401), error => error.status === 401],
  ['HTTP 403', response('', 403), error => error.status === 403],
  ['HTTP 429', response('', 429), error => error.status === 429],
  ['HTTP 503', response('', 503), error => error.status === 503],
]) test(`${name} response never tries mobile v5 or registers another identity`, async () => {
  const h = harness({transport: async () => reply});
  await assert.rejects(h.app.fetchAppPlayUrl(VID), expected);
  assert.equal(h.registrations.length, 1);
  assert.equal(h.requests.length, 1);
  await assert.rejects(h.app.fetchAppPlayUrl(OTHER), expected);
  assert.equal(h.registrations.length, 1, 'an error must not evict the accepted session');
  assert.equal(h.requests.length, 2);
});

const fastWait = callback => {queueMicrotask(callback); return undefined;};

test('one empty GET permits exactly one mobile v5 POST with the same accepted identity', async () => {
  const h = harness({schedule:fastWait, transport:async config => config.method === 'GET'
    ? response('') : response({code:0,data:{'1004':{[VID]:{video_model:JSON.stringify(model())}}}})});
  const media = await h.app.fetchAppPlayUrl(VID,{quality:'1080p'});
  assert.equal(media.vid,VID);
  assert.equal(media.quality,'1080p');
  assert.equal(h.registrations.length,1);
  assert.equal(h.requests.length,2);
  const [current,mobile] = h.requests;
  assert.equal(current.method,'GET');
  assert.equal(mobile.method,'POST');
  const first = new URL(current.url), second = new URL(mobile.url);
  assert.equal(second.hostname,'api5-normal-sinfonlinea.fqnovel.com');
  assert.equal(second.pathname,'/novel/player/multi_video_model/player/v1');
  assert.equal(second.searchParams.get('version_code'),'74332');
  for (const key of ['device_id','iid','cdid']) assert.equal(second.searchParams.get(key),first.searchParams.get(key));
  assert.equal(mobile.headers['Content-Encoding'],'gzip');
  const payload = JSON.parse(require('node:zlib').gunzipSync(mobile.data));
  assert.deepEqual(payload,{biz_param:{detail_page_version:0,device_level:3,disable_digg_stat:false,
    disable_video_relate_book:false,
    need_all_video_definition:true,need_mp4_align:false,use_os_player:false,use_server_dns:false,video_platform:1024},
    mixed_video_id_map:{'1004':[VID]},dr_scene:'player'});
  assert.equal(mobile.headers['x-ss-stub'],crypto.createHash('md5').update(mobile.data).digest('hex').toUpperCase());
  assert.ok(mobile.headers['x-medusa']);
  assert.ok(mobile.headers['x-helios']);
  assert.equal(mobile.signal,current.signal);
  assert.ok(mobile.timeout <= current.timeout);
});

test('empty mobile v5 POST stops after two requests and retains the session for another episode', async () => {
  const h = harness({schedule:fastWait,transport:async()=>response('')});
  for (const vid of [VID,OTHER]) await assert.rejects(h.app.fetchAppPlayUrl(vid),error=>error.code==='EMPTY_RESPONSE');
  assert.equal(h.registrations.length,1);
  assert.deepEqual(h.requests.map(row=>row.method),['GET','POST','GET','POST']);
});

test('an empty GET carrying Retry-After does not try the alternate route', async () => {
  const h=harness({schedule:fastWait,transport:async()=>({...response(''),headers:{'retry-after':'60'}})});
  await assert.rejects(h.app.fetchAppPlayUrl(VID),error=>error.code==='EMPTY_RESPONSE' && error.retryAfterPresent);
  assert.equal(h.requests.length,1);
});

test('mobile v5 refusals, malformed metadata and redirects never trigger a third request', async () => {
  const replies = [
    [response('',401),error=>error.status===401],
    [response('',403),error=>error.status===403],
    [{...response('',429),headers:{'retry-after':'60'}},error=>error.status===429],
    [{...response('',503),headers:{'retry-after':'60'}},error=>error.status===503],
    [response({code:1001}),error=>error.code==='BUSINESS_REJECTED'],
    [response({code:0,Code:1001,data:{'1004':{[VID]:{video_model:model()}}}}),error=>error.code==='BUSINESS_REJECTED'],
    [response('invalid'),error=>error.code==='INVALID_RESPONSE'],
    [response({code:0,data:{}}),error=>error.code==='MISSING_MODEL'],
    [response({code:0,data:{'1004':null,[VID]:{video_model:model()}}}),error=>error.code==='INVALID_RESPONSE'],
    [{...response('',307),headers:{location:'https://fixture.fqnovel.com/elsewhere'}},error=>error.code==='SECURITY_BLOCKED'],
  ];
  for (const [reply,check] of replies) {
    const h=harness({schedule:fastWait,transport:async config=>config.method==='GET'?response(''):reply});
    await assert.rejects(h.app.fetchAppPlayUrl(VID),check);
    assert.equal(h.requests.length,2);
    assert.equal(h.registrations.length,1);
  }
});

test('mobile v5 response keeps exact episode, strict quality, host and encryption validation', async () => {
  for (const [body,quality,expected] of [
    [envelope(OTHER),'auto','MISSING_MODEL'],
    [envelope(VID,model({video_list:{v:{main_url:'https://fixture.fqnovelvod.com/a.mp4',
      codec_type:'hevc',width:1280,height:720,encrypt:0}}})),'1080p','QUALITY_UNAVAILABLE'],
    [envelope(VID,model({video_list:{v:{main_url:'https://unapproved.example/a.mp4',
      codec_type:'hevc',width:1920,height:1080,encrypt:0}}})),'auto','SECURITY_BLOCKED'],
    [envelope(VID,model({video_list:{v:{main_url:'https://fixture.fqnovelvod.com/a.mp4',
      codec_type:'hevc',width:1920,height:1080,encrypt:1}}})),'auto','INVALID_RESPONSE'],
  ]) {
    for (const shape of [body,{code:0,data:{'1004':body.data}}]) {
      const h=harness({schedule:fastWait,transport:async config=>config.method==='GET'?response(''):response(shape)});
      await assert.rejects(h.app.fetchAppPlayUrl(VID,{quality}),error=>error.code===expected);
      assert.equal(h.requests.length,2);
      assert.equal(h.registrations.length,1);
    }
  }
});

test('cancellation after the mobile request cannot return playable media', async () => {
  const controller=new AbortController();
  const h=harness({schedule:fastWait,transport:async config=>{
    if (config.method==='GET') return response('');
    controller.abort();
    return response({code:0,data:{'1004':{[VID]:{video_model:model()}}}});
  }});
  await assert.rejects(h.app.fetchAppPlayUrl(VID,{signal:controller.signal}),error=>error.code==='ERR_CANCELED');
  assert.equal(h.requests.length,2);
  assert.equal(h.registrations.length,1);
});

test('empty model-advertised encryption fallback cannot trigger mobile v5 POST', async () => {
  const incomplete=model({fallback_api:'https://fixture.fqnovel.com/fallback',video_list:{v:{
    main_url:'https://fixture.fqnovelvod.com/a.mp4',codec_type:'hevc',width:1920,height:1080}}});
  const h=harness({schedule:fastWait,transport:async config=>new URL(config.url).pathname==='/fallback'
    ?response(''):response(envelope(VID,incomplete))});
  await assert.rejects(h.app.fetchAppPlayUrl(VID),error=>error.code==='EMPTY_RESPONSE');
  assert.equal(h.requests.length,2);
  assert.ok(h.requests.every(row=>row.method!=='POST'));
});

test('cancellation during the fallback delay prevents the POST and keeps the accepted identity', async () => {
  const controller=new AbortController();
  const h=harness({schedule:callback=>{queueMicrotask(()=>{controller.abort();callback();});return undefined;},
    transport:async()=>response('')});
  await assert.rejects(h.app.fetchAppPlayUrl(VID,{signal:controller.signal}),error=>error.code==='ERR_CANCELED');
  assert.equal(h.requests.length,1);
  assert.equal(h.registrations.length,1);
});

test('an exhausted shared model deadline does not obtain a new fallback budget', async () => {
  let now=Date.now();
  class Clock extends Date { static now(){return now;} }
  const h=harness({clock:Clock,schedule:fastWait,transport:async()=>{now+=11000;return response('');}});
  await assert.rejects(h.app.fetchAppPlayUrl(VID),error=>error.code==='EMPTY_RESPONSE');
  assert.equal(h.requests.length,1);
  const h2=harness({clock:Clock,schedule:callback=>{now+=12000;queueMicrotask(callback);},transport:async()=>response('')});
  await assert.rejects(h2.app.fetchAppPlayUrl(VID),error=>error.code==='ETIMEDOUT');
  assert.equal(h2.requests.length,1);
});

test('transient network error retains the accepted identity for the next request', async () => {
  let calls = 0;
  const h = harness({transport:async config => {
    if (++calls === 1) throw Object.assign(Error('fixture'), {code:'ECONNRESET'});
    return response(envelope(new URL(config.url).searchParams.get('video_id')));
  }});
  await assert.rejects(h.app.fetchAppPlayUrl(VID), error => error.code === 'ECONNRESET');
  assert.equal((await h.app.fetchAppPlayUrl(OTHER)).vid, OTHER);
  assert.equal(h.registrations.length, 1);
});

test('concurrent initial callers share exactly one registration', async () => {
  let release;
  const gate = new Promise(resolve => {release=resolve;});
  const h = harness({register:async () => {
    await gate;
    return {device_id:'111',iid:'222',cdid:'12345678-1234-1234-1234-123456789abc'};
  }});
  const first = h.app.fetchAppPlayUrl(VID), second = h.app.fetchAppPlayUrl(OTHER);
  await Promise.resolve();
  assert.equal(h.registrations.length, 1);
  release();
  assert.deepEqual((await Promise.all([first,second])).map(media => media.vid), [VID,OTHER]);
  assert.equal(h.registrations.length, 1);
});

test('a cancelled waiting caller does not abort another caller registration', async () => {
  let release;
  const gate = new Promise(resolve => {release=resolve;});
  const controller = new AbortController();
  const h = harness({register:async () => {
    await gate;
    return {device_id:'111',iid:'222',cdid:'12345678-1234-1234-1234-123456789abc'};
  }});
  const first = h.app.fetchAppPlayUrl(VID);
  const second = h.app.fetchAppPlayUrl(OTHER,{signal:controller.signal});
  controller.abort();
  await assert.rejects(second, error => error.code === 'ERR_CANCELED');
  release();
  assert.equal((await first).vid, VID);
  assert.equal(h.registrations.length, 1);
  assert.equal(h.requests.length, 1);
});

test('registration failure is returned before any playback request', async () => {
  const h = harness({register: async () => {throw Object.assign(Error('fixture'), {code: 'DEVICE_REGISTRATION_FAILED'});}});
  await assert.rejects(h.app.fetchAppPlayUrl(VID), error => error.code === 'DEVICE_REGISTRATION_FAILED');
  assert.equal(h.registrations.length, 1);
  assert.equal(h.requests.length, 0);
});

test('failed initial registration can retry without retaining a rejected promise', async () => {
  let calls = 0;
  const h = harness({register:async () => {
    if (++calls === 1) throw Object.assign(Error('fixture'),{code:'DEVICE_REGISTRATION_FAILED'});
    return {device_id:'111',iid:'222',cdid:'12345678-1234-1234-1234-123456789abc'};
  }});
  await assert.rejects(h.app.fetchAppPlayUrl(VID),error=>error.code==='DEVICE_REGISTRATION_FAILED');
  assert.equal((await h.app.fetchAppPlayUrl(OTHER)).vid,OTHER);
  assert.equal(h.registrations.length,2);
});

test('already cancelled request performs no registration or transport', async () => {
  const h = harness(), controller = new AbortController();
  controller.abort();
  await assert.rejects(h.app.fetchAppPlayUrl(VID, {signal: controller.signal}), error => error.code === 'ERR_CANCELED');
  assert.equal(h.registrations.length, 0);
  assert.equal(h.requests.length, 0);
});

test('cancellation during registration prevents the playback request', async () => {
  const controller = new AbortController();
  const h = harness({register: async (_requestJson, {signal}) => {
    assert.equal(signal, controller.signal);
    controller.abort();
    return {device_id: '111', iid: '222', cdid: '12345678-1234-1234-1234-123456789abc'};
  }});
  await assert.rejects(h.app.fetchAppPlayUrl(VID, {signal: controller.signal}), error => error.code === 'ERR_CANCELED');
  assert.equal(h.registrations.length, 1);
  assert.equal(h.requests.length, 0);
});

test('cancelled initial registration is not cached and allows a later normal attempt', async () => {
  const controller=new AbortController();
  let calls=0;
  const h=harness({register:async () => {
    if(++calls===1) controller.abort();
    return {device_id:'111',iid:'222',cdid:'12345678-1234-1234-1234-123456789abc'};
  }});
  await assert.rejects(h.app.fetchAppPlayUrl(VID,{signal:controller.signal}),error=>error.code==='ERR_CANCELED');
  assert.equal((await h.app.fetchAppPlayUrl(OTHER)).vid,OTHER);
  assert.equal(h.registrations.length,2);
  assert.equal(h.requests.length,1);
});

test('pre-cancelled cached request makes no additional registration or GET', async () => {
  const h=harness();
  await h.app.fetchAppPlayUrl(VID);
  const controller=new AbortController(); controller.abort();
  await assert.rejects(h.app.fetchAppPlayUrl(OTHER,{signal:controller.signal}),error=>error.code==='ERR_CANCELED');
  assert.equal(h.registrations.length,1);
  assert.equal(h.requests.length,1);
});

test('cancellation during current GET remains cancelled without a retry', async () => {
  const controller = new AbortController();
  const h = harness({transport: async config => {
    controller.abort();
    assert.equal(config.signal.aborted, true);
    throw Object.assign(Error('fixture'), {code: 'ERR_CANCELED'});
  }});
  await assert.rejects(h.app.fetchAppPlayUrl(VID, {signal: controller.signal}), error => error.code === 'ERR_CANCELED');
  assert.equal(h.registrations.length, 1);
  assert.equal(h.requests.length, 1);
});

test('exact episode matching, strict resolution and media destination checks remain enforced', async () => {
  for (const [body, quality, expected] of [
    [envelope(OTHER), 'auto', 'MISSING_MODEL'],
    [envelope(VID, model({video_list: {v: {main_url: 'https://fixture.fqnovelvod.com/a.mp4',
      codec_type: 'hevc', width: 1280, height: 720, encrypt: 0}}})), '1080p', 'QUALITY_UNAVAILABLE'],
    [envelope(VID, model({video_list: {v: {main_url: 'https://unapproved.example/a.mp4',
      codec_type: 'hevc', width: 1920, height: 1080, encrypt: 0}}})), 'auto', 'SECURITY_BLOCKED'],
    [envelope(VID, model({video_list: {v: {main_url: 'https://fixture.fqnovelvod.com/a.mp4',
      codec_type: 'hevc', width: 1920, height: 1080, encrypt: 1}}})), 'auto', 'INVALID_RESPONSE'],
  ]) {
    const h = harness({transport: async () => response(body)});
    await assert.rejects(h.app.fetchAppPlayUrl(VID, {quality}), error => error.code === expected);
    assert.equal(h.registrations.length, 1);
    assert.equal(h.requests.length, 1);
  }
});

test('metadata fallback still rejects mismatched video identity or duration', async () => {
  const incomplete = model({fallback_api: 'https://fixture.fqnovel.com/fallback',
    video_list: {v: {main_url: 'https://fixture.fqnovelvod.com/a.mp4',
      codec_type: 'hevc', width: 1920, height: 1080}}});
  for (const changes of [{video_id: 'wrong-internal-video'}, {video_duration: 12}]) {
    const h = harness({transport: async config => response(new URL(config.url).pathname === '/fallback'
      ? {video_info: {data: model(changes)}} : envelope(VID, incomplete))});
    await assert.rejects(h.app.fetchAppPlayUrl(VID), error => error.code === 'INVALID_RESPONSE');
    assert.equal(h.registrations.length, 1);
    assert.equal(h.requests.length, 2);
  }
});

const rendition = (codec, width, height, quality = `${Math.min(width, height)}p`, changes = {}) => ({
  main_url: `https://fixture.fqnovelvod.com/${codec}-${width}-${height}.mp4`,
  codec_type: codec, width, height, quality_desc: quality, encrypt: 0, ...changes,
});

for (const [name, video_list, codec, width, height] of [
  ['1080 HEVC above 720 H264', {low: rendition('h264', 1280, 720), high: rendition('hevc', 1920, 1080)}, 'hevc', 1920, 1080],
  ['1080 ByteVC2 above 720 H264', {low: rendition('h264', 1280, 720), high: rendition('bytevc2', 1920, 1080)}, 'bytevc2', 1920, 1080],
  ['1440 ByteVC2 above 1080 HEVC', {low: rendition('hevc', 1920, 1080), high: rendition('bytevc2', 2560, 1440)}, 'bytevc2', 2560, 1440],
  ['native HEVC before equal-resolution ByteVC2', {converted: rendition('bytevc2', 1920, 1080), native: rendition('hevc', 1920, 1080)}, 'hevc', 1920, 1080],
]) test(`auto selects ${name}`, async () => {
  const h = harness({transport: async () => response(envelope(VID, model({video_list})))});
  const media = await h.app.fetchAppPlayUrl(VID, {quality: 'auto'});
  assert.equal(media.codec, codec);
  assert.equal(media.width, width);
  assert.equal(media.height, height);
  assert.equal(media.quality, `${Math.min(width, height)}p`);
  assert.ok(media.variants.every(item => Math.min(item.width, item.height) === Math.min(width, height)));
  assert.equal(h.requests.length, 1);
  assert.equal(h.registrations.length, 1);
});

test('auto retains all encodings at the highest tier, native codecs first and no lower rendition', async () => {
  const video_list = {converted: rendition('bytevc2', 1920, 1080), hevc: rendition('hevc', 1920, 1080),
    lower: rendition('h264', 1280, 720), h264: rendition('h264', 1920, 1080)};
  const h = harness({transport: async () => response(envelope(VID, model({video_list})))});
  const media = await h.app.fetchAppPlayUrl(VID);
  assert.deepEqual(Array.from(media.variants, item => item.codec), ['h264', 'hevc', 'bytevc2']);
  assert.ok(media.variants.every(item => item.height === 1080 && item.quality === '1080p'));
});

test('auto uses real dimensions rather than contradictory quality labels, including portrait dimensions', async () => {
  for (const [video_list, width, height, quality] of [
    [{v: rendition('h264', 1280, 720, '1080p')}, 1280, 720, '720p'],
    [{low: rendition('h264', 1280, 720, '2160p'), high: rendition('hevc', 1920, 1080, '720p')}, 1920, 1080, '1080p'],
    [{v: rendition('hevc', 1080, 1920, '超清')}, 1080, 1920, '1080p'],
  ]) {
    const h = harness({transport: async () => response(envelope(VID, model({video_list})))});
    const media = await h.app.fetchAppPlayUrl(VID);
    assert.deepEqual([media.width, media.height, media.quality], [width, height, quality]);
  }
});

test('unknown-dimension auto hint stays a hint and cannot satisfy a strict resolution request', async () => {
  const video_list = {v: rendition('hevc', 0, 0, '1080p')};
  const h = harness({transport: async () => response(envelope(VID, model({video_list})))});
  const media = await h.app.fetchAppPlayUrl(VID);
  assert.equal(media.quality, '1080p');
  assert.equal(media.width, undefined);
  assert.equal(media.height, undefined);
  await assert.rejects(h.app.fetchAppPlayUrl(VID, {quality: '1080p'}), error => error.code === 'QUALITY_UNAVAILABLE');
});

test('invalid highest rendition never silently selects a lower native rendition', async () => {
  const video_list = {low: rendition('h264', 1280, 720),
    high: rendition('hevc', 1920, 1080, '1080p', {main_url: 'https://unapproved.example/high.mp4'})};
  const h = harness({transport: async () => response(envelope(VID, model({video_list})))});
  await assert.rejects(h.app.fetchAppPlayUrl(VID), error => error.code === 'SECURITY_BLOCKED');
  assert.equal(h.requests.length, 1);
});

test('missing encryption metadata preserves the highest resolution floor through advertised fallback', async () => {
  const incomplete = model({fallback_api: 'https://fixture.fqnovel.com/fallback', video_list: {
    low: rendition('h264', 1280, 720), high: rendition('hevc', 1920, 1080, '1080p', {encrypt: undefined}),
  }});
  const lower = model({video_list: {v: rendition('h264', 1280, 720)}});
  const h = harness({transport: async config => response(new URL(config.url).pathname === '/fallback'
    ? {video_info: {data: lower}} : envelope(VID, incomplete))});
  await assert.rejects(h.app.fetchAppPlayUrl(VID), error => error.code === 'NO_COMPATIBLE_SOURCE');
  assert.equal(h.requests.length, 2);
  assert.equal(h.registrations.length, 1);
  assert.ok(h.requests.every(request => request.method !== 'POST'));
});

test('explicit 1080p uses exactly known 1080 dimensions across native and converted variants', async () => {
  const video_list = {low: rendition('h264', 1280, 720, '1080p'),
    higher: rendition('h264', 3840, 2160, '1080p'), unknown: rendition('h264', 0, 0, '1080p'),
    converted: rendition('bytevc2', 1920, 1080), native: rendition('hevc', 1080, 1920, '720p')};
  const h = harness({transport: async () => response(envelope(VID, model({video_list})))});
  const media = await h.app.fetchAppPlayUrl(VID, {quality: '1080p'});
  assert.equal(media.codec, 'hevc');
  assert.deepEqual(Array.from(media.variants, item => item.codec), ['hevc', 'bytevc2']);
  assert.ok(media.variants.every(item => Math.min(item.width, item.height) === 1080 && item.quality === '1080p'));
});

test('explicit 1080p cannot be relaxed by allowLowerQuality or higher-tier labels', async () => {
  for (const [width, height] of [[1280, 720], [3840, 2160], [0, 0]]) {
    const video_list = {v: rendition('hevc', width, height, '1080p')};
    const h = harness({transport: async () => response(envelope(VID, model({video_list})))});
    await assert.rejects(h.app.fetchAppPlayUrl(VID, {quality: '1080p', allowLowerQuality: true}),
      error => error.code === 'QUALITY_UNAVAILABLE' && error.quality === '1080p');
    assert.equal(h.requests.length, 1);
    assert.equal(h.registrations.length, 1);
  }
});

test('advertised fallback for explicit 1080p cannot substitute 720 or 2160', async () => {
  const incomplete = model({fallback_api: 'https://fixture.fqnovel.com/fallback', video_list: {
    v: rendition('hevc', 1920, 1080, '1080p', {encrypt: undefined})}});
  for (const [width, height, expected] of [[1280, 720, 'NO_COMPATIBLE_SOURCE'], [3840, 2160, 'QUALITY_UNAVAILABLE']]) {
    const fallback = model({video_list: {v: rendition('hevc', width, height, '1080p')}});
    const h = harness({transport: async config => response(new URL(config.url).pathname === '/fallback'
      ? {video_info: {data: fallback}} : envelope(VID, incomplete))});
    await assert.rejects(h.app.fetchAppPlayUrl(VID, {quality: '1080p', allowLowerQuality: true}),
      error => error.code === expected);
    assert.equal(h.requests.length, 2);
    assert.ok(h.requests.every(request => request.method !== 'POST'));
  }
});

for (const [name,video_list,width,height,codec] of [
  ['1080 first even with2160',{low:rendition('h264',1280,720),chosen:rendition('hevc',1920,1080),high:rendition('h264',3840,2160)},1920,1080,'hevc'],
  ['native480 despite1080 label',{v:rendition('hevc',854,480,'1080p')},854,480,'hevc'],
  ['highest native tier when1080 missing',{low:rendition('h264',1280,720),high:rendition('hevc',2560,1440)},2560,1440,'hevc'],
  ['native codec at same fallback tier',{converted:rendition('bytevc2',854,480),native:rendition('hevc',854,480)},854,480,'hevc'],
  ['ByteVC2 actual tier stays supported',{v:rendition('bytevc2',1280,720)},1280,720,'bytevc2'],
]) test(`prefer1080 selects ${name} without extra requests`,async()=>{
  const h=harness({transport:async()=>response(envelope(VID,model({video_list})))});
  const media=await h.app.fetchAppPlayUrl(VID,{quality:'prefer1080'});
  assert.deepEqual([media.width,media.height,media.quality,media.codec],[width,height,`${Math.min(width,height)}p`,codec]);
  assert.ok(media.variants.every(row=>row.quality===media.quality));
  assert.equal(h.requests.length,1);
  assert.equal(h.registrations.length,1);
});

test('prefer1080 rejects unconfirmed dimensions and never downgrades after preferred-tier validation fails',async()=>{
  for (const [video_list,code] of [
    [{v:rendition('hevc',0,0,'1080p')},'QUALITY_UNAVAILABLE'],
    [{v:rendition('hevc',854,480.5,'1080p')},'QUALITY_UNAVAILABLE'],
    [{low:rendition('h264',1280,720),high:rendition('hevc',1920,1080,'1080p',{main_url:'https://unapproved.example/a'})},'SECURITY_BLOCKED'],
    [{low:rendition('h264',1280,720),high:rendition('hevc',1920,1080,'1080p',{encrypt:1})},'INVALID_RESPONSE'],
  ]) {
    const h=harness({transport:async()=>response(envelope(VID,model({video_list})))});
    await assert.rejects(h.app.fetchAppPlayUrl(VID,{quality:'prefer1080'}),error=>error.code===code);
    assert.equal(h.requests.length,1);
    assert.equal(h.registrations.length,1);
  }
});

test('prefer1080 keeps exact identity and original preferred resolution floor on encryption fallback',async()=>{
  const wrong=harness({transport:async()=>response(envelope(OTHER))});
  await assert.rejects(wrong.app.fetchAppPlayUrl(VID,{quality:'prefer1080'}),error=>error.code==='MISSING_MODEL');
  const incomplete=model({fallback_api:'https://fixture.fqnovel.com/fallback',video_list:{
    v:rendition('hevc',1920,1080,'1080p',{encrypt:undefined})}});
  const low=model({video_list:{v:rendition('hevc',854,480)}});
  const h=harness({transport:async config=>response(new URL(config.url).pathname==='/fallback'
    ?{video_info:{data:low}}:envelope(VID,incomplete))});
  await assert.rejects(h.app.fetchAppPlayUrl(VID,{quality:'prefer1080'}),error=>error.code==='NO_COMPATIBLE_SOURCE');
  assert.equal(h.requests.length,2);
  assert.equal(h.registrations.length,1);
});
