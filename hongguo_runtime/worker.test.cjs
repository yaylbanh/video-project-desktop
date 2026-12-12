'use strict';
const test = require('node:test');
const assert = require('node:assert/strict');
const worker = require('./worker.cjs');

test('SDK update probes use only the explicit SDK provider', async () => {
  const calls=[];
  const make=name=>()=>({
    fetch:async(vid)=>{calls.push(name);return {vid};},
    fetchMany:async()=>{calls.push(name);return {};},
    close:async()=>calls.push('close-'+name),
  });
  const resolver=worker.createPlaybackResolver({},make('current'),make('sdk'));
  await resolver.fetch('123456789',{provider:'sdk'});
  assert.deepEqual(calls,['sdk']);
  await resolver.fetchMany(['123456789'],{});
  assert.deepEqual(calls,['sdk','current']);
  await resolver.close();
  assert.deepEqual(calls.slice(2).sort(),['close-current','close-sdk']);
  assert.equal(worker.validateRequest({id:1,video_id:'123456789'}).provider,'current');
  assert.equal(worker.validateRequest({id:1,video_id:'123456789',provider:'sdk'}).provider,'sdk');
  assert.throws(()=>worker.validateRequest({id:1,video_id:'123456789',provider:'other'}),{code:'INVALID_REQUEST'});
});

test('installed SDK route owns playback and shares options without a legacy request', async () => {
  let legacyCalls=0, closes=0;
  const seen=[];
  const native={available:()=>true,fetch:async(...args)=>{seen.push(args);return {vid:args[0]};},close:async()=>{closes++;}};
  const resolver=worker.createPlaybackResolver({fetchAppPlayUrl:async()=>{legacyCalls++;}},()=>native);
  const options={quality:'prefer1080',signal:new AbortController().signal};
  assert.equal((await resolver.fetch('123456789',options)).vid,'123456789');
  assert.equal(seen[0][1],options);
  assert.equal(legacyCalls,0);
  await resolver.close();
  assert.equal(closes,1);
});

test('native refusal or cooldown is returned without trying an alternate identity', async () => {
  for(const code of ['BUSINESS_REJECTED','EMPTY_RESPONSE','ETIMEDOUT','ERR_CANCELED']) {
    let legacyCalls=0;
    const expected=Object.assign(new Error(code),{code});
    const resolver=worker.createPlaybackResolver({fetchAppPlayUrl:async()=>{legacyCalls++;}},()=>({
      available:()=>true,fetch:async()=>{throw expected;},close:async()=>{},
    }));
    await assert.rejects(resolver.fetch('123456789',{}),error=>error===expected);
    assert.equal(legacyCalls,0);
  }
});

test('missing bundled SDK fails without falling back to another session', async () => {
  let legacyCalls=0;
  const resolver=worker.createPlaybackResolver({fetchAppPlayUrl:async()=>{legacyCalls++;}},()=>({
    fetch:async()=>{throw Object.assign(new Error('SOURCE_INTEGRITY'),{code:'SOURCE_INTEGRITY'});},close:async()=>{},
  }));
  await assert.rejects(resolver.fetch('123456789',{}),error=>error.code==='SOURCE_INTEGRITY');
  assert.equal(legacyCalls,0);
});

test('SDK cold budget and provider cooldown survive worker validation',()=>{
  assert.equal(worker.validateRequest({id:1,video_id:'123456789',timeout_ms:120000}).timeout_ms,120000);
  assert.throws(()=>worker.validateRequest({id:1,video_id:'123456789',timeout_ms:120001}),error=>error.code==='INVALID_REQUEST');
  const value=worker.safeError({code:'HTTP_REJECTED',status:429,retryAfter:90,retryAfterPresent:true,message:'https://secret.invalid'});
  assert.deepEqual(value,{code:'RUNTIME_ERROR',message:'Playback metadata request failed.',status:429,retry_after:90,retry_after_present:true});
  assert.equal(worker.safeError({code:'ETIMEDOUT',workerFatal:true}).worker_fatal,true);
  assert.equal(worker.safeError({code:'EMPTY_RESPONSE'}).worker_fatal,undefined);
  assert.equal(worker.safeError({code:'SERVER_WAIT',retryAfter:12,retryAfterPresent:true}).code,'EMPTY_RESPONSE');
});

test('outer request deadline preserves forced helper death but cannot invent a fatal flag',()=>{
  const controller=new AbortController();controller.abort();
  const fatal=worker.safeError(worker.requestFailure({code:'ERR_CANCELED',workerFatal:true},controller.signal));
  assert.equal(fatal.code,'ETIMEDOUT');assert.equal(fatal.worker_fatal,true);
  for(const workerFatal of [false,1,'true',undefined]) {
    assert.equal(worker.safeError(worker.requestFailure({code:'ERR_CANCELED',workerFatal},controller.signal)).worker_fatal,undefined);
  }
});

test('worker accepts prefer1080 explicitly and retains strict1080 compatibility',()=>{
  for(const quality of ['prefer1080','1080p','auto','720p'])
    assert.equal(worker.validateRequest({id:1,video_id:'123456789',quality}).quality,quality);
  assert.throws(()=>worker.validateRequest({id:1,video_id:'123456789',quality:'prefer1080p'}),error=>error.code==='INVALID_REQUEST');
});

test('batch worker accepts ten unique IDs and excludes mixed single/batch shapes',()=>{
  const videos=Array.from({length:10},(_,i)=>String(7710253370904169500n+BigInt(i)));
  const value=worker.validateRequest({id:1,video_ids:videos,quality:'prefer1080'});
  assert.deepEqual(value.video_ids,videos);assert.equal(value.video_id,undefined);
  for(const request of [{video_ids:[]},{video_ids:[videos[0],videos[0]]},{video_ids:[...videos,'123456789']},{video_ids:videos,video_id:videos[0]}])
    assert.throws(()=>worker.validateRequest({id:1,...request}),error=>error.code==='INVALID_REQUEST');
});

function freshWorker() {
  delete require.cache[require.resolve('./worker.cjs')];
  return require('./worker.cjs');
}

test('JSON transport retains finite Retry-After for empty200 and HTTP failures', async () => {
  const original=global.fetch;
  try {
    for(const status of [200,429,503]) {
      const adapter=freshWorker();
      global.fetch=async()=>new Response('',{status,headers:{'Retry-After':'120'}});
      const app=adapter.loadModule('./app-source');
      await assert.rejects(app.requestJson('https://reading.snssdk.com/novel/player/video_model/v1/',
        {method:'POST',data:'{}'},Date.now()+5000),error=>{
          assert.equal(error.status,status);assert.equal(error.retryAfterPresent,true);assert.equal(error.retryAfter,120);return true;
        });
    }
  } finally { global.fetch=original; }
});

test('empty200 Retry-After survives sanitization and blocks all routes until expiry', async () => {
  const originalFetch = global.fetch, originalNow = Date.now;
  try {
    for (const asDate of [false, true]) {
      const adapter = freshWorker();
      let now = Date.parse('2026-11-13T14:00:00Z'), calls = 0;
      Date.now = () => now;
      global.fetch = async () => {
        calls++;
        return new Response('  ', {status:200, headers:{'retry-after':asDate
          ? new Date(now + 120000).toUTCString() : '120'}});
      };
      assert.equal((await adapter.transport({url:'https://fixture.fqnovel.com/current'})).status,200);
      const error = adapter.safeError({code:'EMPTY_RESPONSE',status:200,retryAfterPresent:true,
        rawHeader:'private',url:'https://private.invalid/'});
      assert.equal(error.retry_after_present,true);
      assert.equal(error.retry_after,120);
      assert.ok(!JSON.stringify(error).includes('private'));
      const blocked = await adapter.transport({url:'https://fixture.fqnovel.com/legacy',method:'POST',data:'{}'});
      assert.equal(blocked.status,200);
      assert.equal(blocked.headers['retry-after'],'120');
      assert.equal(calls,1);
      now += 121000;
      global.fetch = async () => {calls++; return new Response('{}',{status:200});};
      assert.equal((await adapter.transport({url:'https://fixture.fqnovel.com/recovered'})).data,'{}');
      assert.equal(calls,2);
      assert.equal(adapter.safeError({code:'EMPTY_RESPONSE'}).retry_after,undefined);
    }
  } finally { global.fetch=originalFetch; Date.now=originalNow; }
});

test('invalid Retry-After preserves presence only and successful200 body never arms cooldown', async () => {
  const originalFetch=global.fetch;
  try {
    for (const [body,header] of [['','not-a-delay'],['{}','120']]) {
      const adapter=freshWorker(); let calls=0;
      global.fetch=async()=>{calls++; return new Response(body,{status:200,headers:{'retry-after':header}});};
      await adapter.transport({url:'https://fixture.fqnovel.com/a'});
      await adapter.transport({url:'https://fixture.fqnovel.com/b'});
      assert.equal(calls,2);
      assert.equal(adapter.safeError({code:'EMPTY_RESPONSE',retryAfterPresent:true}).retry_after,undefined);
      assert.equal(adapter.safeError({code:'EMPTY_RESPONSE',retryAfterPresent:true}).retry_after_present,true);
      for (const value of [false,1,'true',{},null]) {
        assert.equal(adapter.safeError({code:'EMPTY_RESPONSE',retryAfterPresent:value}).retry_after_present,undefined);
      }
    }
  } finally {global.fetch=originalFetch;}
});

test('Retry-After accepts seconds and HTTP dates, rejects malformed values', () => {
  const now = Date.parse('2026-11-10T15:00:00Z');
  assert.equal(worker.retryAfterSeconds('120', now), 120);
  assert.equal(worker.retryAfterSeconds('Tue, 10 Nov 2026 15:02:00 GMT', now), 120);
  assert.equal(worker.retryAfterSeconds('Tue, 10 Nov 2026 14:59:00 GMT', now), 0);
  for (const value of [null, '', 'garbage', '-2', 'Infinity']) {
    assert.equal(worker.retryAfterSeconds(value, now), 0);
  }
  assert.equal(worker.retryAfterSeconds('9999999999', now), 31 * 86400);
});

test('provider cooldown survives wrapped registration errors and suppresses requests', async () => {
  const originalFetch = global.fetch;
  const originalNow = Date.now;
  let now = originalNow();
  Date.now = () => now;
  let calls = 0;
  global.fetch = async () => {
    calls++;
    return new Response('', {status: 429, headers: {'retry-after': '120'}});
  };
  try {
    assert.equal((await worker.transport({url: 'https://example.fqnovel.com/test'})).status, 429);
    const error = worker.safeError({code: 'DEVICE_REGISTRATION_FAILED', registrationFailure: 'HTTP_429'});
    assert.equal(error.status, 429);
    assert.ok(error.retry_after >= 119 && error.retry_after <= 120);
    assert.equal(error.registration_failure, 'HTTP_429');
    assert.equal((await worker.transport({url: 'https://example.fqnovel.com/other'})).status, 429);
    assert.equal(calls, 1);
    assert.ok(!JSON.stringify(error).includes('example.fqnovel.com'));
    now += 121000;
    global.fetch = async () => { calls++; return new Response('{}', {status: 200}); };
    assert.equal((await worker.transport({url: 'https://example.fqnovel.com/recovered'})).status, 200);
    assert.equal(calls, 2);
    assert.equal(worker.safeError({code:'ERR_NETWORK'}).retry_after, undefined);
  } finally {
    global.fetch = originalFetch;
    Date.now = originalNow;
  }
});

test('503 HTTP-date cooldown expires and permits source recovery', async () => {
  const originalFetch = global.fetch;
  const originalNow = Date.now;
  let now = originalNow() + 600000;
  Date.now = () => now;
  let calls = 0;
  global.fetch = async () => {
    calls++;
    return new Response('', {status:503, headers:{'retry-after':new Date(now + 90000).toUTCString()}});
  };
  try {
    assert.equal((await worker.transport({url:'https://example.fqnovel.com/busy'})).status, 503);
    assert.equal(worker.safeError({code:'RUNTIME_ERROR'}).retry_after, 90);
    assert.equal((await worker.transport({url:'https://example.fqnovel.com/still-busy'})).status, 503);
    assert.equal(calls, 1);
    now += 91000;
    global.fetch = async () => { calls++; return new Response('{}', {status:200}); };
    assert.equal((await worker.transport({url:'https://example.fqnovel.com/recovered'})).status, 200);
    assert.equal(calls, 2);
  } finally {
    global.fetch = originalFetch;
    Date.now = originalNow;
  }
});
