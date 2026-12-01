'use strict';
const test=require('node:test'),assert=require('node:assert/strict');
const {gunzipSync}=require('node:zlib');
const crypto=require('node:crypto');
const {createHgmPlayback,selectHgmModel}=require('./hgm-playback.cjs');
const {buildHgmRegistration,parseRegistration}=require('./hgm-profile');
const VID='7708831247987903513';
const ID={device_id_str:'7300000000000000001',install_id_str:'7300000000000000002'};
const model={video_id:VID,video_duration:59.304,video_list:{one:{width:1080,height:1920}}};
const metadata={code:0,data:{video_model_data:{[VID]:{video_model:JSON.stringify(model)}}}};
const error=code=>Object.assign(new Error(code),{code});
function harness(overrides={}){
  const seen={registered:0,requests:[],started:0,closed:0,signs:0,identities:[],parsed:0};
  const requestJson=async(url,options,deadline,signal)=>{
    if(new URL(url).pathname==='/service/2/device_register/'){
      seen.registered++;assert.deepEqual(options.preserveLargeIntegerFields,['device_id','install_id']);
      return overrides.registrationResponse||ID;
    }
    seen.requests.push({url,options,deadline,signal});
    return overrides.metadata?overrides.metadata(url,options,deadline,signal):metadata;
  };
  const backend=createHgmPlayback({requestJson,
    runtimeResolver:()=>overrides.missing?null:{nativeDir:'test',java:'test',license:'static-test'},
    signerFactory:config=>{
      seen.identities.push(config.identity);
      return {start:async()=>{seen.started++;},sign:async(url,stub)=>{
        seen.signs++;assert.match(stub,/^[A-F0-9]{32}$/);
        if(overrides.sign)return overrides.sign(url,stub,seen);
        return {'x-medusa':'test','x-gorgon':'test'};
      },close:async()=>{seen.closed++;if(overrides.onClose)overrides.onClose();}};
    },parseModelResponse:async(selected,vid,options,deadline,signal)=>{
      seen.parsed++;assert.equal(vid,VID);assert.deepEqual(selected,model);assert.ok(deadline>Date.now());assert.equal(signal.aborted,false);
      return {accepted:true,quality:options.quality||'auto'};
    }});
  return {backend,seen};
}
test('anonymous HGM registration encodes the reviewed app with fresh seeds and lossless ID parsing',()=>{
  const request=buildHgmRegistration({now:1795147200123});
  const random=request.data.subarray(6,38);
  const salt=Buffer.from('4dd4c2e6b83162090e52b3c7a6733ba41cb2462b829ab58a196b39db57177524f49baf7f08e8d68d26a72e37c1a95a2f1f05a51892aef2949732b62a38aadd58','hex');
  const derived=crypto.createHash('sha512').update(Buffer.concat([crypto.createHash('sha512').update(random).digest(),salt])).digest();
  const decipher=crypto.createDecipheriv('aes-128-cbc',derived.subarray(0,16),derived.subarray(16,32));
  const plaintext=Buffer.concat([decipher.update(request.data.subarray(38)),decipher.final()]);
  assert.deepEqual(plaintext.subarray(0,64),crypto.createHash('sha512').update(plaintext.subarray(64)).digest());
  const doc=JSON.parse(gunzipSync(plaintext.subarray(64)));
  assert.equal(doc.header.aid,8704);assert.equal(doc.header.package,'com.kylin.read');
  assert.equal(doc.header.version_code,73532);assert.equal(doc.header.channel,'huawei_8704_64');
  assert.equal(doc.header.cdid,request.seed.cdid);assert.equal(doc.header.device_model,'EML-AL00');
  const identity=parseRegistration(ID,request.seed);assert.equal(identity.device_id,ID.device_id_str);
  for(const bad of [{...ID,code:0,Code:1},{...ID,code:false},{...ID,status_code:1},{device_id:7300000000000000001,install_id:2}])
    assert.throws(()=>parseRegistration(bad,request.seed));
});
test('serial requests share one anonymous registration and one SDK and preserve exact episode/body',async()=>{
  const {backend,seen}=harness();assert.equal(backend.available(),true);
  assert.deepEqual(await Promise.all([backend.fetch(VID),backend.fetch(VID,{quality:'1080p'})]),
    [{accepted:true,quality:'auto'},{accepted:true,quality:'1080p'}]);
  assert.equal(seen.registered,1);assert.equal(seen.started,1);assert.equal(seen.signs,2);
  for(const {url,options}of seen.requests){
    const q=new URL(url);assert.equal(q.searchParams.get('aid'),'8704');assert.equal(q.searchParams.get('device_id'),ID.device_id_str);
    assert.deepEqual(JSON.parse(gunzipSync(options.data)).mixed_video_id_map,{'1004':[VID]});
    assert.equal(options.headers['X-SS-STUB'],crypto.createHash('md5').update(options.data).digest('hex').toUpperCase());
    assert.equal(options.headers['x-medusa'],'test');
  }
  await backend.close();assert.equal(seen.closed,1);assert.equal(backend.available(),false);
  await assert.rejects(backend.fetch(VID),{code:'RUNTIME_ERROR'});
});
test('business rejection and missing exact ID never parse media, retry identities, or issue a fallback',async()=>{
  for(const response of [{code:0,status_code:9,data:metadata.data},{code:0,Code:9,data:metadata.data},
    {code:0,data:{'1004':{'123':{video_model:model}}}}]){
    const {backend,seen}=harness({metadata:async()=>response});
    await assert.rejects(backend.fetch(VID),{code:response.status_code||response.Code?'BUSINESS_REJECTED':'MISSING_MODEL'});
    assert.equal(seen.registered,1);assert.equal(seen.requests.length,1);assert.equal(seen.parsed,0);
    await backend.close();
  }
  for(const data of [{[VID]:{video_model:model}},{'1004':{[VID]:{video_model:model}}},metadata.data])
    assert.deepEqual(selectHgmModel({code:0,data},VID),model);
});
test('cancel active SDK closes only owned signer and next request retains registered identity',async()=>{
  let rejectSign,entered;
  const started=new Promise(resolve=>{entered=resolve;});
  const {backend,seen}=harness({sign:async(url,stub,count)=>{
    if(count.signs>1)return {'x-medusa':'test','x-gorgon':'test'};
    entered();return new Promise((resolve,reject)=>{rejectSign=reject;});
  },onClose:()=>rejectSign?.(error('NATIVE_WORKER_CLOSED'))});
  const controller=new AbortController(),pending=backend.fetch(VID,{signal:controller.signal});
  await started;controller.abort();await assert.rejects(pending,{code:'ERR_CANCELED'});
  await backend.fetch(VID);assert.equal(seen.registered,1);assert.equal(seen.started,2);assert.equal(seen.closed,1);
  assert.equal(seen.identities[0],seen.identities[1]);await backend.close();
});
test('queued cancellation is immediate and does not cancel another active request',async()=>{
  let release,entered;const started=new Promise(resolve=>{entered=resolve;});
  const {backend,seen}=harness({sign:async(url,stub,count)=>{
    if(count.signs>1)return {'x-medusa':'test','x-gorgon':'test'};
    entered();return new Promise(resolve=>{release=()=>resolve({'x-medusa':'test','x-gorgon':'test'});});
  }});
  const first=backend.fetch(VID);await started;
  const controller=new AbortController(),queued=backend.fetch(VID,{signal:controller.signal});
  controller.abort();await assert.rejects(queued,{code:'ERR_CANCELED'});assert.equal(seen.closed,0);
  release();await first;await backend.fetch(VID);assert.equal(seen.started,1);assert.equal(seen.requests.length,2);
  await backend.close();
});
test('SDK timeout closes it and preserves identity; malformed SDK output maps to integrity error',async()=>{
  for(const [code,expected]of [['ETIMEDOUT','ETIMEDOUT'],['NATIVE_INVALID_HEADERS','SOURCE_INTEGRITY'],['NATIVE_WORKER_EXITED','ERR_NETWORK']]){
    const {backend,seen}=harness({sign:async()=>{throw error(code);}});
    await assert.rejects(backend.fetch(VID),{code:expected});assert.equal(seen.closed,1);assert.equal(seen.registered,1);
    await backend.close();
  }
});
test('missing installed runtime and invalid quality make no registration or SDK calls',async()=>{
  const {backend,seen}=harness({missing:true});assert.equal(backend.available(),false);
  await assert.rejects(backend.fetch(VID,{quality:'broken'}),{code:'INVALID_REQUEST'});
  await assert.rejects(backend.fetch(VID),{code:'RUNTIME_ERROR'});
  assert.equal(seen.registered,0);assert.equal(seen.started,0);await backend.close();
});
