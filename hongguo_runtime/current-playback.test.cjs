// SPDX-License-Identifier: GPL-3.0-only
'use strict';
const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const crypto = require('node:crypto');
const {gunzipSync} = require('node:zlib');
const {buildCurrentPlaybackRequest, selectCurrentPlaybackModel, fetchCurrentPlaybackModel, createCurrentPlayback} = require('./current-playback.cjs');
const {signPlaybackV5} = require('./playback-signature-v5');

const VID = '7713539839643110425', OTHER = '7713539839643110426';
const NOW = 1800000000000;
const identity = Object.freeze({device_id:'1234567890123456789', iid:'1234567890123456790',
  cdid:'synthetic-device', cookie:'must-not-forward', authorization:'must-not-forward'});
const model = {video_id:'synthetic-media-id', video_duration:49.923,
  video_list:{video_1:{width:1920, height:1080}}};
const failCode = code => error => error.code === code;
function signer(base, values, body, now) {
  return {url:base + '?' + new URLSearchParams({...values, _rticket:String(now + 12)}), body,
    headers:{'x-khronos':String(Math.floor(now / 1000)), 'x-helios':'synthetic-helios',
      'x-medusa':'synthetic-medusa', 'Content-Type':'application/json; charset=utf-8',
      'x-ss-stub':crypto.createHash('md5').update(body).digest('hex').toUpperCase()}};
}
function response(encoded = false) {
  return {code:0, data:{video_model:encoded ? JSON.stringify(model) : model}};
}

test('current signature matches independent upstream issue179 synthetic envelope exactly', () => {
  // This oracle was independently resealed upstream, not produced by this port.
  const fixture = JSON.parse(fs.readFileSync(path.join(__dirname,'signing-v5-current-envelope.json'),'utf8'));
  const values = Object.fromEntries(fixture.queryOrder.map(key => [key,fixture.identity[key]]));
  const body = Buffer.from(fixture.body,'base64');
  const actual = signPlaybackV5('https://example.test/model', values, body, NOW,
    {currentAppProtocol:true, nowMs:NOW, processStarted:NOW, processNonce:'synthetic', random:()=>0.5});
  assert.equal(actual.url, fixture.url);
  assert.deepEqual(actual.headers, fixture.headers);
  assert.deepEqual(actual.body, body);
});

test('current request preserves signed gzip bytes and flat single-episode protocol', () => {
  let inputs;
  const request = buildCurrentPlaybackRequest(VID,{identity,now:NOW,signer:(...args)=>{
    inputs=args; return signer(...args);
  }});
  const url = new URL(request.url);
  assert.equal(url.protocol,'https:');
  assert.equal(url.pathname,'/novel/player/video_model/v1/');
  for (const key of ['version_code','update_version_code','manifest_version_code'])
    assert.equal(url.searchParams.get(key),'74732');
  assert.equal(url.searchParams.get('version_name'),'7.4.7.32');
  assert.equal(url.searchParams.get('device_id'),identity.device_id);
  assert.equal(url.searchParams.get('iid'),identity.iid);
  assert.equal(url.searchParams.get('cdid'),identity.cdid);
  assert.equal(url.searchParams.get('_rticket'),String(NOW + 12));
  assert.deepEqual(request.body,inputs[2]);
  assert.deepEqual(JSON.parse(gunzipSync(request.body)),{
    video_id:VID,video_id_type:0,device_level:4,need_all_video_definition:true,
    need_mp4_align:false,use_os_player:false,video_platform:1024,source:4,from_video_id:'',
  });
  assert.equal(request.method,'POST');
  assert.equal(request.headers['Content-Encoding'],'gzip');
  assert.equal(request.headers['x-ss-stub'],crypto.createHash('md5').update(request.body).digest('hex').toUpperCase());
  assert.ok(!Object.keys(request.headers).some(key=>/cookie|authorization/i.test(key)));
  assert.ok(!request.url.includes('must-not-forward'));
});

test('direct object and JSON-string models are accepted without replacing episode identity', () => {
  for (const encoded of [false,true]) assert.deepEqual(selectCurrentPlaybackModel(response(encoded),VID),model);
  // Old-shaped responses may only use an exact map key, never another episode.
  for (const nested of [false,true]) for (const encoded of [false,true]) {
    const item = {video_model:encoded ? JSON.stringify(model) : model};
    const right = {[VID]:item}, wrong = {[OTHER]:item};
    assert.deepEqual(selectCurrentPlaybackModel({code:0,data:nested?{'1004':right}:right},VID),model);
    assert.throws(()=>selectCurrentPlaybackModel({code:0,data:nested?{'1004':wrong}:wrong},VID),failCode('MISSING_MODEL'));
  }
});

test('nonzero or malformed business status cannot be hidden by a direct model', () => {
  for (const status of [{code:1},{Code:101000},{code:0,Code:'101000'},{code:101000,Code:0},
      {code:'bad',Code:101000}])
    assert.throws(()=>selectCurrentPlaybackModel({...response(),...status},VID),failCode('BUSINESS_REJECTED'));
  for (const code of [null,true,'bad',{},0.5])
    assert.throws(()=>selectCurrentPlaybackModel({...response(),code},VID),failCode('INVALID_RESPONSE'));
});

test('invalid or oversized direct models fail before media parsing', () => {
  for (const value of [null,[],{},42,'bad-json','null','[]','{}'])
    assert.throws(()=>selectCurrentPlaybackModel({code:0,data:{video_model:value}},VID),failCode('INVALID_RESPONSE'));
  assert.throws(()=>selectCurrentPlaybackModel({code:0,data:{video_model:'x'.repeat(2*1024*1024+1)}},VID),
    failCode('RESPONSE_TOO_LARGE'));
});

test('fetch forwards one shared deadline and signal with the exact signed request', async () => {
  const controller = new AbortController(), deadline = Date.now()+5000;
  let calls=0;
  const result = await fetchCurrentPlaybackModel(VID,{identity,now:NOW,signer,deadline,signal:controller.signal,
    requestJson:async(url,options,actualDeadline,signal)=>{
      calls++;
      assert.equal(actualDeadline,deadline); assert.equal(signal,controller.signal);
      assert.equal(new URL(url).pathname,'/novel/player/video_model/v1/');
      assert.equal(options.method,'POST');
      assert.equal(JSON.parse(gunzipSync(options.data)).video_id,VID);
      return response(true);
    }});
  assert.deepEqual(result,model); assert.equal(result.url,undefined); assert.equal(calls,1);
});

test('cancellation before signing, during signing and after response stops playback resolution', async () => {
  for (const phase of ['before','signing','response']) {
    const controller = new AbortController();
    if (phase==='before') controller.abort();
    let calls=0;
    await assert.rejects(fetchCurrentPlaybackModel(VID,{identity,now:NOW,signal:controller.signal,
      signer:(...args)=>{if(phase==='signing')controller.abort();return signer(...args);},
      requestJson:async()=>{calls++;controller.abort();return response();}}),failCode('ERR_CANCELED'));
    assert.equal(calls,phase==='response'?1:0);
  }
});

test('expired deadline and transport errors never trigger another request', async () => {
  let calls=0;
  await assert.rejects(fetchCurrentPlaybackModel(VID,{identity,now:NOW,signer,deadline:Date.now()-1,
    requestJson:async()=>{calls++;return response();}}),failCode('ETIMEDOUT'));
  assert.equal(calls,0);
  for (const error of [Object.assign(Error('empty'),{code:'EMPTY_RESPONSE',status:200}),
      Object.assign(Error('wait'),{code:'SERVER_WAIT',status:429,retryAfter:120,retryAfterPresent:true}),
      Object.assign(Error('denial'),{code:'HTTP_REJECTED',status:403})]) {
    calls=0;
    await assert.rejects(fetchCurrentPlaybackModel(VID,{identity,now:NOW,signer,
      requestJson:async()=>{calls++;throw error;}}),actual=>actual===error);
    assert.equal(calls,1);
  }
});

test('signer cannot substitute identity, endpoint, body, ticket or account headers', () => {
  for (const mutate of [
    signed=>{signed.url=signed.url.replace('/novel/player/video_model/v1/','/other');},
    signed=>{signed.url=signed.url.replace(identity.iid,'999999');},
    signed=>{signed.url+='&extra=value';},
    signed=>{signed.url+='&iid='+identity.iid;},
    signed=>{signed.url=signed.url.replace(String(NOW+12),String(NOW+1024));},
    signed=>{signed.body[0]^=1;},
    signed=>{signed.headers.Cookie='must-not-forward';},
    signed=>{signed.headers['x-ss-stub']='0'.repeat(32);},
  ]) assert.throws(()=>buildCurrentPlaybackRequest(VID,{identity,now:NOW,signer:(...args)=>{
    const signed=signer(...args);mutate(signed);return signed;
  }}),failCode('SOURCE_INTEGRITY'));
});

test('invalid episode and identity are rejected before signing', () => {
  let calls=0;
  for (const input of [{vid:'bad-id',who:identity},{vid:VID,who:{...identity,iid:123}},
      {vid:VID,who:{...identity,device_id:'0'}},{vid:VID,who:{...identity,cdid:'\r\n'}}])
    assert.throws(()=>buildCurrentPlaybackRequest(input.vid,{identity:input.who,now:NOW,
      signer:()=>{calls++;}}),failCode('INVALID_REQUEST'));
  assert.equal(calls,0);
});

test('direct response identifiers cannot contradict the requested episode', () => {
  for (const key of ['video_id','episode_id']) {
    assert.deepEqual(selectCurrentPlaybackModel({code:0,data:{[key]:VID,video_model:model}},VID),model);
    assert.throws(()=>selectCurrentPlaybackModel({code:0,data:{[key]:OTHER,video_model:model}},VID),
      failCode('INVALID_RESPONSE'));
  }
});

function media(_model,vid) {
  return {source:'app',vid,url:'https://fixture.fqnovelvod.com/video.mp4',width:1280,height:720,quality:'720p'};
}

test('concurrent source batches reuse one identity and preserve exact successful entries', async () => {
  let clock=Date.now(),registrations=0,active=0,maxActive=0;
  const requests=[];
  const resolver=createCurrentPlayback({now:()=>clock,signer,
    registerDevice:async()=>{registrations++;return identity;},parseModelResponse:media,
    requestJson:async(url,options)=>{
      active++;maxActive=Math.max(maxActive,active);
      const id=JSON.parse(gunzipSync(options.data)).video_id;
      requests.push(id);
      assert.equal(new URL(url).searchParams.get('device_id'),identity.device_id);
      await Promise.resolve();clock+=1001;active--;
      return id===OTHER?{code:0,data:{}}:response();
    }});
  const third='7713539839643110427';
  const [first,second]=await Promise.all([resolver.fetchMany([VID,OTHER]),resolver.fetch(third)]);
  assert.equal(first[VID].ok,true);assert.equal(first[VID].media.vid,VID);
  assert.equal(first[OTHER].ok,false);assert.equal(first[OTHER].error.code,'MISSING_MODEL');
  assert.equal(second.vid,third);assert.deepEqual(requests,[VID,OTHER,third]);
  assert.equal(registrations,1);assert.equal(maxActive,1);
  await resolver.close();
});

test('provider refusal keeps prior success and stops remaining and subsequent source requests', async () => {
  for (const error of [Object.assign(Error('denied'),{code:'HTTP_REJECTED',status:403}),
      Object.assign(Error('business'),{code:'BUSINESS_REJECTED'})]) {
    let clock=Date.now(),requests=0,registrations=0;
    const third='7713539839643110427';
    const resolver=createCurrentPlayback({now:()=>clock,signer,parseModelResponse:media,
      registerDevice:async()=>{registrations++;return identity;},
      requestJson:async()=>{requests++;clock+=1001;if(requests===2)throw error;return response();}});
    const result=await resolver.fetchMany([VID,OTHER,third]);
    assert.equal(result[VID].ok,true);assert.equal(result[OTHER].error,error);
    assert.equal(result[third].error,error);assert.equal(requests,2);
    await assert.rejects(resolver.fetch(third),actual=>actual===error);
    assert.equal(requests,2);assert.equal(registrations,1);await resolver.close();
  }
});

test('positive provider wait persists across calls and expires without replacing identity', async () => {
  let clock=Date.now(),requests=0,registrations=0;
  const error=Object.assign(Error('wait'),{code:'SERVER_WAIT',status:429,retryAfter:120,retryAfterPresent:true});
  const resolver=createCurrentPlayback({now:()=>clock,signer,parseModelResponse:media,
    registerDevice:async()=>{registrations++;return identity;},
    requestJson:async()=>{requests++;if(requests===1)throw error;return response();}});
  await assert.rejects(resolver.fetch(VID),actual=>actual===error);
  await assert.rejects(resolver.fetch(OTHER),actual=>actual.code==='SERVER_WAIT'&&actual.retryAfter>0&&actual.retryAfter<=120);
  assert.equal(requests,1);assert.equal(registrations,1);
  clock+=121000;
  assert.equal((await resolver.fetch(OTHER)).vid,OTHER);
  assert.equal(requests,2);assert.equal(registrations,1);await resolver.close();
});

test('close interrupts registration and prevents any playback request', async () => {
  let entered,requests=0;
  const started=new Promise(resolve=>{entered=resolve;});
  const resolver=createCurrentPlayback({signer,parseModelResponse:media,
    registerDevice:(_request,{signal})=>new Promise((resolve,reject)=>{
      signal.addEventListener('abort',()=>reject(Object.assign(Error('cancelled'),{code:'ERR_CANCELED'})),{once:true});
      entered();
    }),requestJson:async()=>{requests++;return response();}});
  const rejected=assert.rejects(resolver.fetch(VID),failCode('ERR_CANCELED'));
  await started;await resolver.close();await rejected;
  assert.equal(requests,0);
  await assert.rejects(resolver.fetch(OTHER),failCode('ERR_CANCELED'));
});

test('cancellation during pacing preserves completed media and stops the next episode', async () => {
  const controller=new AbortController();let requests=0;
  const resolver=createCurrentPlayback({signer,registerDevice:async()=>identity,
    requestJson:async()=>{requests++;return response();},
    parseModelResponse:(model,vid)=>{
      setTimeout(()=>controller.abort(),10);
      return media(model,vid);
    }});
  const result=await resolver.fetchMany([VID,OTHER],{signal:controller.signal});
  assert.equal(result[VID].ok,true);assert.equal(result[OTHER].error.code,'ERR_CANCELED');
  assert.equal(requests,1);await resolver.close();
});

test('parser completion cannot extend the original batch deadline', async () => {
  let clock=Date.now(),requests=0;
  const resolver=createCurrentPlayback({now:()=>clock,signer,registerDevice:async()=>identity,
    requestJson:async()=>{requests++;return response();},
    parseModelResponse:(model,vid)=>{clock+=2000;return media(model,vid);}});
  await assert.rejects(resolver.fetch(VID,{timeout_ms:1000}),failCode('ETIMEDOUT'));
  assert.equal(requests,1);await resolver.close();
});
