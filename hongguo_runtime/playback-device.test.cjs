// SPDX-License-Identifier: GPL-3.0-only
'use strict';
const test=require('node:test'), assert=require('node:assert/strict');
const fs=require('node:fs'), path=require('node:path'), vm=require('node:vm'), crypto=require('node:crypto');
const source=fs.readFileSync(path.join(__dirname,'playback-device.js'));
const {preserveLargeJsonIntegers}=require('./app-source');

function deviceHarness() {
  let now=Date.now();
  const module={exports:{}};
  const context=vm.createContext({require,module,exports:module.exports,Buffer,Date:{now:()=>now},setTimeout,clearTimeout});
  new vm.Script(source.toString('utf8'),{filename:'playback-device.js'}).runInContext(context);
  return {api:module.exports, advance:ms=>{now+=ms;}};
}

function rawReply(raw, calls=[]) {
  return async (_url, options) => {
    calls.push(options);
    assert.deepEqual(Array.from(options.preserveLargeIntegerFields),['device_id','install_id']);
    return JSON.parse(preserveLargeJsonIntegers(raw,options.preserveLargeIntegerFields));
  };
}

test('registration source fingerprint records original upstream provenance',()=>{
  const entry=JSON.parse(fs.readFileSync(path.join(__dirname,'source-manifest.json'),'utf8'))
    .find(item=>item.file==='playback-device.js');
  assert.equal(entry.sha256,crypto.createHash('sha256').update(source).digest('hex'));
  assert.equal(entry.bytes,source.length);
  assert.equal(entry.upstream_sha256,'b0ae907a79c4a9fb1cb3053f1ba38430ad15b4b5d8809222f55444c4edffa9c4');
});

test('numeric 64-bit registration IDs retain exact digits without *_str alternatives',async()=>{
  const h=deviceHarness();
  const identity=await h.api.registerPlaybackDevice(rawReply('{"device_id":1234567890123456789,"install_id":9876543210987654321}'));
  assert.equal(identity.device_id,'1234567890123456789');
  assert.equal(identity.iid,'9876543210987654321');
  assert.equal(Object.isFrozen(identity),true);
});

test('valid string alternatives remain preferred while zeros and malformed IDs fail',async()=>{
  const identity=await deviceHarness().api.registerPlaybackDevice(rawReply('{"device_id":0,"install_id":0,"device_id_str":"1234567890123456789","install_id_str":"9876543210987654321"}'));
  assert.equal(identity.device_id,'1234567890123456789');
  for(const raw of ['{"device_id":0,"install_id":0}', '{"device_id":"bad","install_id":"123"}',
    '{"device_id":-1,"install_id":123}', '{"device_id":1.5,"install_id":123}',
    '{"device_id":123,"install_id":123,"device_id_str":"bad"}'])
    await assert.rejects(deviceHarness().api.registerPlaybackDevice(rawReply(raw)),
      error=>error.code==='DEVICE_REGISTRATION_FAILED'&&error.registrationFailure==='INVALID_RESPONSE');
});

test('failed initial registration retains its existing ten-second guard before retry',async()=>{
  const h=deviceHarness(), calls=[];
  await assert.rejects(h.api.registerPlaybackDevice(rawReply('{"device_id":0,"install_id":0}',calls)));
  await assert.rejects(h.api.registerPlaybackDevice(rawReply('{"device_id":123,"install_id":456}',calls)));
  assert.equal(calls.length,1);
  h.advance(10001);
  assert.equal((await h.api.registerPlaybackDevice(rawReply('{"device_id":123,"install_id":456}',calls))).device_id,'123');
  assert.equal(calls.length,2);
});

test('cancelled registration does not create a failure cooldown or accepted identity',async()=>{
  const h=deviceHarness(), controller=new AbortController();
  let calls=0;
  await assert.rejects(h.api.registerPlaybackDevice(async()=>{
    calls++; controller.abort(); return {device_id:'123',install_id:'456'};
  },{signal:controller.signal}),error=>error.code==='ERR_CANCELED');
  assert.equal((await h.api.registerPlaybackDevice(rawReply('{"device_id":123,"install_id":456}'))).device_id,'123');
  const aborted=new AbortController(); aborted.abort();
  await assert.rejects(h.api.registerPlaybackDevice(async()=>{calls++;},{signal:aborted.signal}),error=>error.code==='ERR_CANCELED');
  assert.equal(calls,1);
});
